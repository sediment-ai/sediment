# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded in-process execution for expensive API reads and mirrors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
import logging
from pathlib import Path
import shutil
import threading
import time
from weakref import WeakSet

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
import psycopg
from sediment_core import FactStore, Push
from sediment_core.postgres_engine import create_postgres_engine
from sediment_derive.mirror import cancel_active_git_processes, git_timeout_budget
from sqlalchemy import event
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


def _sqlalchemy_error_response(exc: SQLAlchemyError) -> JSONResponse:
    if isinstance(
        exc, (DisconnectionError, InterfaceError, OperationalError, PoolTimeout)
    ):
        code, status, message = (
            "database_unavailable",
            503,
            "PostgreSQL fact store unavailable",
        )
    else:
        code, status, message = (
            "database_operation_failed",
            500,
            "PostgreSQL fact store operation failed",
        )
    return JSONResponse(
        status_code=status, content={"detail": {"code": code, "message": message}}
    )


async def _wait(
    kind: str, future: Future[Response], deadline: float, *, owner: bool = True
) -> Response:
    try:
        return await asyncio.wait_for(
            asyncio.shield(asyncio.wrap_future(future)),
            timeout=deadline - time.monotonic(),
        )
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if not future.cancelled() or (task is not None and task.cancelling()):
            raise
        return _unavailable("work budget exceeded")
    except TimeoutError:
        # A queued job can expire before a thread is free. Running jobs keep
        # their slot and remain available to other waiters until completion.
        if owner:
            future.cancel()
        logger.warning("worker_budget_exceeded kind=%s", kind)
        return _unavailable("work budget exceeded")


def _check_storage() -> None:
    path = Path(settings.mirror_path or ".").absolute()
    while not path.exists():
        path = path.parent
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        free = 0
    if free < MIRROR_FREE_BYTES:
        logger.warning("mirror_storage_reserve_exhausted")
        raise HTTPException(status_code=503, detail="mirror storage unavailable")


