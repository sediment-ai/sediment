# SPDX-License-Identifier: AGPL-3.0-or-later
"""Evidence shares both admission slots with other queries and reports."""

from __future__ import annotations

import asyncio
import json
import threading

from fastapi import HTTPException
from fastapi.responses import JSONResponse
import pytest

from test_worker_processes import _wait_event, _wait_until_unlocked

EVIDENCE_KINDS = (
    "evidence-inventory",
    "evidence-manifest",
    "evidence-read",
    "context-retrieve",
    "context-discover",
    "context-selected",
    "context-evidence-inventory",
    "context-evidence-manifest",
    "context-evidence-read",
)


@pytest.mark.parametrize(
    ("first_kind", "second_kind"),
    [("evidence-inventory", kind) for kind in EVIDENCE_KINDS]
    + [
        ("model-report", "lifecycle-report"),
        ("model-report", "evidence-read"),
        ("evidence-read", "lifecycle-report"),
        ("commit", "session"),
    ],
)
def test_read_kinds_share_two_slots(first_kind, second_kind):
    from sediment_api import workers

    started = [threading.Event(), threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event(), threading.Event()]
    calls = 0

    def hold(index: int):
        def fn(store):
            nonlocal calls
            calls += 1
            started[index].set()
            release[index].wait(timeout=5)
            return JSONResponse({})

        return fn

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = []
        try:
            first = asyncio.create_task(supervisor.run(first_kind, hold(0)))
            pending.append(first)
            await _wait_event(started[0])
            second = asyncio.create_task(supervisor.run(second_kind, hold(1)))
            pending.append(second)
            await _wait_event(started[1])
            for kind in (
                *EVIDENCE_KINDS,
                "commit",
                "session",
                "model-report",
                "lifecycle-report",
            ):
                result = await supervisor.run(kind, lambda store: JSONResponse({}))
                assert result.status_code == 503
                assert json.loads(result.body) == {"detail": "work capacity exceeded"}
            assert calls == 2
            assert len(supervisor._query_tasks) == 2

            release[0].set()
            assert (await first).status_code == 200
            report = asyncio.create_task(supervisor.run("model-report", hold(2)))
            pending.append(report)
            await _wait_event(started[2])
            assert calls == 3
            assert not second.done()
            assert len(supervisor._query_tasks) == 2
            release[2].set()
            release[1].set()
            assert (await report).status_code == (await second).status_code == 200
        finally:
            for event in release:
                event.set()
            await supervisor.close()
            await asyncio.gather(*pending, return_exceptions=True)
        assert not supervisor._query_tasks

    asyncio.run(check())


@pytest.mark.parametrize("kind", EVIDENCE_KINDS)
@pytest.mark.parametrize("finish", ["cancel", "deadline", "failure", "representation"])
def test_evidence_finish_releases_capacity_and_preserves_sibling(
    monkeypatch, finish, kind
):
    from sediment_api import workers

    started = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    if finish == "deadline":
        monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 0.05)

    def first_job(store):
        started[0].set()
        release[0].wait(timeout=5)
        if finish == "failure":
            raise RuntimeError("private-detail")
        if finish == "representation":
            raise HTTPException(status_code=409, detail={"reason": "non_finite_number"})
        return JSONResponse({})

    def sibling_job(store):
        started[1].set()
        release[1].wait(timeout=5)
        return JSONResponse({})

    async def check():
        supervisor = workers.WorkerSupervisor()
        pending = []
        try:
            first = asyncio.create_task(supervisor.run(kind, first_job))
            pending.append(first)
            await _wait_event(started[0])
            if finish == "deadline":
                monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 5.0)
            sibling = asyncio.create_task(
                supervisor.run("evidence-inventory", sibling_job)
            )
            pending.append(sibling)
            await _wait_event(started[1])
            assert len(supervisor._query_tasks) == 2

            if finish == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            elif finish == "deadline":
                result = await first
                assert result.status_code == 503
                assert json.loads(result.body) == {"detail": "work budget exceeded"}
            else:
                release[0].set()
                result = await first
                if finish == "representation":
                    assert result.status_code == 409
                    assert json.loads(result.body) == {
                        "detail": {"reason": "non_finite_number"}
                    }
                else:
                    assert result.status_code == 500
                    assert json.loads(result.body) == {"detail": "work failed"}
            release[0].set()
            await _wait_until_unlocked(supervisor._query_slots)
            assert not sibling.done()
            assert len(supervisor._query_tasks) == 1
            monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 5.0)
            assert (
                await supervisor.run("model-report", lambda store: JSONResponse({}))
            ).status_code == 200
            assert not sibling.done()
            release[1].set()
            assert (await sibling).status_code == 200
        finally:
            for event in release:
                event.set()
            await supervisor.close()
            await asyncio.gather(*pending, return_exceptions=True)
        assert not supervisor._query_tasks

    asyncio.run(check())


def test_close_stops_active_evidence_slots_and_refuses_admission():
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
        pending = []
        try:
            for index, kind in enumerate(("evidence-read", "context-retrieve")):
                task = asyncio.create_task(supervisor.run(kind, hold(index)))
                pending.append(task)
                await _wait_event(started[index])
            assert len(supervisor._query_tasks) == 2
            await supervisor.close()
            assert not supervisor._query_tasks
            for kind in ("evidence-read", "model-report"):
                result = await supervisor.run(kind, lambda store: JSONResponse({}))
                assert result.status_code == 503
                assert json.loads(result.body) == {"detail": "work capacity exceeded"}
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize("kind", ["inventory", "manifest", "read"])
def test_evidence_public_routes_obey_worker_deadline(client, monkeypatch, kind):
    from sediment_api import workers

    release = threading.Event()
    monkeypatch.setattr(
        workers.WorkerSupervisor,
        "_execute",
        lambda self, k, fn, budget: (release.wait(5), JSONResponse({}))[1],
    )
    monkeypatch.setattr(workers, "QUERY_BUDGET_SECONDS", 0.05)
    auth = {"Authorization": "Bearer test-operator-token-3a7e-2f6c"}
    try:
        if kind == "read":
            response = client.post(
                "/query/evidence/read",
                headers=auth,
                json={
                    "schema_version": 1,
                    "session_id": "s",
                    "references": [
                        {
                            "inference_call_id": "call",
                            "side": "input",
                            "message_index": 0,
                            "part_index": 0,
                        }
                    ],
                },
            )
        else:
            response = client.get(
                "/query/evidence" + ("/manifest" if kind == "manifest" else ""),
                headers=auth,
                params={"session_id": "s", "inference_call_id": "call"},
            )
    finally:
        release.set()
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert not client.app.state.workers._query_tasks
    assert client.get("/health").status_code == 200
