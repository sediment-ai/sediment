# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contract, tenancy, auth, dedup, and fail-soft tests for POST /v1/events."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sediment_capture import EventSkipReason, MAX_EVENTS_PER_BATCH, MAX_TEXT_BYTES
from sediment_core import AgentHarness, ForgeProvider, InteractionMode, Push

from sediment_api.config import settings, IngestCredential
from sediment_api.main import app

AUTH = {"Authorization": "Bearer test-ingest-token-3a7e-9d21"}
OCCURRED_AT = "2026-07-08T21:55:25.478460+00:00"
COMMIT_SHA = "a" * 40


def _store():
    return app.state.fact_store


def _decision_event(**overrides: object) -> dict[str, object]:
    return {
        "kind": "developer_decision",
        "session_id": "sess-ev-1",
        "user_id": "dev-1",
        "agent_harness": "pi",
        "file_path": "/repo/app.py",
        "accepted": True,
        "explicit": False,
        "interaction_mode": "agent",
        "call_id": "call-dec-1",
        "tool_name": "edit",
        "occurred_at": OCCURRED_AT,
        **overrides,
    }


def _observation_event(**overrides: object) -> dict[str, object]:
    return {
        "kind": "edit_observation",
        "session_id": "sess-ev-1",
        "user_id": "dev-1",
        "agent_harness": "claude-code",
        "file_path": "/repo/app.py",
        "call_id": "call-obs-1",
        "tool_name": "Edit",
        "applied_text": "x = 1",
        "observed_file_text": "x = 2",
        "edit_part_index": 0,
        "external_lines_added": 2,
        "external_lines_removed": 1,
        "occurred_at": OCCURRED_AT,
        **overrides,
    }


def _rejected_event(**overrides: object) -> dict[str, object]:
    return {
        "kind": "rejected_edit",
        "session_id": "sess-ev-1",
        "user_id": "dev-1",
        "agent_harness": "claude-code",
        "file_path": "/repo/other.py",
        "call_id": "call-rej-1",
        "tool_name": "Edit",
        "proposed": "def worse(): pass",
        "occurred_at": OCCURRED_AT,
        **overrides,
    }


def _retry_event(**overrides: object) -> dict[str, object]:
    return {
        "kind": "retry_linkage",
        "session_id": "sess-ev-1",
        "user_id": "dev-1",
        "agent_harness": "claude-code",
        "file_path": "/repo/other.py",
        "tool_name": "Edit",
        "rejected_call_id": "call-rej-1",
        "accepted_call_id": "call-acc-1",
        "occurred_at": OCCURRED_AT,
        **overrides,
    }


def _commit_observation_event(**overrides: object) -> dict[str, object]:
    return {
        "kind": "session_commit_observation",
        "session_id": "sess-ev-1",
        "repo": "Acme/Widget",
        "commit_sha": COMMIT_SHA.upper(),
        "source_push_id": "push-ev-1",
        **overrides,
    }


def _batch(*events: object) -> dict[str, object]:
    return {"schema_version": 1, "events": list(events)}


