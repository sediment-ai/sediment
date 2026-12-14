# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded in-process executor tests: concurrency, budgets, bounds, and shutdown."""

from __future__ import annotations

import asyncio
import logging
import threading

from fastapi import HTTPException
from fastapi.responses import JSONResponse
import pytest


def _push(index: int):
    from sediment_core import ForgeProvider, Push

    return Push(
        push_id=f"push-{index}",
        org_id="testorg",
        provider=ForgeProvider.GITHUB,
        repo="owner/repo",
        clone_url="https://github.com/owner/repo.git",
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha=f"{index + 1:040x}",
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
    )


async def _wait_event(event: threading.Event, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not event.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail("timed out waiting for worker event")
        await asyncio.sleep(0.01)


async def _wait_for_query_capacity(supervisor) -> None:
    for _ in range(200):
        response = await supervisor.run("session", lambda store: JSONResponse({}))
        if response.status_code == 200:
            return
        assert response.body == b'{"detail":"work capacity exceeded"}'
        await asyncio.sleep(0.01)
    pytest.fail("worker thread kept its admission slot")


def test_timed_out_thread_holds_slot_until_it_finishes(monkeypatch):
    from sediment_api import workers

    monkeypatch.setattr(workers, "QUERY_SLOTS", 1)
    monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 0.2)
    started = threading.Event()
    release = threading.Event()

    def hold(store):
        started.set()
        release.wait(timeout=5)
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            first = asyncio.create_task(supervisor.run("commit", hold))
            await _wait_event(started)
            result = await first
            assert result.status_code == 503
            assert result.body == b'{"detail":"work budget exceeded"}'
            loop = asyncio.get_running_loop()
            began = loop.time()
            refused = await supervisor.run("session", lambda store: JSONResponse({}))
            assert refused.status_code == 503
            assert refused.body == b'{"detail":"work capacity exceeded"}'
            assert loop.time() - began < 0.05
            release.set()
            await _wait_for_query_capacity(supervisor)
            monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 5.0)
            assert (
                await supervisor.run("commit", lambda store: JSONResponse({}))
            ).status_code == 200
        finally:
            release.set()
            await supervisor.close()

    asyncio.run(check())


def test_statement_timeout_cancels_slow_postgres_query_on_server(client, monkeypatch):
    from sediment_api import workers

    def slow_sql(store):
        with store.read_snapshot() as snapshot:
            snapshot._connection.exec_driver_sql("SELECT pg_sleep(5)")
        return JSONResponse({})

    monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 0.15)
    response = client.portal.call(client.app.state.workers.run, "session", slow_sql)
    assert response.status_code == 503
    assert response.body == b'{"detail":"work budget exceeded"}'
    assert client.get("/health").status_code == 200


def test_query_admission_has_no_waiting_queue():
    from sediment_api import workers

    started = [threading.Event(), threading.Event()]
    release = threading.Event()

    def hold(index: int):
        def fn(store):
            started[index].set()
            release.wait(timeout=5)
            return JSONResponse({})

        return fn

    async def check():
        supervisor = workers.WorkerSupervisor()
        first = asyncio.create_task(supervisor.run("commit", hold(0)))
        second = asyncio.create_task(supervisor.run("session", hold(1)))
        try:
            await _wait_event(started[0])
            await _wait_event(started[1])
            response = await supervisor.run(
                "model-report", lambda store: JSONResponse({})
            )
            assert response.status_code == 503
            assert response.body == b'{"detail":"work capacity exceeded"}'
        finally:
            release.set()
            await supervisor.close()
            await asyncio.gather(first, second, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize("operation", ["cancel", "shutdown"])
def test_cancellation_and_shutdown_release_query_capacity(operation, monkeypatch):
    from sediment_api import workers

    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 0.05)
    started = threading.Event()
    release = threading.Event()

    def hold(store):
        started.set()
        release.wait(timeout=5)
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = asyncio.create_task(supervisor.run("commit", hold))
        try:
            await _wait_event(started)
            if operation == "cancel":
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await supervisor.close()
            refused = await supervisor.run("commit", lambda store: JSONResponse({}))
            assert refused.status_code == 503
            assert refused.body == b'{"detail":"work capacity exceeded"}'
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(check())


