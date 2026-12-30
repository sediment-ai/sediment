# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end HTTP + PostgreSQL regression tests for split Codex shell-patch OTLP exports."""

from __future__ import annotations

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sediment_api.config import settings, IngestCredential
from sediment_api.main import app
from sediment_core import AgentHarness, FactTable
from sediment_derive import read_developer_decisions

INGEST_AUTH = {"Authorization": "Bearer test-ingest-token-3a7e-9d21"}
OPERATOR_AUTH = {"Authorization": "Bearer test-operator-token-3a7e-2f6c"}

_PATCH_COMMAND = (
    "apply_patch <<'PATCH'\n"
    "*** Begin Patch\n"
    "*** Update File: calc.py\n"
    "@@\n"
    "-    return a - b\n"
    "+    return a + b\n"
    "*** Add File: util.py\n"
    "+def ok():\n"
    "+    return True\n"
    "*** End Patch\n"
    "PATCH"
)


def _decisions() -> list:
    return list(
        read_developer_decisions(app.state.fact_store, settings.org_id).decisions
    )


def _otlp_attrs(mapping: dict[str, object]) -> list[dict[str, object]]:
    return [
        {
            "key": k,
            "value": {"boolValue": v}
            if isinstance(v, bool)
            else {"stringValue": str(v)},
        }
        for k, v in mapping.items()
    ]


def _otlp_payload(*records: dict[str, object]) -> dict[str, object]:
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _otlp_attrs(
                        {"user.id": "developer-1", "service.version": "0.179.0"}
                    )
                },
                "scopeLogs": [{"logRecords": list(records)}],
            }
        ]
    }


def _decision_record(
    *,
    session_id: str = "codex-sess-1",
    call_id: str = "call_shell_patch_1",
    decision: str = "approved",
    source: str = "User",
    observed_ns: str = "1783542925478460000",
) -> dict[str, object]:
    return {
        "timeUnixNano": "0",
        "observedTimeUnixNano": observed_ns,
        "attributes": _otlp_attrs(
            {
                "event.name": "codex.tool_decision",
                "tool_name": "exec_command",
                "conversation.id": session_id,
                "call_id": call_id,
                "decision": decision,
                "source": source,
                "user.email": "dev@example.com",
            }
        ),
    }


def _result_record(
    command: str = _PATCH_COMMAND,
    *,
    session_id: str = "codex-sess-1",
    call_id: str = "call_shell_patch_1",
    observed_ns: str = "1783542935999111000",
) -> dict[str, object]:
    return {
        "timeUnixNano": "0",
        "observedTimeUnixNano": observed_ns,
        "attributes": _otlp_attrs(
            {
                "event.name": "codex.tool_result",
                "tool_name": "exec_command",
                "conversation.id": session_id,
                "call_id": call_id,
                "arguments": json.dumps({"cmd": command}),
                "user.account_id": "acct-private",
            }
        ),
    }


@pytest.mark.parametrize("decision_first", [True, False])
def test_otlp_split_codex_shell_patch_preserves_verdict_time_files_and_dedups_redelivery(
    client, caplog, decision_first: bool
) -> None:
    caplog.set_level("INFO", logger="sediment.api.otlp")
    decision_batch = _otlp_payload(_decision_record())
    result_batch = _otlp_payload(_result_record())
    first_batch, second_batch = (
        (decision_batch, result_batch)
        if decision_first
        else (result_batch, decision_batch)
    )

    r1 = client.post("/v1/logs", json=first_batch, headers=INGEST_AUTH)
    assert r1.status_code == 200
    assert r1.json() == {}
    assert _decisions() == []

    r2 = client.post("/v1/logs", json=second_batch, headers=INGEST_AUTH)
    assert r2.status_code == 200
    assert r2.json() == {}

    stored = sorted(_decisions(), key=lambda row: row.file_path)
    assert [row.file_path for row in stored] == ["calc.py", "util.py"]
    expected_time = datetime.fromtimestamp(1783542925478460000 / 1_000_000_000, tz=UTC)
    for row in stored:
        assert row.agent_harness is AgentHarness.CODEX
        assert row.session_id == "codex-sess-1"
        assert row.call_ref_id == "call_shell_patch_1"
        assert row.verdict_kind.applied is True
        assert row.verdict_kind.explicit is True
        assert row.occurred_at == expected_time
        assert "dev@example.com" not in row.model_dump_json()
        assert "acct-private" not in row.model_dump_json()

    # Redelivering both batches (in reverse or same order) collapses without duplicates.
    caplog.clear()
    for batch in (second_batch, first_batch, first_batch, second_batch):
        replay = client.post("/v1/logs", json=batch, headers=INGEST_AUTH)
        assert replay.status_code == 200
        assert replay.json() == {}

    after = sorted(_decisions(), key=lambda row: row.file_path)
    assert after == stored
    receipts = [r for r in caplog.records if r.message.startswith("otlp_logs_received")]
    assert any(
        r.fact_counts["tool_call_observations"]
        == {"candidates": 1, "stored": 0, "duplicates": 1, "conflicts": 0}
        for r in receipts
    )