class WorkerSupervisor:
    """Own bounded thread pools, concurrency caps, and deadlines for one API."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_queries = 0
        self._push_futures: dict[tuple[str, str], Future[Response]] = {}
        self._query_executor = ThreadPoolExecutor(
            max_workers=QUERY_SLOTS, thread_name_prefix="sediment-query"
        )
        self._mirror_executor = ThreadPoolExecutor(
            max_workers=MIRROR_SLOTS, thread_name_prefix="sediment-mirror"
        )
        self._stopping = threading.Event()
        self._shutdown_future: Future[None] | None = None
        self._engine = create_postgres_engine(
            settings.database_url.get_secret_value(),
            api_work=True,
            pool_size=settings.api_pool_size,
            max_overflow=settings.api_max_overflow,
        )
        # Track physical connections only for shutdown. This engine is exclusive to workers.
        self._connections: WeakSet[psycopg.Connection] = WeakSet()
        event.listen(self._engine, "connect", self._connected)
        event.listen(self._engine, "before_cursor_execute", self._check_open)

    def _check_open(self, *args: object) -> None:
        # A checked-out connection can be idle when shutdown sends cancellation.
        if self._stopping.is_set():
            raise DisconnectionError()

    def _connected(self, connection: psycopg.Connection, record: object) -> None:
        with self._lock:
            self._check_open()
            self._connections.add(connection)

    def _execute(self, kind: str, fn: WorkFn, deadline: float) -> Response:
        if self._stopping.is_set():
            return _unavailable("work capacity exceeded")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("worker_budget_exceeded kind=%s", kind)
            return _unavailable("work budget exceeded")
        with git_timeout_budget(remaining, stopping=self._stopping):
            try:
                store = FactStore(self._engine, statement_deadline=deadline)
                response = fn(store)
            except HTTPException as exc:
                return JSONResponse(
                    status_code=exc.status_code, content={"detail": exc.detail}
                )
            except SQLAlchemyError as exc:
                if isinstance(getattr(exc, "orig", None), psycopg.errors.QueryCanceled):
                    logger.warning("worker_budget_exceeded kind=%s", kind)
                    return _unavailable("work budget exceeded")
                return _sqlalchemy_error_response(exc)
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

    async def run(self, kind: str, fn: WorkFn) -> Response:
        deadline = time.monotonic() + QUERY_BUDGET_SECONDS
        with self._lock:
            if self._stopping.is_set() or self._active_queries >= QUERY_SLOTS:
                return _unavailable("work capacity exceeded")
            future = self._query_executor.submit(self._execute, kind, fn, deadline)
            self._active_queries += 1

        def release(done: Future[Response]) -> None:
            with self._lock:
                self._active_queries -= 1

        # Register outside the lock. A completed future runs callbacks inline.
        future.add_done_callback(release)
        return await _wait(kind, future, deadline)

    def _admit_push(self, key: tuple[str, str]) -> Future[Response] | None:
        """Under the admission lock, find live work or check room for a new push."""
        if self._stopping.is_set():
            raise HTTPException(status_code=503, detail="mirror capacity exceeded")
        existing = self._push_futures.get(key)
        if existing is not None:
            if not existing.done():
                return existing
            # A callback can still be waiting for this lock.
            del self._push_futures[key]
        if len(self._push_futures) >= MIRROR_SLOTS + MIRROR_QUEUE_SIZE:
            raise HTTPException(status_code=503, detail="mirror capacity exceeded")
        return None

    def submit_push(
        self,
        push: Push,
        *,
        fetch_repo: str | None = None,
        fetch_clone_url: str | None = None,
    ) -> asyncio.Task[Response]:
        key = (push.org_id, push.push_id)

        def run_push(store: FactStore) -> Response:
            from .routers import forge

            if push.org_id != settings.org_id:
                raise ValueError("worker organization mismatch")
            forge._refresh_mirror(
                push, store, fetch_repo=fetch_repo, fetch_clone_url=fetch_clone_url
            )
            return JSONResponse({"completed": True})

        deadline = time.monotonic() + MIRROR_BUDGET_SECONDS
        # Do not hold the admission lock across filesystem calls. Recheck
        # after preflight in case shutdown or another delivery won the race.
        with self._lock:
            existing = self._admit_push(key)
        if existing is not None:
            return asyncio.create_task(_wait("push", existing, deadline, owner=False))
        _check_storage()
        with self._lock:
            existing = self._admit_push(key)
            if existing is not None:
                return asyncio.create_task(
                    _wait("push", existing, deadline, owner=False)
                )
            future = self._mirror_executor.submit(
                self._execute, "push", run_push, deadline
            )
            self._push_futures[key] = future

        def release(done: Future[Response]) -> None:
            with self._lock:
                if self._push_futures.get(key) is done:
                    del self._push_futures[key]

        future.add_done_callback(release)
        return asyncio.create_task(_wait("push", future, deadline))

    async def wait_background(self, task: asyncio.Task[Response]) -> None:
        # A duplicate delivery observes the same work; its disconnect must not
        # cancel work another accepted Push delivery also depends on.
        response = await asyncio.shield(task)
        if response.status_code != 200:
            logger.warning(
                "mirror_background_work_failed status=%s", response.status_code
            )

    def _shutdown(self, deadline: float) -> None:
        executors = (self._query_executor, self._mirror_executor)
        for executor in executors:
            executor.shutdown(wait=False, cancel_futures=True)
        cancel_active_git_processes(self._stopping)
        with self._lock:
            connections = tuple(self._connections)
        for connection in connections:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with suppress(psycopg.Error):
                connection.cancel_safe(timeout=remaining)
        for executor in executors:
            for thread in executor._threads:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        self._engine.dispose()

    async def close(self) -> None:
        # Start cleanup once, independent of caller cancellation, event loop
        # lifetime, or saturation of the loop's default executor.
        with self._lock:
            if self._shutdown_future is None:
                self._stopping.set()
                deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
                cleanup = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="sediment-close"
                )
                self._shutdown_future = cleanup.submit(self._shutdown, deadline)
                cleanup.shutdown(wait=False)
            finished = self._shutdown_future
        await asyncio.shield(asyncio.wrap_future(finished))
