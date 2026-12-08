# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded in-process execution for expensive API reads and mirrors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import logging
from pathlib import Path
import shutil
import threading

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
from sediment_core import FactStore, Push
from sediment_core.postgres_engine import create_postgres_engine
from sediment_derive.mirror import git_timeout_budget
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

WorkFn = Callable[[FactStore], Response]


def _unavailable(reason: str) -> Response:
    return JSONResponse(status_code=503, content={"detail": reason})


def _is_query_canceled(exc: OperationalError) -> bool:
    orig = exc.orig
    return (
        getattr(orig, "sqlstate", None) == "57014"
        or getattr(orig, "pgcode", None) == "57014"
    )


class WorkerSupervisor:
    """Own bounded thread pools, concurrency caps, and deadlines for one API."""

    def __init__(self) -> None:
        self._query_tasks: set[asyncio.Task[Response]] = set()
        self._mirror_tasks: set[asyncio.Task[Response]] = set()
        self._push_tasks: dict[tuple[str, str], asyncio.Task[Response]] = {}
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

    def _get_engine(self) -> Engine:
        url = settings.database_url.get_secret_value()
        with self._engine_lock:
            if self._engine is None or self._engine_url != url:
                if self._engine is not None:
                    self._engine.dispose()
                self._engine = create_postgres_engine(url, api_work=True)
                self._engine_url = url
            return self._engine

    def _execute(self, kind: str, fn: WorkFn, budget: float) -> Response:
        timeout_ms = max(1, int(budget * 1000))
        with git_timeout_budget(budget):
            try:
                store = FactStore(self._get_engine(), statement_timeout_ms=timeout_ms)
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

    async def _run_in_pool(
        self, kind: str, fn: WorkFn, *, budget: float, executor: ThreadPoolExecutor
    ) -> Response:
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(budget):
                return await loop.run_in_executor(
                    executor, self._execute, kind, fn, budget
                )
        except TimeoutError:
            logger.warning("worker_budget_exceeded kind=%s", kind)
            return _unavailable("work budget exceeded")

    async def run(self, kind: str, fn: WorkFn) -> Response:
        if self._closed or self._query_slots.locked():
            return _unavailable("work capacity exceeded")
        await self._query_slots.acquire()
        task = asyncio.create_task(
            self._run_in_pool(
                kind, fn, budget=QUERY_BUDGET_SECONDS, executor=self._query_executor
            )
        )
        self._query_tasks.add(task)
        try:
            return await task
        finally:
            if not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
            self._query_tasks.discard(task)
            self._query_slots.release()

    async def _run_mirror(self, kind: str, fn: WorkFn) -> Response:
        budget = MIRROR_BUDGET_SECONDS
        deadline = asyncio.get_running_loop().time() + budget
        try:
            async with asyncio.timeout(budget):
                async with self._mirror_slots:
                    remaining = max(0.001, deadline - asyncio.get_running_loop().time())
                    return await self._run_in_pool(
                        kind, fn, budget=remaining, executor=self._mirror_executor
                    )
        except TimeoutError:
            logger.warning("worker_budget_exceeded kind=%s", kind)
            return _unavailable("work budget exceeded")

    def submit_push(
        self,
        push: Push,
        *,
        fetch_repo: str | None = None,
        fetch_clone_url: str | None = None,
    ) -> asyncio.Task[Response]:
        key = (push.org_id, push.push_id)
        active = self._push_tasks.get(key)
        if active is not None and not active.done():
            return active
        if self._closed or len(self._mirror_tasks) >= MIRROR_SLOTS + MIRROR_QUEUE_SIZE:
            raise HTTPException(status_code=503, detail="mirror capacity exceeded")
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

        def run_push(store: FactStore) -> Response:
            from .routers import forge

            if push.org_id != settings.org_id:
                raise ValueError("worker organization mismatch")
            forge._refresh_mirror(
                push, store, fetch_repo=fetch_repo, fetch_clone_url=fetch_clone_url
            )
            return JSONResponse({"completed": True})

        task = asyncio.create_task(self._run_mirror("push", run_push))
        self._mirror_tasks.add(task)
        self._push_tasks[key] = task

        def completed(done: asyncio.Task[Response]) -> None:
            self._mirror_tasks.discard(done)
            if self._push_tasks.get(key) is done:
                self._push_tasks.pop(key)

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

    async def close(self) -> None:
        self._closed = True
        tasks = self._query_tasks | self._mirror_tasks
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._query_tasks.clear()
        self._mirror_tasks.clear()
        self._push_tasks.clear()
        self._query_executor.shutdown(wait=False, cancel_futures=True)
        self._mirror_executor.shutdown(wait=False, cancel_futures=True)
        with self._engine_lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
                self._engine_url = None