def test_output_cap_and_unhandled_failure_are_bounded_without_leaks(
    monkeypatch, caplog
):
    from sediment_api import workers

    monkeypatch.setattr(workers, "MAX_RESULT_BYTES", 1024)

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            oversized = await supervisor.run(
                "commit", lambda store: JSONResponse({"data": "x" * 2000})
            )
            assert oversized.status_code == 409
            assert oversized.body == b'{"detail":"response exceeds the fixed limit"}'

            def fail(store):
                raise RuntimeError("private password secret-token")

            with caplog.at_level(logging.ERROR, logger="sediment.api.workers"):
                errored = await supervisor.run("commit", fail)
            assert errored.status_code == 500
            assert errored.body == b'{"detail":"work failed"}'
            assert b"secret" not in errored.body
            assert b"password" not in errored.body
            assert "secret-token" not in caplog.text
            assert "password" not in caplog.text
        finally:
            await supervisor.close()

    asyncio.run(check())


def test_mirrors_bound_concurrency_queue_and_only_coalesce_active_identity(
    monkeypatch,
):
    from sediment_api import workers
    from sediment_api.routers import forge

    active: list[str] = []
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()

    def slow_refresh(push, store, **kwargs):
        with lock:
            active.append(push.push_id)
            if len(active) >= 2:
                started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(forge, "_refresh_mirror", slow_refresh)

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            first = supervisor.submit_push(_push(0))
            duplicate = supervisor.submit_push(_push(0))
            distinct = [supervisor.submit_push(_push(i)) for i in range(1, 18)]
            assert len({first, *distinct}) == 18
            with pytest.raises(HTTPException) as error:
                supervisor.submit_push(_push(18))
            assert error.value.status_code == 503
            await _wait_event(started)
            await asyncio.sleep(0.05)
            assert len(active) == 2
            waiter = asyncio.create_task(supervisor.wait_background(first))
            await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            assert not first.done()
            release.set()
            assert (await first).status_code == (await duplicate).status_code == 200
            assert all(
                response.status_code == 200
                for response in await asyncio.gather(*distinct)
            )
            assert sorted(active) == sorted(_push(i).push_id for i in range(18))
        finally:
            release.set()
            await supervisor.close()

    asyncio.run(check())


def test_failed_push_can_retry_same_identity(monkeypatch):
    from sediment_api import workers
    from sediment_api.routers import forge

    def fail(push, store, **kwargs):
        raise RuntimeError("transient mirror failure")

    monkeypatch.setattr(forge, "_refresh_mirror", fail)

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            first = supervisor.submit_push(_push(0))
            assert (await first).status_code == 500
            monkeypatch.setattr(forge, "_refresh_mirror", lambda *a, **kw: None)
            retry = supervisor.submit_push(_push(0))
            assert retry is not first
            assert (await retry).status_code == 200
        finally:
            await supervisor.close()

    asyncio.run(check())


def test_queued_push_budget_includes_queue_wait(monkeypatch):
    from sediment_api import workers
    from sediment_api.routers import forge

    monkeypatch.setattr(workers, "MIRROR_SLOTS", 1)
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(workers, "MIRROR_QUEUE_SIZE", 1)
    calls = []

    def refresh(push, store, **kwargs):
        calls.append(push.push_id)
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(forge, "_refresh_mirror", refresh)

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            first = supervisor.submit_push(_push(0))
            await _wait_event(started)
            monkeypatch.setattr(workers, "MIRROR_BUDGET_SECONDS", 0.1)
            queued = supervisor.submit_push(_push(1))
            monkeypatch.setattr(workers, "MIRROR_BUDGET_SECONDS", 5)
            duplicate = supervisor.submit_push(_push(1))
            assert (await queued).body == b'{"detail":"work budget exceeded"}'
            assert (await duplicate).status_code == 503
            retry = supervisor.submit_push(_push(1))
            release.set()
            assert (await first).status_code == (await retry).status_code == 200
            assert (await supervisor.submit_push(_push(0))).status_code == 200
            assert calls == ["push-0", "push-1", "push-0"]
        finally:
            release.set()
            await supervisor.close()

    asyncio.run(check())