def test_otlp_split_codex_shell_patch_isolates_unrelated_sessions_and_credentials(
    client, monkeypatch
) -> None:
    monkeypatch.setattr(
        settings,
        "ingest_tokens",
        {
            "alice": IngestCredential(
                scope="ingest:client", token=SecretStr("alice-ingest-token-1234567890")
            ),
            "bob": IngestCredential(
                scope="ingest:client", token=SecretStr("bob-ingest-token-123456789012")
            ),
        },
    )
    alice_auth = {"Authorization": "Bearer alice-ingest-token-1234567890"}
    bob_auth = {"Authorization": "Bearer bob-ingest-token-123456789012"}

    # Alice posts decision for sess-1 / call-shared.
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(
                _decision_record(session_id="sess-1", call_id="call-shared")
            ),
            headers=alice_auth,
        ).status_code
        == 200
    )

    # Bob posting matching session + call_id must NOT pair with Alice's decision.
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(
                _result_record(session_id="sess-1", call_id="call-shared")
            ),
            headers=bob_auth,
        ).status_code
        == 200
    )
    # Operator token must NOT pair with Alice's ingest decision either.
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(
                _result_record(session_id="sess-1", call_id="call-shared")
            ),
            headers=OPERATOR_AUTH,
        ).status_code
        == 403
    )
    # Alice posting a different Session with the same call_id must NOT pair.
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(
                _result_record(session_id="sess-other", call_id="call-shared")
            ),
            headers=alice_auth,
        ).status_code
        == 200
    )
    assert _decisions() == []

    # Alice posting the matching Session and call_id succeeds cleanly.
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(
                _result_record(session_id="sess-1", call_id="call-shared")
            ),
            headers=alice_auth,
        ).status_code
        == 200
    )
    rows = _decisions()
    assert {r.file_path for r in rows} == {"calc.py", "util.py"}


def test_otlp_split_codex_non_edit_exec_command_derives_nothing(client) -> None:
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(_decision_record(call_id="call-read")),
            headers=INGEST_AUTH,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(
                _result_record("sed -n 1,80p calc.py", call_id="call-read")
            ),
            headers=INGEST_AUTH,
        ).status_code
        == 200
    )
    assert _decisions() == []
    halves = app.state.fact_store.read_tool_call_observations(settings.org_id)
    assert len(halves) == 2
    assert "calc.py" not in "".join(half.model_dump_json() for half in halves)


def test_otlp_split_codex_shell_patch_retries_after_storage_failure(
    client, postgres_engine
) -> None:
    assert (
        client.post(
            "/v1/logs",
            json=_otlp_payload(_decision_record(call_id="call-fail")),
            headers=INGEST_AUTH,
        ).status_code
        == 200
    )
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE tool_call_observations ADD CONSTRAINT block_shell_patch_once "
            "CHECK (phase <> 'result')"
        )
    try:
        failed = client.post(
            "/v1/logs",
            json=_otlp_payload(_result_record(call_id="call-fail")),
            headers=INGEST_AUTH,
        )
        assert failed.status_code == 500
        store = app.state.fact_store
        assert store.count_facts(settings.org_id, FactTable.TOOL_CALL_OBSERVATIONS) == 1
    finally:
        with postgres_engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE tool_call_observations DROP CONSTRAINT block_shell_patch_once"
            )

    # After DB recovers, replaying only the second batch still pairs cleanly.
    retried = client.post(
        "/v1/logs",
        json=_otlp_payload(_result_record(call_id="call-fail")),
        headers=INGEST_AUTH,
    )
    assert retried.status_code == 200
    rows = _decisions()
    assert {r.file_path for r in rows} == {"calc.py", "util.py"}


