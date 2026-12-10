# SPDX-License-Identifier: AGPL-3.0-or-later
"""POST /v1/events stores the five first-party Fact kinds.

The envelope is strict. Items inside an authenticated batch fail soft.
Deployment tenancy is settings.org_id. A client org_id is a skip.
"""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr

from sediment_api.config import settings
from sediment_api.main import app
from sediment_api.native_events import MAX_NATIVE_EVENTS

OCCURRED = "2026-06-27T16:41:50.649000+00:00"
SHA = "a" * 40
ZERO_SKIPS = {"invalid_event": 0, "client_org_id": 0, "oversized_text": 0}


def _auth(token: str | None = None) -> dict[str, str]:
    secret = settings.api_bearer_token if token is None else token
    return {"Authorization": f"Bearer {secret}"}


def _envelope(*events: object) -> dict[str, object]:
    return {"schema_version": 1, "events": list(events)}


def _decision(**over: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "developer_decision",
        "session_id": "sess",
        "agent_harness": "claude-code",
        "file_path": "a.py",
        "accepted": True,
        "explicit": True,
        "interaction_mode": "agent",
        "occurred_at": OCCURRED,
        "call_id": "call-1",
        "tool_name": "Edit",
    }
    event.update(over)
    return event


def _observation(**over: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "edit_observation",
        "session_id": "sess",
        "agent_harness": "claude-code",
        "call_id": "edit-1",
        "file_path": "a.py",
        "applied_text": "x = 1",
        "observed_file_text": "x = 1",
        "occurred_at": OCCURRED,
    }
    event.update(over)
    return event


def _rejected(**over: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "rejected_edit",
        "session_id": "sess",
        "agent_harness": "claude-code",
        "call_id": "rej-1",
        "file_path": "a.py",
        "proposed": "nope",
        "occurred_at": OCCURRED,
    }
    event.update(over)
    return event


def _retry(**over: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "retry_linkage",
        "session_id": "sess",
        "agent_harness": "claude-code",
        "file_path": " a.py ",
        "tool_name": "Edit",
        "rejected_call_id": "rej-1",
        "accepted_call_id": "edit-1",
        "occurred_at": OCCURRED,
    }
    event.update(over)
    return event


def _commit(**over: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "session_commit_observation",
        "repo": "acme/repo",
        "commit_sha": SHA,
        "session_id": "sess",
        "source_push_id": "push-1",
    }
    event.update(over)
    return event


def _receipt(stored: int, duplicates: int = 0, **skips: int) -> dict[str, object]:
    skipped = dict(ZERO_SKIPS)
    skipped.update(skips)
    return {
        "schema_version": 1,
        "stored": stored,
        "duplicates": duplicates,
        "skipped": skipped,
    }


def test_native_batch_stores_every_kind_and_redelivers(client) -> None:
    payload = _envelope(_decision(), _observation(), _rejected(), _retry(), _commit())
    response = client.post("/v1/events", json=payload, headers=_auth())
    assert response.status_code == 200
    assert response.json() == _receipt(5)
    store = app.state.fact_store
    org = settings.org_id
    [decision] = store.read_decisions(org)
    [observation] = store.read_edit_observations(org)
    [rejected] = store.read_rejected_edits(org)
    [linkage] = store.read_retry_linkages(org)
    [commit] = store.read_session_commit_observations(org)
    assert decision.org_id == org
    assert decision.call_id == "call-1"
    assert observation.raw == {}
    assert rejected.proposed == "nope"
    assert linkage.file_path == "a.py"
    assert linkage.raw == {}
    assert commit.org_id == org
    assert commit.schema_version == 2
    assert commit.repo == "acme/repo"
    replay = client.post("/v1/events", json=payload, headers=_auth())
    assert replay.status_code == 200
    assert replay.json() == _receipt(0, duplicates=5)
    assert len(store.read_decisions(org)) == 1
    assert len(store.read_session_commit_observations(org)) == 1


def test_fail_soft_skips_keep_valid_siblings(client) -> None:
    huge = "x" * (256 * 1024 + 1)
    payload = _envelope(
        _decision(call_id="kept"),
        "not-an-object",
        {"kind": "developer_decision"},
        _decision(call_id="foreign", org_id=settings.org_id),
        _observation(call_id="huge", applied_text=huge),
    )
    response = client.post("/v1/events", json=payload, headers=_auth())
    assert response.status_code == 200
    assert response.json() == _receipt(
        1, invalid_event=2, client_org_id=1, oversized_text=1
    )
    [decision] = app.state.fact_store.read_decisions(settings.org_id)
    assert decision.call_id == "kept"
    assert decision.org_id == settings.org_id