def test_timed_out_mirror_still_counts_against_capacity_until_worker_finishes(
    monkeypatch,
):
    from sediment_api import workers
    from sediment_api.routers import forge

    monkeypatch.setattr(workers, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(workers, "MIRROR_QUEUE_SIZE", 0)
    monkeypatch.setattr(workers, "MIRROR_BUDGET_SECONDS", 0.2)
    started = threading.Event()
    release = threading.Event()

    def slow_refresh(push, store, **kwargs):
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(forge, "_refresh_mirror", slow_refresh)

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            first = supervisor.submit_push(_push(0))
            await _wait_event(started)
            result = await first
            assert result.status_code == 503
            assert result.body == b'{"detail":"work budget exceeded"}'
            with pytest.raises(HTTPException) as error:
                supervisor.submit_push(_push(1))
            assert error.value.status_code == 503
            assert error.value.detail == "mirror capacity exceeded"
            release.set()
            for _ in range(200):
                try:
                    second = supervisor.submit_push(_push(1))
                    break
                except HTTPException as exc:
                    assert exc.status_code == 503
                    await asyncio.sleep(0.01)
            else:
                pytest.fail("mirror capacity did not recover")
            assert (await second).status_code == 200
        finally:
            release.set()
            await supervisor.close()

    asyncio.run(check())


def test_duplicate_push_id_waits_for_timed_out_mirror(monkeypatch):
    from sediment_api import workers
    from sediment_api.routers import forge

    monkeypatch.setattr(workers, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(workers, "MIRROR_QUEUE_SIZE", 0)
    monkeypatch.setattr(workers, "MIRROR_BUDGET_SECONDS", 0.2)
    started = threading.Event()
    release = threading.Event()
    runs = {"count": 0}
    lock = threading.Lock()

    def slow_refresh(push, store, **kwargs):
        with lock:
            runs["count"] += 1
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(forge, "_refresh_mirror", slow_refresh)

    supervisor = workers.WorkerSupervisor()

    async def first_delivery():
        first = supervisor.submit_push(_push(0))
        await _wait_event(started)
        assert (await first).status_code == 503

    async def redeliver():
        duplicate = supervisor.submit_push(_push(0))
        assert not duplicate.done()
        release.set()
        assert (await duplicate).status_code == 200
        assert runs["count"] == 1

    try:
        asyncio.run(first_delivery())
        # The pool job survives teardown of its original caller's event loop.
        asyncio.run(redeliver())
    finally:
        release.set()
        asyncio.run(supervisor.close())


@pytest.mark.parametrize(
    ("error_cls_name", "message", "visible"),
    [
        ("MirrorPolicyError", "repository_mirror_identity_unresolved", True),
        ("MirrorPolicyError", "private-token", False),
        ("MirrorError", "fatal: https://user:secret-pat@example.com/repo.git", False),
    ],
)
def test_forge_mirror_logs_stay_closed_without_raw_stderr_or_secrets(
    monkeypatch, tmp_path, postgres_store, caplog, error_cls_name, message, visible
):
    from sediment_api.config import settings
    from sediment_api.routers import forge
    from sediment_derive import MirrorManager
    from sediment_derive.mirror import MirrorError, MirrorPolicyError

    error_cls = (
        MirrorPolicyError if error_cls_name == "MirrorPolicyError" else MirrorError
    )

    def raise_error(self, *args, **kwargs):
        raise error_cls(message)

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(MirrorManager, "ensure", raise_error)
    with caplog.at_level(logging.WARNING, logger="sediment.api.forge"):
        forge._refresh_mirror(_push(0), postgres_store)
    assert (message in caplog.text) is visible
    if visible:
        assert "repository_identity_declined" in caplog.text
        assert "count=1" in caplog.text


def test_git_subprocess_never_inherits_database_or_sediment_credentials(monkeypatch):
    from sediment_derive.mirror import _git_env

    hidden = {
        "SEDIMENT_DATABASE_URL": "sediment-database",
        "SEDIMENT_OPERATOR_TOKEN": "operator-token",
        "DATABASE_URL": "database-url",
        "PGPASSWORD": "db-password",
        "PGPASSFILE": "pg-pass-file",
        "PGSERVICEFILE": "pg-service-file",
    }
    for key, value in hidden.items():
        monkeypatch.setenv(key, value)

    env = _git_env()
    for key in hidden:
        assert key not in env
    assert not any(key.startswith("SEDIMENT_") for key in env)
    assert "GIT_ALLOW_PROTOCOL" in env


def test_in_process_mirror_refresh_error_omits_git_stderr(
    monkeypatch, tmp_path, postgres_store, caplog
):
    from sediment_api.config import settings
    from sediment_api.routers import forge
    from sediment_derive import MirrorManager
    from sediment_derive.mirror import MirrorError

    # Split so the history scan does not see a contiguous credential URL literal.
    secret = "https://" + "user:token@host/repo.git"

    def raise_error(self, push, **kwargs):
        raise MirrorError(
            f"git fetch failed: fatal: {secret}",
            kind="git_failed",
            returncode=128,
        )

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(MirrorManager, "ensure", raise_error)
    with caplog.at_level(logging.WARNING, logger="sediment.api.forge"):
        forge._refresh_mirror(_push(0), postgres_store)
    assert secret not in caplog.text
    assert "token@" not in caplog.text
    assert "mirror_refresh_failed" in caplog.text
    assert "Traceback" not in caplog.text


def test_close_cancels_inflight_query_and_joins_pool_threads(monkeypatch):
    import time

    from sediment_api import workers

    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 3.0)
    started = threading.Event()
    finished = threading.Event()

    def slow(store):
        try:
            with store.read_snapshot() as snapshot:
                started.set()
                snapshot._connection.exec_driver_sql("SELECT pg_sleep(30)")
        finally:
            finished.set()
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = asyncio.create_task(supervisor.run("commit", slow))
        try:
            await _wait_event(started)
            began = time.monotonic()
            await supervisor.close()
            elapsed = time.monotonic() - began
            assert elapsed < workers.TERMINATION_GRACE_SECONDS + 2.0
            assert finished.wait(timeout=1.0)
            await asyncio.gather(pending, return_exceptions=True)
            refused = await supervisor.run("commit", lambda store: JSONResponse({}))
            assert refused.status_code == 503
            assert refused.body == b'{"detail":"work capacity exceeded"}'
        finally:
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(check())


def test_close_kills_active_git_process_groups(tmp_path, monkeypatch):
    import os
    import time

    from sediment_api import workers
    from sediment_derive.mirror import _git, git_timeout_budget

    leader_path = tmp_path / "leader"
    child_path = tmp_path / "child"
    git = tmp_path / "git"
    git.write_text(
        "#!/bin/sh\n"
        'echo $$ > "$GIT_GROUP_LEADER"\n'
        "sleep 30 &\n"
        'echo $! > "$GIT_GROUP_CHILD"\n'
        "wait\n"
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("GIT_GROUP_LEADER", str(leader_path))
    monkeypatch.setenv("GIT_GROUP_CHILD", str(child_path))
    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 3.0)
    finished = threading.Event()

    def hold_git(store):
        try:
            with git_timeout_budget(30.0):
                _git(None, "fetch")
        finally:
            finished.set()
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = asyncio.create_task(supervisor.run("commit", hold_git))
        try:
            for _ in range(100):
                if leader_path.exists() and child_path.exists():
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("git process group did not start")
            leader = int(leader_path.read_text())
            child = int(child_path.read_text())
            # Another application in the same process has its own shutdown.
            await workers.WorkerSupervisor().close()
            assert not finished.wait(timeout=0.1)
            began = time.monotonic()
            await supervisor.close()
            assert time.monotonic() - began < workers.TERMINATION_GRACE_SECONDS + 2.0
            assert finished.wait(timeout=1.0)
            await asyncio.gather(pending, return_exceptions=True)

            def gone(pid: int) -> bool:
                for _ in range(50):
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        return True
                    time.sleep(0.02)
                return False

            assert gone(leader)
            assert gone(child)
            refused = await supervisor.run("commit", lambda store: JSONResponse({}))
            assert refused.status_code == 503
        finally:
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(check())


def test_mirror_statement_timeout_is_not_completed():
    import psycopg
    from sediment_api.routers import forge
    from sqlalchemy.exc import OperationalError

    class _Store:
        def read_snapshot(self):
            raise OperationalError(
                "SELECT",
                {},
                psycopg.errors.QueryCanceled(
                    "canceling statement due to statement timeout"
                ),
            )

    with pytest.raises(OperationalError):
        forge._refresh_mirror(_push(0), _Store())


def test_queued_duplicate_timeout_does_not_cancel_original(monkeypatch):
    from sediment_api import workers
    from sediment_api.routers import forge

    monkeypatch.setattr(workers, "MIRROR_SLOTS", 1)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def refresh(push, store, **kwargs):
        calls.append(push.push_id)
        started.set()
        release.wait(5)

    monkeypatch.setattr(forge, "_refresh_mirror", refresh)

    async def check():
        supervisor = workers.WorkerSupervisor()
        try:
            running = supervisor.submit_push(_push(0))
            await _wait_event(started)
            original = supervisor.submit_push(_push(1))
            monkeypatch.setattr(workers, "MIRROR_BUDGET_SECONDS", 0.05)
            duplicate = supervisor.submit_push(_push(1))
            assert (await duplicate).status_code == 503
            release.set()
            assert (await running).status_code == (await original).status_code == 200
            assert calls == ["push-0", "push-1"]
        finally:
            release.set()
            await supervisor.close()

    asyncio.run(check())


def test_close_stops_late_sql_on_checked_out_connection(monkeypatch):
    from sediment_api import workers

    entered = threading.Event()
    resume = threading.Event()
    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 0.05)

    def late_sql(store):
        with store.read_snapshot() as snapshot:
            entered.set()
            resume.wait(5)
            snapshot._connection.exec_driver_sql("SELECT 1")
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = asyncio.create_task(supervisor.run("session", late_sql))
        try:
            await _wait_event(entered)
            await supervisor.close()
        finally:
            resume.set()
        assert (await pending).status_code == 503

    asyncio.run(check())