def test_all_five_event_kinds_store_and_dedup_idempotently(
    client: TestClient, caplog
) -> None:
    caplog.set_level("INFO", logger="sediment.api.events")
    push = Push(
        push_id="push-ev-1",
        org_id=settings.org_id,
        provider=ForgeProvider.GITHUB,
        repo="acme/widget",
        repository_provider=ForgeProvider.GITHUB,
        repository_host="github.com",
        repository_id="12345",
        clone_url="https://github.com/acme/widget.git",
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha=COMMIT_SHA,
    )
    assert _store().store_push(push) is True

    payload = _batch(
        _decision_event(),
        _observation_event(),
        _rejected_event(),
        _retry_event(),
        _commit_observation_event(
            repository_provider="github",
            repository_host="github.com",
            repository_id="12345",
        ),
    )

    first = client.post("/v1/events", json=payload, headers=AUTH)
    assert first.status_code == 200
    assert first.json() == {"stored": 5, "duplicates": 0, "skipped": {}}

    store = _store()
    [decision] = store.read_decisions(settings.org_id)
    assert (decision.agent_harness, decision.call_id, decision.accepted) == (
        AgentHarness.PI,
        "call-dec-1",
        True,
    )
    assert decision.explicit is False
    assert decision.interaction_mode is InteractionMode.AGENT
    assert decision.raw == {"tool_name": "edit"}

    [observation] = store.read_edit_observations(settings.org_id)
    assert (
        observation.call_id,
        observation.applied_text,
        observation.observed_file_text,
    ) == (
        "call-obs-1",
        "x = 1",
        "x = 2",
    )
    assert (
        observation.edit_part_index,
        observation.external_lines_added,
        observation.external_lines_removed,
    ) == (0, 2, 1)

    [rejected] = store.read_rejected_edits(settings.org_id)
    assert (rejected.call_id, rejected.proposed) == ("call-rej-1", "def worse(): pass")

    [retry] = store.read_retry_linkages(settings.org_id)
    assert (retry.rejected_call_id, retry.accepted_call_id, retry.raw) == (
        "call-rej-1",
        "call-acc-1",
        {},
    )

    [commit_obs] = store.read_session_commit_observations(settings.org_id)
    assert (
        commit_obs.session_id,
        commit_obs.repo,
        commit_obs.commit_sha,
        commit_obs.source_push_id,
        commit_obs.repository_id,
    ) == ("sess-ev-1", "acme/widget", COMMIT_SHA, "push-ev-1", "12345")

    replay = client.post("/v1/events", json=payload, headers=AUTH)
    assert replay.status_code == 200
    assert replay.json() == {"stored": 0, "duplicates": 5, "skipped": {}}
    assert len(store.read_decisions(settings.org_id)) == 1
    assert len(store.read_edit_observations(settings.org_id)) == 1
    assert len(store.read_rejected_edits(settings.org_id)) == 1
    assert len(store.read_retry_linkages(settings.org_id)) == 1
    assert len(store.read_session_commit_observations(settings.org_id)) == 1

    receipts = [r for r in caplog.records if r.message.startswith("events_received")]
    assert len(receipts) == 2
    assert receipts[0].org_id == settings.org_id
    assert receipts[0].stored == 5
    assert receipts[1].duplicates == 5


def test_local_session_commit_observation_stores_without_push(
    client: TestClient,
) -> None:
    payload = _batch(
        _commit_observation_event(
            source_push_id=f"local-post-commit:{COMMIT_SHA}",
            repository_provider="github",
            repository_host="github.com",
            repository_id="12345",
        )
    )
    first = client.post("/v1/events", json=payload, headers=AUTH)
    assert first.status_code == 200
    assert first.json() == {"stored": 1, "duplicates": 0, "skipped": {}}

    replay = client.post("/v1/events", json=payload, headers=AUTH)
    assert replay.status_code == 200
    assert replay.json() == {"stored": 0, "duplicates": 1, "skipped": {}}

    missing_identity = client.post(
        "/v1/events",
        json=_batch(
            _commit_observation_event(source_push_id=f"local-post-commit:{COMMIT_SHA}")
        ),
        headers=AUTH,
    )
    assert missing_identity.status_code == 200
    assert missing_identity.json() == {
        "stored": 0,
        "duplicates": 0,
        "skipped": {"invalid_event": 1},
    }


def test_cursor_write_decision_uses_deterministic_id_across_receipt_times(
    client: TestClient,
) -> None:
    first_event = _decision_event(
        agent_harness="cursor",
        file_path="",
        accepted=True,
        explicit=False,
        call_id="cursor-call-1",
        tool_name="Write",
        occurred_at="2026-07-08T21:55:25+00:00",
    )
    later_event = {**first_event, "occurred_at": "2026-07-08T21:55:29+00:00"}

    first = client.post("/v1/events", json=_batch(first_event), headers=AUTH)
    assert first.status_code == 200
    assert first.json() == {"stored": 1, "duplicates": 0, "skipped": {}}
    [retained] = _store().read_decisions(settings.org_id)
    assert retained.decision_id.startswith("cursor-write-v1:")
    assert retained.occurred_at == datetime(2026, 7, 8, 21, 55, 25, tzinfo=UTC)

    replay = client.post("/v1/events", json=_batch(later_event), headers=AUTH)
    assert replay.status_code == 200
    assert replay.json() == {"stored": 0, "duplicates": 1, "skipped": {}}
    assert _store().read_decisions(settings.org_id) == [retained]


