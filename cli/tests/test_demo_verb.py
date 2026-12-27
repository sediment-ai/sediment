# SPDX-License-Identifier: AGPL-3.0-or-later
"""
``sediment demo`` plants a synthetic session so the quickstart ends on a
captured fact.  Its payloads are built inline rather than read from a
fixture, so the risk this file exists to cover is silent drift from the
wire contract: a payload that still POSTs cleanly but no longer produces
the facts the demo claims it does.

Every assertion below therefore runs the demo's own payloads through the
*real* ingest machinery — the route's request model, capture's adapter,
and the native event validator — never a restatement of their shapes.
"""

from __future__ import annotations

import pytest
from sediment_api.routers.gateway import GatewayIngestRequest
from sediment_capture import ADAPTERS, validate_native_events
from sediment_core import AgentHarness

from sediment_cli import cli


@pytest.fixture(autouse=True)
def demo_credentials(monkeypatch):
    from sediment_api.config import settings, IngestCredential

    token = "gateway-demo-token-long-enough"
    monkeypatch.setitem(
        settings.ingest_tokens,
        "gateway",
        IngestCredential(scope="ingest:gateway", token=token),
    )
    monkeypatch.setenv("SEDIMENT_GATEWAY_INGEST_TOKEN", token)
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", settings.api_bearer_token)


def _count(out: str, table: str) -> int:
    """The row's ``total`` from a rendered facts table, read by field rather
    than by column offset — the assertion is about the count, not the
    formatting."""
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == table:
            return int(parts[1])
    raise AssertionError(f"no {table} row in:\n{out}")


def test_inference_call_payload_satisfies_the_gateway_route_and_adapter() -> None:
    """The envelope validates under the route's own model (extra="forbid",
    so a stray key fails here), and the adapter turns it into an InferenceCall."""
    body = GatewayIngestRequest.model_validate(cli._demo_completion())

    inference_call = ADAPTERS[body.provider].normalize(
        body.payload,
        session_id=body.session_id,
        user_id=body.user_id,
        org_id="testorg",
    )

    assert inference_call.session_id == cli.DEMO_SESSION_ID
    assert inference_call.model_call_id == cli.DEMO_CALL_ID
    assert inference_call.output_messages[0].parts
    assert inference_call.input_messages


def test_decision_payload_translates_to_exactly_one_decision() -> None:
    result = validate_native_events(cli._demo_decision()["events"], org_id="testorg")
    assert not result.skips
    assert len(result.decisions) == 1
    decision = result.decisions[0]
    assert decision.session_id == cli.DEMO_SESSION_ID
    assert decision.verdict_kind.applied is True
    assert decision.verdict_kind.explicit is True
    assert decision.agent_harness == AgentHarness.CLAUDE_CODE


def test_the_two_facts_share_a_join_key() -> None:
    """The demo advertises one session that hangs together.  A completion
    and a decision that don't share ``call_id`` still store, still make the
    counts non-zero, and still fail to demonstrate the join."""
    body = GatewayIngestRequest.model_validate(cli._demo_completion())
    inference_call = ADAPTERS[body.provider].normalize(
        body.payload,
        session_id=body.session_id,
        user_id=body.user_id,
        org_id="testorg",
    )
    result = validate_native_events(cli._demo_decision()["events"], org_id="testorg")
    assert not result.skips
    decision = result.decisions[0]

    assert inference_call.model_call_id == decision.call_ref_id
    assert inference_call.session_id == decision.session_id


@pytest.mark.parametrize(
    "url,loopback",
    [
        ("http://127.0.0.1:8000", True),
        ("http://localhost:8000", True),
        ("http://[::1]:8000", True),
        ("https://sediment.example.com", False),
        ("http://10.0.0.4:8000", False),
        # The guard reads the host, not the string: a hostname that merely
        # contains "localhost" is somebody else's server.
        ("https://localhost.example.com", False),
    ],
)
def test_loopback_guard_classifies_urls(url: str, loopback: bool) -> None:
    assert cli._is_loopback(url) is loopback


def test_demo_refuses_a_remote_server_without_force(remote, capsys) -> None:
    """``remote`` points the seam at https://testserver — not loopback — so
    this is the real refusal path, not a mocked one."""
    assert cli.main(["demo"]) == 1
    err = capsys.readouterr().err
    assert "--force" in err
    # It must refuse *before* writing: nothing landed.
    assert cli.main(["facts"]) == 0
    assert _count(capsys.readouterr().out, "inference_calls") == 0