def test_slow_storage_does_not_block_the_credentials_next_export(
    client, monkeypatch
) -> None:
    store_type = type(app.state.fact_store)
    original = store_type.store_session_facts
    storing, release = threading.Event(), threading.Event()

    def store_facts(self, facts, **kwargs):
        if any(fact.call_ref_id == "slow" for fact in facts):
            storing.set()
            assert release.wait(30)
        return original(self, facts, **kwargs)

    monkeypatch.setattr(store_type, "store_session_facts", store_facts)

    def export(call_id):
        payload = _otlp_payload(
            _decision_record(call_id=call_id), _result_record(call_id=call_id)
        )
        return client.post("/v1/logs", json=payload, headers=INGEST_AUTH).status_code

    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(export, "slow")
        try:
            assert storing.wait(30)
            assert pool.submit(export, "fast").result(timeout=10) == 200
        finally:
            release.set()
        assert slow.result(timeout=30) == 200


def test_otlp_halves_are_scrubbed_and_redacted_before_storage(
    client, postgres_engine
) -> None:
    secret = "sk-proj-" + "a1B2c3D4" * 6
    patch = _PATCH_COMMAND.replace("+    return True", f"+    KEY = '{secret}'")
    result = _result_record(patch)
    result["attributes"].extend(_otlp_attrs({"output": f"Bearer {secret}"}))
    for half in (_decision_record(), result):
        response = client.post(
            "/v1/logs", json=_otlp_payload(half), headers=INGEST_AUTH
        )
        assert response.status_code == 200
    with postgres_engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT t::text, tool_input, tool_input_sha256, attestation, client_id "
            "FROM tool_call_observations t"
        ).all()
    assert len(rows) == 2
    for text, _, _, attestation, client_id in rows:
        assert secret not in text
        assert "dev@example.com" not in text
        assert "acct-private" not in text
        assert (attestation, client_id) == ("client_self_asserted", "legacy")
    [(_, stored, digest, *_)] = [row for row in rows if row[1]]
    assert "[REDACTED_CREDENTIAL]" in stored
    # A digest of the original text would let someone test guesses.
    assert digest == hashlib.sha256(stored.encode()).hexdigest()
    [half] = [
        item
        for item in app.state.fact_store.read_tool_call_observations(settings.org_id)
        if item.phase == "result"
    ]
    assert {item.location for item in half.ingest_transformations} == {
        "/raw",
        "/tool_input",
    }
    assert {row.file_path for row in _decisions()} == {"calc.py", "util.py"}


def test_session_dossier_lists_derived_decisions_and_their_halves(client) -> None:
    halves = [_decision_record(), _result_record()]
    assert (
        client.post(
            "/v1/logs", json=_otlp_payload(*halves), headers=INGEST_AUTH
        ).status_code
        == 200
    )

    def dossier():
        response = client.get("/query/session/codex-sess-1", headers=OPERATOR_AUTH)
        assert response.status_code == 200
        return response.json()

    body = dossier()
    assert body["coverage"]["tool_call_observations"]["visible"] == 2
    assert "no_developer_decisions_observed" not in body["gaps"]
    assert [event["event_type"] for event in body["timeline"]] == [
        "developer_decision"
    ] * 2
    [ids] = {tuple(event["tool_call_observation_ids"]) for event in body["timeline"]}
    app.state.fact_store.quarantine_fact(
        settings.org_id, FactTable.TOOL_CALL_OBSERVATIONS, ids[1], reason="review"
    )
    body = dossier()
    assert body["timeline"] == []
    assert body["tool_decision_skipped"] == {"missing_result": 1}
    evidence = client.get(
        "/v1/facts/session/codex-sess-1/compatibility-evidence", headers=OPERATOR_AUTH
    )
    assert evidence.json()["developer_decisions"] == []
