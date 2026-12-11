# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded in-process execution for expensive API reads and mirrors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
import logging
from pathlib import Path
import shutil
import threading
import time

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
import psycopg
from sediment_core import FactStore, Push
from sediment_core.postgres_engine import create_postgres_engine
from sediment_derive.mirror import cancel_active_git_processes, git_timeout_budget
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import (
    DisconnectionError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
    TimeoutError as PoolTimeout,
)

from .config import settings

logger = logging.getLogger("sediment.api.workers")

QUERY_SLOTS = 2
MIRROR_SLOTS = 2
MIRROR_QUEUE_SIZE = 16
QUERY_BUDGET_SECONDS = 30.0
MIRROR_BUDGET_SECONDS = 120.0
MAX_RESULT_BYTES = 64 * 1024 * 1024
MIRROR_FREE_BYTES = 1024 * 1024 * 1024
TERMINATION_GRACE_SECONDS = 5.0

WorkFn = Callable[[FactStore], Response]


def _unavailable(reason: str) -> Response:
    return JSONResponse(status_code=503, content={"detail": reason})


def _is_query_canceled(exc: BaseException) -> bool:
    return isinstance(getattr(exc, "orig", None), psycopg.errors.QueryCanceled)


def _pqcancel(dbapi: object) -> None:
    cancel = getattr(dbapi, "cancel", None)
    if callable(cancel):
        with suppress(Exception):
            cancel()