def test_demo_stores_both_facts_and_reports_them(remote, capsys) -> None:
    assert cli.main(["demo", "--force"]) == 0
    out = capsys.readouterr().out

    assert "synthetic" in out
    assert _count(out, "inference_calls") == 1
    assert _count(out, "developer_decisions") == 1
    assert _count(out, "sessions") == 1


def test_demo_is_idempotent(remote, client, capsys) -> None:
    """Check the native receipts and independently read back both deliveries."""
    receipts = []

    def record_receipt(response):
        if response.request.url.path == "/v1/events":
            response.read()
            receipts.append(response.json())

    client.event_hooks["response"].append(record_receipt)
    for attempt in range(2):
        assert cli.main(["demo", "--force"]) == 0
        demo = capsys.readouterr().out
        assert ("Both Facts were duplicates" in demo) == (attempt == 1)
        assert cli.main(["facts"]) == 0
        facts = capsys.readouterr().out
        for table in ("sessions", "inference_calls", "developer_decisions"):
            assert _count(demo, table) == _count(facts, table) == 1

    assert receipts == [
        {"stored": 1, "duplicates": 0, "skipped": {}, "retryable_skips": 0},
        {"stored": 0, "duplicates": 1, "skipped": {}, "retryable_skips": 0},
    ]


def test_demo_fails_loudly_when_nothing_landed(remote, capsys, monkeypatch) -> None:
    """A successful POST must not mask a missing decision on Session readback."""
    from sediment_cli import client as api_client

    real = api_client.get_json

    def zeroed(path: str):
        data = real(path)
        if path == f"/v1/facts/session/{cli.DEMO_SESSION_ID}":
            data["tables"]["developer_decisions"] = {"total": 0, "visible": 0}
        return data

    monkeypatch.setattr(cli, "get_json", zeroed)

    assert cli.main(["demo", "--force"]) == 1
    captured = capsys.readouterr()
    assert "Verified" not in captured.out and "posted 1" not in captured.out
    assert "developer_decisions" in captured.err
    assert "stored nothing" in captured.err


def test_demo_does_not_mistake_an_unrelated_decision_for_its_own(
    remote, client, capsys, monkeypatch
) -> None:
    """A populated deployment must not mask a dropped demo decision."""
    from collections import Counter

    from sediment_api.routers import events as events_router
    from sediment_capture import NativeEventsResult

    unrelated = cli._demo_decision()
    unrelated["events"][0]["session_id"] = "unrelated-session"
    unrelated["events"][0]["call_id"] = "unrelated-call"
    response = client.post(
        "/v1/events",
        json=unrelated,
        headers={"Authorization": "Bearer test-ingest-token-3a7e-9d21"},
    )
    assert response.status_code == 200

    monkeypatch.setattr(
        events_router,
        "validate_native_events",
        lambda raw_events, *, org_id: NativeEventsResult(
            decisions=[],
            edit_observations=[],
            rejected_edits=[],
            retry_linkages=[],
            session_commit_observations=[],
            skips=Counter(),
        ),
    )

    assert cli.main(["demo", "--force"]) == 1
    captured = capsys.readouterr()
    assert "developer_decisions" in captured.err
    assert "stored nothing" in captured.err


@pytest.mark.parametrize(
    "key", ["SEDIMENT_INGEST_TOKEN", "SEDIMENT_GATEWAY_INGEST_TOKEN"]
)
def test_demo_checks_both_scopes_before_writing(remote, monkeypatch, key, capsys):
    from sediment_api.config import settings
    from sediment_api.main import app

    token = settings.operator_token.get_secret_value()
    monkeypatch.setenv(key, token)
    assert cli.main(["demo", "--force"]) == 1
    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert app.state.fact_store.read_inference_calls(settings.org_id) == []
    assert app.state.fact_store.read_decisions(settings.org_id) == []


@pytest.mark.parametrize("entries", [None, "{}"])
def test_demo_explains_a_missing_local_gateway_credential(
    tmp_path, monkeypatch, entries
):
    env_file = tmp_path / ".sediment/server/server.env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(
        "SEDIMENT_OPERATOR_TOKEN=private-operator\n"
        + (f"SEDIMENT_INGEST_TOKENS={entries}\n" if entries else "")
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SEDIMENT_GATEWAY_INGEST_TOKEN")
    monkeypatch.setattr(
        cli,
        "resolve_credentials",
        lambda: ("http://127.0.0.1:8000", "private-operator"),
    )
    monkeypatch.setattr(
        cli, "probe_me", lambda *_: {"authority": "operator", "org_id": "acme"}
    )
    with pytest.raises(ValueError, match="restart sediment server") as failure:
        cli._demo_credentials("http://127.0.0.1:8000")
    assert "private-operator" not in str(failure.value)