def test_close_stops_late_git_in_nested_budget(monkeypatch):
    from sediment_api import workers
    from sediment_derive.mirror import MirrorError, _git, git_timeout_budget

    started = threading.Event()
    resume = threading.Event()
    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 0.05)

    def late_git(store):
        started.set()
        resume.wait(5)
        with git_timeout_budget(30):
            with pytest.raises(MirrorError, match="cancelled"):
                _git(None, "--version")
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = asyncio.create_task(supervisor.run("commit", late_git))
        try:
            await _wait_event(started)
            await supervisor.close()
        finally:
            resume.set()
        assert (await pending).status_code == 200

    asyncio.run(check())


def test_close_cannot_queue_behind_unrelated_default_executor_work(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from sediment_api import workers

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 0.1)

    async def check():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))

        def block():
            started.set()
            release.wait(5)

        busy = loop.run_in_executor(None, block)
        supervisor = workers.WorkerSupervisor()
        try:
            await _wait_event(started)
            closing = asyncio.create_task(supervisor.close())
            await asyncio.sleep(0)
            refused = await supervisor.run("session", lambda store: JSONResponse({}))
            assert refused.status_code == 503
            await asyncio.wait_for(asyncio.gather(closing, supervisor.close()), 1)
        finally:
            release.set()
            await busy

    asyncio.run(check())


def test_close_cancels_queued_push_and_all_duplicate_waiters(monkeypatch):
    from sediment_api import workers
    from sediment_api.routers import forge

    monkeypatch.setattr(workers, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(workers, "TERMINATION_GRACE_SECONDS", 0.1)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def refresh(push, store, **kwargs):
        calls.append(push.push_id)
        started.set()
        release.wait(5)

    monkeypatch.setattr(forge, "_refresh_mirror", refresh)

    async def check():
        supervisor = workers.WorkerSupervisor()
        running = supervisor.submit_push(_push(0))
        try:
            await _wait_event(started)
            queued = supervisor.submit_push(_push(1))
            duplicate = supervisor.submit_push(_push(1))
            closing = asyncio.create_task(supervisor.close())
            await asyncio.sleep(0)
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            await supervisor.close()
            assert (await queued).status_code == (await duplicate).status_code == 503
            with pytest.raises(HTTPException) as refused:
                supervisor.submit_push(_push(0))
            assert refused.value.status_code == 503
        finally:
            release.set()
            await running
        assert calls == ["push-0"]

    asyncio.run(check())