class _ExecutionScope:
    """Track one pool thread's live DBAPI connection for cooperative cancel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dbapi: object | None = None
        self._cancelled = False

    def attach_dbapi(self, dbapi: object) -> None:
        cancel_now = False
        with self._lock:
            self._dbapi = dbapi
            cancel_now = self._cancelled
        if cancel_now:
            _pqcancel(dbapi)

    def detach_dbapi(self, dbapi: object) -> None:
        with self._lock:
            if self._dbapi is dbapi:
                self._dbapi = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            dbapi = self._dbapi
            self._dbapi = None
        if dbapi is not None:
            _pqcancel(dbapi)


class _MirrorLease:
    """Count one push against mirror capacity until its pool thread returns."""

    def __init__(self, key: tuple[str, str]) -> None:
        self.key = key
        self.finished = threading.Event()
        self.response: Response | None = None


class WorkerSupervisor:
    """Own bounded thread pools, concurrency caps, and deadlines for one API."""

    def __init__(self) -> None:
        self._query_tasks: set[asyncio.Task[Response]] = set()
        self._mirror_tasks: set[asyncio.Task[Response]] = set()
        self._push_tasks: dict[tuple[str, str], asyncio.Task[Response]] = {}
        self._mirror_leases: set[_MirrorLease] = set()
        self._push_leases: dict[tuple[str, str], _MirrorLease] = {}
        self._lease_lock = threading.Lock()
        self._query_slots = asyncio.Semaphore(QUERY_SLOTS)
        self._mirror_slots = asyncio.Semaphore(MIRROR_SLOTS)
        self._query_executor = ThreadPoolExecutor(
            max_workers=QUERY_SLOTS, thread_name_prefix="sediment-query"
        )
        self._mirror_executor = ThreadPoolExecutor(
            max_workers=MIRROR_SLOTS, thread_name_prefix="sediment-mirror"
        )
        self._engine_lock = threading.Lock()
        self._engine: Engine | None = None
        self._engine_url: str | None = None
        self._closed = False
        self._scopes: set[_ExecutionScope] = set()
        self._scopes_lock = threading.Lock()
        self._thread_scope = threading.local()
        self._hooked_engine: Engine | None = None

    def _install_scope_hooks(self, engine: Engine) -> None:
        if self._hooked_engine is engine:
            return

        @event.listens_for(engine, "checkout")
        def _checkout(
            dbapi_conn: object, connection_rec: object, connection_proxy: object
        ) -> None:
            scope = getattr(self._thread_scope, "current", None)
            if scope is not None:
                scope.attach_dbapi(dbapi_conn)

        @event.listens_for(engine, "checkin")
        def _checkin(dbapi_conn: object, connection_rec: object) -> None:
            scope = getattr(self._thread_scope, "current", None)
            if scope is not None:
                scope.detach_dbapi(dbapi_conn)

        self._hooked_engine = engine

    def _get_engine(self) -> Engine:
        url = settings.database_url.get_secret_value()
        with self._engine_lock:
            if self._engine is None or self._engine_url != url:
                if self._engine is not None:
                    self._engine.dispose()
                self._engine = create_postgres_engine(url, api_work=True)
                self._engine_url = url
                self._install_scope_hooks(self._engine)
            return self._engine

    @contextmanager
    def _occupy_scope(self, scope: _ExecutionScope) -> Iterator[None]:
        with self._scopes_lock:
            self._scopes.add(scope)
        self._thread_scope.current = scope
        try:
            yield
        finally:
            self._thread_scope.current = None
            with self._scopes_lock:
                self._scopes.discard(scope)

    def _execute(self, kind: str, fn: WorkFn, deadline: float) -> Response:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("worker_budget_exceeded kind=%s", kind)
            return _unavailable("work budget exceeded")
        scope = _ExecutionScope()
        with self._occupy_scope(scope), git_timeout_budget(remaining):
            try:
                store = FactStore(self._get_engine(), statement_deadline=deadline)
                response = fn(store)
            except HTTPException as exc:
                return JSONResponse(
                    status_code=exc.status_code, content={"detail": exc.detail}
                )
            except (
                DisconnectionError,
                InterfaceError,
                OperationalError,
                PoolTimeout,
            ) as exc:
                if isinstance(exc, OperationalError) and _is_query_canceled(exc):
                    logger.warning("worker_budget_exceeded kind=%s", kind)
                    return _unavailable("work budget exceeded")
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": {
                            "code": "database_unavailable",
                            "message": "PostgreSQL fact store unavailable",
                        }
                    },
                )
            except SQLAlchemyError:
                return JSONResponse(
                    status_code=500,
                    content={
                        "detail": {
                            "code": "database_operation_failed",
                            "message": "PostgreSQL fact store operation failed",
                        }
                    },
                )
            except Exception as exc:
                logger.error(
                    "worker_failed kind=%s reason=%s", kind, type(exc).__name__
                )
                return JSONResponse(status_code=500, content={"detail": "work failed"})
        if len(response.body) > MAX_RESULT_BYTES:
            logger.warning("worker_output_limit_exceeded kind=%s", kind)
            return JSONResponse(
                status_code=409, content={"detail": "response exceeds the fixed limit"}
            )
        return response

    def _drop_push_task_if_idle(
        self, key: tuple[str, str], task: asyncio.Task[Response], lease: _MirrorLease
    ) -> None:
        """Drop a finished task once its lease is no longer the active push."""
        if (
            self._push_tasks.get(key) is task
            and self._push_leases.get(key) is not lease
        ):
            self._push_tasks.pop(key, None)

    def _finish_mirror_lease(
        self, lease: _MirrorLease, response: Response | None = None
    ) -> None:
        with self._lease_lock:
            if lease not in self._mirror_leases:
                return
            if response is not None:
                lease.response = response
            self._mirror_leases.discard(lease)
            if self._push_leases.get(lease.key) is lease:
                self._push_leases.pop(lease.key)
            task = self._push_tasks.get(lease.key)
            if task is not None and task.done():
                self._drop_push_task_if_idle(lease.key, task, lease)
        lease.finished.set()

    def _call_and_release(
        self,
        loop: asyncio.AbstractEventLoop,
        slots: asyncio.Semaphore,
        kind: str,
        fn: WorkFn,
        deadline: float,
        lease: _MirrorLease | None = None,
    ) -> Response:
        response: Response | None = None
        try:
            response = self._execute(kind, fn, deadline)
            return response
        finally:
            try:
                loop.call_soon_threadsafe(slots.release)
            except RuntimeError:
                pass
            if lease is not None:
                self._finish_mirror_lease(lease, response)

    async def _occupy(
        self,
        slots: asyncio.Semaphore,
        executor: ThreadPoolExecutor,
        kind: str,
        fn: WorkFn,
        deadline: float,
        lease: _MirrorLease | None = None,
    ) -> Response:
        """Run one job. The thread releases `slots` unless the job never starts."""
        loop = asyncio.get_running_loop()
        try:
            completed: Future[Response] = executor.submit(
                self._call_and_release, loop, slots, kind, fn, deadline, lease
            )
        except RuntimeError:
            slots.release()
            if lease is not None:
                self._finish_mirror_lease(lease, _unavailable("work capacity exceeded"))
            raise
        try:
            return await asyncio.wrap_future(completed)
        finally:
            if completed.cancel() or completed.cancelled():
                slots.release()
                if lease is not None:
                    self._finish_mirror_lease(
                        lease, _unavailable("work budget exceeded")
                    )

    async def _finish_tracked(self, task: asyncio.Task[Response]) -> Response:
        try:
            return await task
        finally:
            if not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
            self._query_tasks.discard(task)

    async def run(self, kind: str, fn: WorkFn) -> Response:
        if self._closed or self._query_slots.locked():
            return _unavailable("work capacity exceeded")
        await self._query_slots.acquire()
        task: asyncio.Task[Response] | None = None
        try:
            async with asyncio.timeout(QUERY_BUDGET_SECONDS) as clock:
                deadline = clock.when()
                if deadline is None:
                    return _unavailable("work budget exceeded")
                task = asyncio.create_task(
                    self._occupy(
                        self._query_slots,
                        self._query_executor,
                        kind,
                        fn,
                        deadline,
                    )
                )
                self._query_tasks.add(task)
                return await self._finish_tracked(task)
        except TimeoutError:
            logger.warning("worker_budget_exceeded kind=%s", kind)
            return _unavailable("work budget exceeded")
        finally:
            if task is None:
                self._query_slots.release()

    async def _await_push_lease(self, lease: _MirrorLease) -> Response:
        await asyncio.to_thread(lease.finished.wait)
        return lease.response or _unavailable("work budget exceeded")

    async def _run_mirror(self, kind: str, fn: WorkFn, lease: _MirrorLease) -> Response:
        acquired = False
        handed_off = False
        try:
            async with asyncio.timeout(MIRROR_BUDGET_SECONDS) as clock:
                await self._mirror_slots.acquire()
                acquired = True
                deadline = clock.when()
                if deadline is None:
                    return _unavailable("work budget exceeded")
                acquired = False
                handed_off = True
                return await self._occupy(
                    self._mirror_slots,
                    self._mirror_executor,
                    kind,
                    fn,
                    deadline,
                    lease,
                )
        except TimeoutError:
            logger.warning("worker_budget_exceeded kind=%s", kind)
            return _unavailable("work budget exceeded")
        finally:
            if acquired:
                self._mirror_slots.release()
            if not handed_off:
                self._finish_mirror_lease(lease, _unavailable("work budget exceeded"))

    def submit_push(
        self,
        push: Push,
        *,
        fetch_repo: str | None = None,
        fetch_clone_url: str | None = None,
    ) -> asyncio.Task[Response]:
        key = (push.org_id, push.push_id)
        with self._lease_lock:
            existing_lease = self._push_leases.get(key)
            if existing_lease is not None and not existing_lease.finished.is_set():
                active = self._push_tasks.get(key)
                if active is not None and not active.done():
                    return active
                # Timed-out asyncio work can finish while the pool thread still
                # holds the slot; coalesce onto that lease instead of starting
                # a twin.
                waiter = asyncio.create_task(self._await_push_lease(existing_lease))
                self._push_tasks[key] = waiter

                def waiter_done(done: asyncio.Task[Response]) -> None:
                    with self._lease_lock:
                        self._drop_push_task_if_idle(key, done, existing_lease)

                waiter.add_done_callback(waiter_done)
                return waiter
            if (
                self._closed
                or len(self._mirror_leases) >= MIRROR_SLOTS + MIRROR_QUEUE_SIZE
            ):
                raise HTTPException(status_code=503, detail="mirror capacity exceeded")
            lease = _MirrorLease(key)
            self._mirror_leases.add(lease)
            self._push_leases[key] = lease
        path = Path(settings.mirror_path or ".").absolute()
        while not path.exists():
            path = path.parent
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            free = 0
        if free < MIRROR_FREE_BYTES:
            logger.warning("mirror_storage_reserve_exhausted")
            self._finish_mirror_lease(lease)
            raise HTTPException(status_code=503, detail="mirror storage unavailable")

        def run_push(store: FactStore) -> Response:
            from .routers import forge

            if push.org_id != settings.org_id:
                raise ValueError("worker organization mismatch")
            forge._refresh_mirror(
                push, store, fetch_repo=fetch_repo, fetch_clone_url=fetch_clone_url
            )
            return JSONResponse({"completed": True})

        task = asyncio.create_task(self._run_mirror("push", run_push, lease))
        self._mirror_tasks.add(task)
        self._push_tasks[key] = task

        def completed(done: asyncio.Task[Response]) -> None:
            self._mirror_tasks.discard(done)
            # Keep `_push_tasks` while the lease is active so timed-out work
            # still coalesces. Drop the entry once the lease is gone and this
            # task is the registered one.
            with self._lease_lock:
                self._drop_push_task_if_idle(key, done, lease)

        task.add_done_callback(completed)
        return task

    async def wait_background(self, task: asyncio.Task[Response]) -> None:
        # A duplicate delivery observes the same work; its disconnect must not
        # cancel work another accepted Push delivery also depends on.
        response = await asyncio.shield(task)
        if response.status_code != 200:
            logger.warning(
                "mirror_background_work_failed status=%s", response.status_code
            )

    def _cancel_execution_scopes(self) -> None:
        with self._scopes_lock:
            scopes = tuple(self._scopes)
        for scope in scopes:
            scope.cancel()
        cancel_active_git_processes()

    def _shutdown_executor(self, executor: ThreadPoolExecutor, deadline: float) -> None:
        executor.shutdown(wait=False, cancel_futures=True)
        for thread in tuple(executor._threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    async def close(self) -> None:
        self._closed = True
        tasks = self._query_tasks | self._mirror_tasks
        for task in list(self._push_tasks.values()):
            tasks.add(task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._query_tasks.clear()
        self._mirror_tasks.clear()
        self._push_tasks.clear()
        with self._lease_lock:
            leases = tuple(self._mirror_leases)
            self._mirror_leases.clear()
            self._push_leases.clear()
        for lease in leases:
            if lease.response is None:
                lease.response = _unavailable("work capacity exceeded")
            lease.finished.set()
        await asyncio.to_thread(self._cancel_execution_scopes)
        deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
        await asyncio.to_thread(self._shutdown_executor, self._query_executor, deadline)
        await asyncio.to_thread(
            self._shutdown_executor, self._mirror_executor, deadline
        )
        with self._engine_lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
                self._engine_url = None
                self._hooked_engine = None