def test_unpaired_surrogates_stay_in_the_batch(client) -> None:
    surrogate = "\ud800"
    oversized = surrogate * ((256 * 1024) // 3 + 1)
    body = json.dumps(
        _envelope(
            _decision(call_id="kept"),
            _observation(
                call_id="kept-text",
                applied_text=surrogate,
                observed_file_text=surrogate,
            ),
            _rejected(call_id="kept-proposed", proposed=surrogate),
            _observation(call_id="huge-surrogate", applied_text=oversized),
        ),
        ensure_ascii=True,
    ).encode("ascii")
    response = client.post(
        "/v1/events",
        content=body,
        headers={**_auth(), "content-type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json() == _receipt(3, oversized_text=1)
    store = app.state.fact_store
    [observation] = store.read_edit_observations(settings.org_id)
    [rejected] = store.read_rejected_edits(settings.org_id)
    assert observation.applied_text == surrogate
    assert observation.observed_file_text == surrogate
    assert rejected.proposed == surrogate
    assert store.read_decisions(settings.org_id)[0].call_id == "kept"


def test_client_org_is_skipped_and_deployment_org_is_stamped(
    client, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "org_id", "otherorg")
    response = client.post(
        "/v1/events",
        json=_envelope(_decision(org_id="otherorg"), _decision(call_id="kept")),
        headers=_auth(),
    )
    assert response.status_code == 200
    assert response.json() == _receipt(1, client_org_id=1)
    store = app.state.fact_store
    assert store.read_decisions("testorg") == []
    [decision] = store.read_decisions("otherorg")
    assert decision.org_id == "otherorg"
    assert decision.call_id == "kept"


def test_cursor_write_id_is_stable_across_occurred_at(client) -> None:
    first = _decision(
        agent_harness="cursor",
        tool_name="Write",
        accepted=True,
        explicit=False,
        file_path="",
        call_id="call-1",
        occurred_at="2026-01-01T00:00:00+00:00",
    )
    second = {**first, "occurred_at": "2026-06-01T00:00:00+00:00"}
    assert client.post(
        "/v1/events", json=_envelope(first), headers=_auth()
    ).json() == _receipt(1)
    replay = client.post("/v1/events", json=_envelope(second), headers=_auth())
    assert replay.json() == _receipt(0, duplicates=1)
    [decision] = app.state.fact_store.read_decisions(settings.org_id)
    assert decision.decision_id.startswith("cursor-write-v1:")
    assert decision.file_path == ""
    assert decision.occurred_at.year == 2026
    assert decision.occurred_at.month == 1


def test_degraded_counts_blank_user_and_receiver_time(client) -> None:
    response = client.post(
        "/v1/events",
        json=_envelope(
            _observation(
                external_lines_added=True,
                external_lines_removed="nope",
                edit_part_index=1.5,
                user_id="  ",
                captured_at="2000-01-01T00:00:00+00:00",
            )
        ),
        headers=_auth(),
    )
    assert response.status_code == 200
    assert response.json() == _receipt(1)
    [observation] = app.state.fact_store.read_edit_observations(settings.org_id)
    assert observation.external_lines_added is None
    assert observation.external_lines_removed is None
    assert observation.edit_part_index is None
    assert observation.user_id is None
    assert observation.captured_at.year >= 2026


def test_session_commit_identity_conflict_is_a_skip(client) -> None:
    conflict = _commit(
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
        source_push_id="missing-push",
    )
    response = client.post(
        "/v1/events",
        json=_envelope(_decision(call_id="sibling"), conflict),
        headers=_auth(),
    )
    assert response.status_code == 200
    assert response.json() == _receipt(1, invalid_event=1)
    store = app.state.fact_store
    assert len(store.read_decisions(settings.org_id)) == 1
    assert store.read_session_commit_observations(settings.org_id) == []


def test_empty_batch_is_a_zero_receipt(client) -> None:
    response = client.post("/v1/events", json=_envelope(), headers=_auth())
    assert response.status_code == 200
    assert response.json() == _receipt(0)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"schema_version": True, "events": []},
        {"schema_version": 2, "events": []},
        {"schema_version": 1, "events": []},
        {"schema_version": 1, "events": "nope"},
        {"schema_version": 1},
    ],
)
def test_invalid_envelope_is_422_when_authenticated(client, body) -> None:
    if body == {"schema_version": 1, "events": []}:
        body = {**body, "extra": True}
    response = client.post("/v1/events", json=body, headers=_auth())
    assert response.status_code == 422


def test_auth_boundaries(client, monkeypatch) -> None:
    payload = _envelope()
    assert client.post("/v1/events", json=payload).status_code == 401
    assert client.post("/v1/events", json={}).status_code == 401
    assert (
        client.post(
            "/v1/events", json=payload, headers=_auth("not-a-token")
        ).status_code
        == 401
    )
    operator = settings.operator_token.get_secret_value()
    assert (
        client.post("/v1/events", json=payload, headers=_auth(operator)).status_code
        == 200
    )
    monkeypatch.setattr(
        settings, "retrieval_token", SecretStr("retrieval-token-3a7e-9d21-xxxx")
    )
    denied = client.post(
        "/v1/events",
        json=payload,
        headers=_auth("retrieval-token-3a7e-9d21-xxxx"),
    )
    assert denied.status_code == 403


def test_oversized_body_is_413(client, monkeypatch) -> None:
    from sediment_api import deps

    monkeypatch.setattr(deps, "MAX_BODY_BYTES", 1024)
    response = client.post(
        "/v1/events",
        content=json.dumps({"pad": "x" * 4096}).encode(),
        headers={**_auth(), "Content-Type": "application/json"},
    )
    assert response.status_code == 413


def test_max_native_events_constant_covers_a_legal_body() -> None:
    from annotated_types import MaxLen

    from sediment_api.native_events import NativeEventsEnvelope

    assert MAX_NATIVE_EVENTS >= (25 * 1024 * 1024) // 100
    field = NativeEventsEnvelope.model_fields["events"]
    assert any(
        isinstance(item, MaxLen) and item.max_length == MAX_NATIVE_EVENTS
        for item in field.metadata
    )