def test_fail_soft_skips_invalid_items_without_dropping_valid_siblings(
    client: TestClient,
) -> None:
    oversized = "x" * (MAX_TEXT_BYTES + 1)
    payload = _batch(
        None,  # malformed_event
        {"session_id": "s"},  # malformed_discriminator (missing kind)
        {"kind": 123},  # malformed_discriminator (non-string kind)
        {"kind": "unknown_fact"},  # unsupported_kind
        _observation_event(call_id="too-big", applied_text=oversized),  # oversized_text
        _rejected_event(call_id="too-big-rej", proposed=oversized),  # oversized_text
        _decision_event(agent_harness="unregistered"),  # invalid_event
        _decision_event(org_id="foreign-org"),  # client_org_id (foreign)
        _decision_event(org_id=settings.org_id),  # client_org_id (matching)
        _decision_event(accepted="yes"),  # invalid_event (strict bool)
        _retry_event(rejected_call_id="same", accepted_call_id="same"),  # invalid_event
        _commit_observation_event(
            source_push_id="missing-push",
            repository_provider="github",
            repository_host="github.com",
            repository_id="99999",
        ),  # repository_identity_conflict
        _decision_event(call_id="good-sibling"),  # valid!
    )

    resp = client.post("/v1/events", json=payload, headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "stored": 1,
        "duplicates": 0,
        "skipped": {
            EventSkipReason.CLIENT_ORG_ID.value: 2,
            EventSkipReason.INVALID_EVENT.value: 3,
            EventSkipReason.MALFORMED_DISCRIMINATOR.value: 2,
            EventSkipReason.MALFORMED_EVENT.value: 1,
            EventSkipReason.OVERSIZED_TEXT.value: 2,
            EventSkipReason.REPOSITORY_IDENTITY_CONFLICT.value: 1,
            EventSkipReason.UNSUPPORTED_KIND.value: 1,
        },
    }
    assert body["stored"] + body["duplicates"] + sum(body["skipped"].values()) == len(
        payload["events"]
    )
    [decision] = _store().read_decisions(settings.org_id)
    assert decision.call_id == "good-sibling"
    assert decision.org_id == settings.org_id


def test_empty_events_batch_returns_zero_counts(client: TestClient) -> None:
    resp = client.post("/v1/events", json=_batch(), headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == {"stored": 0, "duplicates": 0, "skipped": {}}


@pytest.mark.parametrize(
    "bad_envelope",
    [
        [],
        "not-an-object",
        {},
        {"schema_version": 2, "events": []},
        {"schema_version": "1", "events": []},
        {"schema_version": True, "events": []},
        {"schema_version": 1, "events": "not-a-list"},
        {"schema_version": 1, "events": [], "org_id": "other-org"},
        {"schema_version": 1, "events": [], "extra": 1},
    ],
)
def test_structurally_invalid_envelopes_return_422(
    client: TestClient, bad_envelope: object
) -> None:
    resp = client.post("/v1/events", json=bad_envelope, headers=AUTH)
    assert resp.status_code == 422


def test_envelope_over_max_events_per_batch_returns_422(client: TestClient) -> None:
    resp = client.post(
        "/v1/events",
        json={"schema_version": 1, "events": [{}] * (MAX_EVENTS_PER_BATCH + 1)},
        headers=AUTH,
    )
    assert resp.status_code == 422


def test_auth_authorities_on_events_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        settings,
        "ingest_tokens",
        {
            "hook-client": IngestCredential(
                scope="ingest:client",
                token=SecretStr("ingest-token-for-events-1234567890"),
            )
        },
    )
    monkeypatch.setattr(
        settings,
        "retrieval_token",
        SecretStr("retrieval-token-for-events-1234567890"),
    )
    monkeypatch.setattr(settings, "retrieval_session_id", "sess-retrieval")

    body = _batch(_decision_event(call_id="auth-ingest"))
    assert client.post("/v1/events", json=body).status_code == 401
    assert (
        client.post(
            "/v1/events", json=body, headers={"Authorization": "Bearer wrong-token"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/events",
            json=body,
            headers={"Authorization": "Bearer retrieval-token-for-events-1234567890"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/events",
            json=body,
            headers={"Authorization": "Bearer ingest-token-for-events-1234567890"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/v1/events",
            json=_batch(_decision_event(call_id="auth-operator")),
            headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/events",
            json=_batch(_decision_event(call_id="auth-legacy")),
            headers={"Authorization": f"Bearer {settings.api_bearer_token}"},
        ).status_code
        == 200
    )
    assert {d.call_id for d in _store().read_decisions(settings.org_id)} == {
        "auth-ingest",
        "auth-legacy",
    }


def test_events_oversized_body_returns_413(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sediment_api import deps

    monkeypatch.setattr(deps, "MAX_BODY_BYTES", 512)
    oversized = json.dumps(_batch(_decision_event(file_path="x" * 1024))).encode()
    assert (
        client.post(
            "/v1/events",
            content=oversized,
            headers={**AUTH, "Content-Type": "application/json"},
        ).status_code
        == 413
    )
    assert (
        client.post(
            "/v1/events",
            content=oversized,
            headers={"Content-Type": "application/json"},
        ).status_code
        == 401
    )
