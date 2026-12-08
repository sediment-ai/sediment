# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded context helpers repeat the Session boundary independently of HTTP admission."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from sediment_api.config import settings
from sediment_api.routers import query
from sediment_api.workers import WorkerSupervisor

from test_context_query import TOKEN


class NoStorage:
    def read_snapshot(self):
        pytest.fail("unauthorized worker opened a Fact snapshot")


@pytest.fixture
def worker_grant(monkeypatch):
    monkeypatch.setattr(settings, "retrieval_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "retrieval_session_id", None)
    monkeypatch.setattr(settings, "retrieval_session_ids", ["allowed"])


def test_worker_rechecks_membership_before_storage(worker_grant):
    selection = query.ContextSelectedRequest(
        schema_version=1, session_id="forbidden-session", query="goal"
    )
    with pytest.raises(HTTPException) as failure:
        query._run_context_retrieve(
            NoStorage(), selection, session_id=selection.session_id, scoped=True
        )
    assert failure.value.status_code == 403
    assert "forbidden-session" not in failure.value.detail


@pytest.mark.parametrize(
    "kind", ["context-retrieve", "context-discover", "context-selected"]
)
def test_worker_rechecks_disabled_grant_before_storage(worker_grant, monkeypatch, kind):
    monkeypatch.setattr(settings, "retrieval_token", None)
    monkeypatch.setattr(settings, "retrieval_session_ids", None)
    with pytest.raises(HTTPException) as failure:
        if kind == "context-discover":
            query._run_context_discover(
                NoStorage(),
                query.ContextDiscoveryRequest(schema_version=1, query="goal"),
            )
        elif kind == "context-selected":
            selection = query.ContextSelectedRequest(
                schema_version=1, session_id="allowed", query="goal"
            )
            query._run_context_retrieve(
                NoStorage(), selection, session_id=selection.session_id, scoped=True
            )
        else:
            query._run_context_retrieve(
                NoStorage(),
                query.ContextRetrievalRequest(schema_version=1, query="goal"),
            )
    assert failure.value.status_code == 404


def test_worker_never_defaults_plural_grant_for_legacy(worker_grant):
    with pytest.raises(HTTPException) as failure:
        query._run_context_retrieve(
            NoStorage(),
            query.ContextRetrievalRequest(schema_version=1, query="goal"),
        )
    assert failure.value.status_code == 404


def test_worker_refusal_returns_403_and_404_without_lookup(client, worker_grant):
    selected = query.ContextSelectedRequest(
        schema_version=1, session_id="forbidden-session", query="goal"
    )
    legacy = query.ContextRetrievalRequest(schema_version=1, query="goal")

    async def check():
        supervisor = WorkerSupervisor()
        try:
            response = await supervisor.run(
                "context-selected",
                lambda store: query._run_context_retrieve(
                    store, selected, session_id=selected.session_id, scoped=True
                ),
            )
            assert response.status_code == 403
            assert "forbidden-session" not in response.body.decode()
            assert json.loads(response.body)["detail"]
            response = await supervisor.run(
                "context-retrieve",
                lambda store: query._run_context_retrieve(store, legacy),
            )
            assert response.status_code == 404
            assert not supervisor._query_tasks
        finally:
            await supervisor.close()

    asyncio.run(check())
