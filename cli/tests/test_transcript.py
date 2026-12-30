# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the packaged transcript extractor.

Unit tests drive the pure extraction over synthetic transcript JSONL plus
real files on disk; the end-to-end test runs the real script as a SessionEnd
hook against a real local HTTP server (no mocks, per repo conventions); and
the wire cross-pin feeds the client's own payload straight into the server
translator so the two ends of the contract can never drift apart.
"""

from __future__ import annotations

import copy
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from sediment_capture import validate_native_events
from sediment_cli import transcript as mod
from sediment_core import AgentHarness

TRANSCRIPT = [str(Path(sys.executable).with_name("sediment")), "transcript"]
TRANSCRIPT_FIXTURES = Path(__file__).parent / "fixtures" / "transcripts"


def test_rejected_configured_endpoint_reports_credential_safe_diagnostic(
    monkeypatch, capsys
) -> None:
    monkeypatch.delenv("SEDIMENT_EVENTS_ENDPOINT", raising=False)
    assert mod._endpoint() is None
    assert capsys.readouterr().err == ""

    configured = "http://ingest.example.com"
    token = "secret-token-must-not-leak"
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", configured)
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", token)

    assert mod._endpoint() is None
    diagnostic = capsys.readouterr().err
    assert diagnostic.count("configured ingest endpoint rejected") == 1
    assert configured not in diagnostic
    assert token not in diagnostic


def test_authenticated_transport_requires_https_except_literal_loopback(
    monkeypatch,
) -> None:
    cases = {
        "https://ingest.example.com": "https://ingest.example.com/v1/events",
        "http://localhost:8000": "http://localhost:8000/v1/events",
        "http://127.42.0.1:8000": "http://127.42.0.1:8000/v1/events",
        "http://[::1]:8000": "http://[::1]:8000/v1/events",
        " \thttp://localhost:8000/v1/logs/ \n": None,
        " \thttp://localhost:8000/v1/events/ \n": "http://localhost:8000/v1/events",
        "http://ingest.example.com": None,
        "http://192.168.1.10:8000": None,
        "http://localhost:8000/v1/events?token=private": None,
        # Assemble the synthetic credential URL so secret scans stay meaningful.
        "http://user:" + "private@localhost:8000/v1/events": None,
        "http://local\nhost:8000/v1/events": None,
    }
    for configured, expected in cases.items():
        monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", configured)
        assert mod._endpoint() == expected


def test_authenticated_transport_rejects_redirect_without_second_request(
    monkeypatch,
) -> None:
    requests: list[tuple[str, str | None]] = []

    class RedirectingCapture(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append((self.path, self.headers.get("Authorization")))
            if self.path == "/v1/events":
                self.send_response(302)
                self.send_header("Location", "/redirect-target")
            else:
                self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), RedirectingCapture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "secret-token")
    endpoint = f"http://127.0.0.1:{server.server_port}/v1/events"
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", endpoint)
    try:
        from sediment_cli import delivery

        request = delivery.prepare_request("events", endpoint, b"{}")
        assert delivery.send_once(request).reason == "redirect_rejected"
        assert requests == [("/v1/events", "Bearer secret-token")]
    finally:
        server.shutdown()
        server.server_close()


def _assistant_edit(tool_use_id, file_path, text, *, name="Edit", ts=None):
    field = "new_string" if name == "Edit" else "content"
    return {
        "type": "assistant",
        "timestamp": ts or "2026-07-24T01:00:00.000Z",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": name,
                    "input": {"file_path": file_path, field: text},
                }
            ]
        },
    }


def _tool_result(tool_use_id, *, is_error=False):
    return {
        "type": "user",
        "timestamp": "2026-07-24T01:00:01.000Z",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "is_error": is_error,
                }
            ]
        },
    }


def _write_transcript(tmp_path: Path, entries: list[dict]) -> Path:
    path = tmp_path / "transcript.jsonl"
    path.write_text(
        "\n".join(json.dumps(e) for e in entries) + "\njunk not json\n",
        encoding="utf-8",
    )
    return path


def _codex_session(session_id: str, cwd: Path) -> dict:
    return {
        "type": "session_meta",
        "payload": {"id": session_id, "cwd": str(cwd)},
    }


def _codex_patch(
    call_id: str,
    changes: dict,
    *,
    success: bool = True,
) -> dict:
    return {
        "timestamp": "2026-08-28T21:35:56.000Z",
        "type": "event_msg",
        "payload": {
            "type": "patch_apply_end",
            "call_id": call_id,
            "success": success,
            "status": "completed" if success else "failed",
            "changes": changes,
        },
    }


def _retry_fixture() -> list[dict]:
    return [
        json.loads(line)
        for line in (TRANSCRIPT_FIXTURES / "claude_permission_deny_retry.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]


def test_applied_edit_pairs_use_canonical_content_names(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("x = 2  # hand-tuned after the agent", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-1", str(target), "x = 1"),
        _tool_result("toolu-1"),
    ]
    [pair] = mod.build_pairs(entries, agent="claude-code")
    assert pair["applied_text"] == "x = 1"
    assert pair["observed_file_text"] == "x = 2  # hand-tuned after the agent"
    assert "original" not in pair
    assert "final" not in pair
    assert pair["tool_use_id"] == "toolu-1"
    assert pair["time_unix_nano"] > 0


def test_applied_edit_wire_event_uses_canonical_name() -> None:
    assert mod.EVENT_NAME == "edit_observation"


def test_payload_emits_canonical_content_names() -> None:
    pair = {
        "tool_use_id": "toolu-1",
        "tool_name": "Edit",
        "file_path": "/repo/app.py",
        "time_unix_nano": 1,
        "observed_at": "2026-07-24T01:00:00+00:00",
        "applied_text": "canonical applied",
        "observed_file_text": "canonical observed",
    }
    payload = mod.build_payload("sess-1", [pair], agent="claude-code")
    assert payload["schema_version"] == 1
    [event] = payload["events"]
    assert "applied_text" in event
    assert "observed_file_text" in event
    assert "original" not in event
    assert "final" not in event


def test_pair_and_payload_builders_require_agent() -> None:
    with pytest.raises(TypeError):
        mod.build_pairs([])
    with pytest.raises(TypeError):
        mod.build_payload("sess-1", [])


def test_rejected_and_resultless_edits_skipped(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("whatever", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-rejected", str(target), "a"),
        _tool_result("toolu-rejected", is_error=True),
        _assistant_edit("toolu-interrupted", str(target), "b"),  # no result at all
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []


def test_deleted_file_reads_as_empty_observed_file_text(tmp_path: Path) -> None:
    gone = tmp_path / "deleted.py"
    entries = [
        _assistant_edit("toolu-1", str(gone), "short-lived"),
        _tool_result("toolu-1"),
    ]
    [pair] = mod.build_pairs(entries, agent="claude-code")
    assert pair["observed_file_text"] == ""


def test_oversized_pair_dropped(tmp_path: Path) -> None:
    target = tmp_path / "big.py"
    target.write_text("small", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-1", str(target), "x" * (mod.MAX_TEXT_BYTES + 1)),
        _tool_result("toolu-1"),
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []


def test_write_tool_uses_content_field(tmp_path: Path) -> None:
    target = tmp_path / "new.py"
    target.write_text("print('hi')", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-1", str(target), "print('hi')", name="Write"),
        _tool_result("toolu-1"),
    ]
    [pair] = mod.build_pairs(entries, agent="claude-code")
    assert pair["tool_name"] == "Write"
    assert pair["applied_text"] == "print('hi')"


def test_foreign_session_lines_skipped(tmp_path: Path) -> None:
    # A resumed session's transcript embeds the prior session's history,
    # each line stamped with its own sessionId. Only the current session's
    # edits (and sid-less lines, for robustness) may ship — re-emitting the
    # prior session's would duplicate them under the wrong session id.
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    entries = [
        {**_assistant_edit("toolu-old", str(target), "old"), "sessionId": "sess-old"},
        {**_tool_result("toolu-old"), "sessionId": "sess-old"},
        {**_assistant_edit("toolu-own", str(target), "own"), "sessionId": "sess-own"},
        {**_tool_result("toolu-own"), "sessionId": "sess-own"},
        _assistant_edit("toolu-unstamped", str(target), "unstamped"),
        _tool_result("toolu-unstamped"),
    ]
    pairs = mod.build_pairs(entries, "sess-own", agent="claude-code")
    assert [p["tool_use_id"] for p in pairs] == ["toolu-own", "toolu-unstamped"]
    # Without a session filter (unit callers), everything still extracts.
    assert len(mod.build_pairs(entries, agent="claude-code")) == 3


def test_non_edit_tools_and_junk_ignored(tmp_path: Path) -> None:
    entries = [
        {
            "type": "assistant",
            "timestamp": "2026-07-24T01:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu-read",
                        "name": "Read",
                        "input": {"file_path": "/etc/passwd"},
                    },
                    {"type": "text", "text": "some reply"},
                ]
            },
        },
        _tool_result("toolu-read"),
        {"type": "summary", "summary": "compacted"},
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []


def test_payload_cross_pins_with_server_translator(tmp_path: Path) -> None:
    # The client's own payload must validate into an EditObservation fact.
    from sediment_capture import validate_native_events

    target = tmp_path / "app.py"
    target.write_text("final text", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-1", str(target), "original text"),
        _tool_result("toolu-1"),
    ]
    payload = mod.build_payload(
        "sess-42",
        mod.build_pairs(entries, agent="claude-code"),
        agent="claude-code",
    )
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    [outcome] = validated.edit_observations
    assert outcome.session_id == "sess-42"
    assert outcome.call_ref_id == "toolu-1"
    assert outcome.file_path == str(target)
    assert (outcome.applied_text, outcome.observed_file_text) == (
        "original text",
        "final text",
    )
    assert outcome.occurred_at.year == 2026


def test_codex_patch_pairs_added_text_with_session_end_file(tmp_path: Path) -> None:
    target = tmp_path / "addition.py"
    target.write_text(
        "def add(left, right):\n    return left + right\n", encoding="utf-8"
    )
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch(
            "call-patch",
            {
                str(target): {
                    "type": "update",
                    "move_path": None,
                    "unified_diff": (
                        "@@ -1,2 +1,2 @@\n"
                        " def add(left, right):\n"
                        "-    pass\n"
                        "+    return left + right\n"
                    ),
                }
            },
        ),
    ]

    [pair] = mod.build_pairs(entries, "sess-codex", agent="codex")

    assert pair["tool_use_id"] == "call-patch"
    assert pair["tool_name"] == "apply_patch"
    assert pair["file_path"] == str(target)
    assert pair["applied_text"] == "    return left + right"
    assert pair["observed_file_text"] == target.read_text(encoding="utf-8")
    assert "pass" not in pair["applied_text"]


def test_codex_shell_apply_patch_pairs_added_text_with_session_end_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "addition.py"
    target.write_text(
        "def add(left, right):\n    return left + right\n", encoding="utf-8"
    )
    command = (
        "apply_patch <<'PATCH'\n"
        "*** Begin Patch\n"
        "*** Update File: addition.py\n"
        "@@\n"
        " def add(left, right):\n"
        "-    return left - right\n"
        "+    return left + right\n"
        "*** End Patch\n"
        "PATCH"
    )
    entries = [
        _codex_session("sess-codex", tmp_path),
        {
            "timestamp": "2026-08-28T22:12:36.898Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": command}),
                "call_id": "call-shell-patch",
            },
        },
        {
            "timestamp": "2026-08-28T22:12:37.084Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-shell-patch",
                "output": (
                    "Exit code: 0\n"
                    "Wall time: 0.1 seconds\nOutput:\n"
                    "Success. Updated the following files:\nM addition.py\n"
                ),
            },
        },
    ]

    [pair] = mod.build_pairs(entries, "sess-codex", agent="codex")

    assert pair["tool_use_id"] == "call-shell-patch"
    assert pair["tool_name"] == "exec_command"
    assert pair["file_path"] == "addition.py"
    assert pair["applied_text"] == "    return left + right"
    assert pair["observed_file_text"] == target.read_text(encoding="utf-8")
    assert pair["removed_text"] == "    return left - right"
    # Only a deletion sends the text around it.
    assert "def add" not in json.dumps({**pair, "observed_file_text": ""})


def test_codex_patch_requires_matching_session_and_success(
    tmp_path: Path, capsys
) -> None:
    first = tmp_path / "first.py"
    first.write_text("first = True\n", encoding="utf-8")
    change = {
        "type": "add",
        "content": "value = True\n",
    }

    assert (
        mod.build_pairs(
            [
                _codex_session("another-session", tmp_path),
                _codex_patch("call-wrong-session", {str(first): change}),
            ],
            "sess-codex",
            agent="codex",
        )
        == []
    )
    assert (
        mod.build_pairs(
            [
                _codex_session("sess-codex", tmp_path),
                _codex_patch("call-failed", {str(first): change}, success=False),
            ],
            "sess-codex",
            agent="codex",
        )
        == []
    )
    assert (
        mod.build_pairs(
            [
                _codex_session("sess-codex", tmp_path),
                _codex_patch(
                    "call-no-diff",
                    {str(first): {"type": "delete", "move_path": None}},
                ),
            ],
            "sess-codex",
            agent="codex",
        )
        == []
    )
    assert "unsupported_patch_kind" in capsys.readouterr().err


def test_codex_multi_file_native_emits_add_update_rename_and_skips_delete(
    tmp_path: Path, capsys
) -> None:
    added = tmp_path / "added.py"
    updated = tmp_path / "updated.py"
    renamed = tmp_path / "renamed.py"
    added.write_text("added = 1\n", encoding="utf-8")
    updated.write_text("updated = 1\n", encoding="utf-8")
    renamed.write_text("renamed = 1\n", encoding="utf-8")
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch(
            "call-multi",
            {
                str(added): {"type": "add", "content": "added = 1\n"},
                str(updated): {
                    "type": "update",
                    "move_path": None,
                    "unified_diff": ("@@ -1 +1 @@\n-updated = 0\n+updated = 1\n"),
                },
                str(tmp_path / "old_name.py"): {
                    "type": "update",
                    "move_path": str(renamed),
                    "unified_diff": ("@@ -1 +1 @@\n-renamed = 0\n+renamed = 1\n"),
                },
                str(tmp_path / "gone.py"): {"type": "delete", "move_path": None},
            },
        ),
    ]

    pairs = mod.build_pairs(entries, "sess-codex", agent="codex")
    by_path = {pair["file_path"]: pair for pair in pairs}
    source = str(tmp_path / "old_name.py")

    assert set(by_path) == {str(added), str(updated), source}
    assert all(pair["tool_use_id"] == "call-multi" for pair in pairs)
    assert all(pair["tool_name"] == "apply_patch" for pair in pairs)
    assert by_path[str(added)]["applied_text"] == "added = 1\n"
    assert by_path[str(updated)]["applied_text"] == "updated = 1"
    assert by_path[source]["applied_text"] == "renamed = 1"
    assert by_path[source]["observed_file_text"] == renamed.read_text(encoding="utf-8")
    assert "unsupported_patch_kind" in capsys.readouterr().err


def test_codex_multi_file_shell_emits_one_pair_per_authored_file(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("first = True\n", encoding="utf-8")
    second.write_text("second = True\n", encoding="utf-8")
    command = (
        "apply_patch <<'PATCH'\n"
        "*** Begin Patch\n"
        "*** Add File: first.py\n"
        "+first = True\n"
        "*** Update File: second.py\n"
        "@@\n"
        "-second = False\n"
        "+second = True\n"
        "*** Delete File: gone.py\n"
        "*** End Patch\n"
        "PATCH"
    )
    entries = [
        _codex_session("sess-codex", tmp_path),
        {
            "timestamp": "2026-08-28T22:12:36.898Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": command}),
                "call_id": "call-shell-multi",
            },
        },
        {
            "timestamp": "2026-08-28T22:12:37.084Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-shell-multi",
                "output": (
                    "Exit code: 0\n"
                    "Wall time: 0.1 seconds\nOutput:\n"
                    "Success. Updated the following files:\n"
                    "A first.py\nM second.py\nD gone.py\n"
                ),
            },
        },
    ]

    pairs = mod.build_pairs(entries, "sess-codex", agent="codex")
    by_path = {pair["file_path"]: pair for pair in pairs}

    assert set(by_path) == {"first.py", "second.py"}
    assert all(pair["tool_use_id"] == "call-shell-multi" for pair in pairs)
    assert by_path["first.py"]["applied_text"] == "first = True"
    assert by_path["second.py"]["applied_text"] == "second = True"
    assert by_path["first.py"]["observed_file_text"] == first.read_text(
        encoding="utf-8"
    )
    assert by_path["second.py"]["observed_file_text"] == second.read_text(
        encoding="utf-8"
    )


def test_codex_multi_file_reingestion_is_idempotent_and_joins_retention(
    tmp_path: Path, postgres_store
) -> None:
    from sediment_capture import validate_native_events
    from sediment_core import DeveloperDecision, InteractionMode
    from sediment_derive.survival import derive_edit_retention
    from sediment_derive.survival_scoring import four_gram_containment

    first = tmp_path / "calc.py"
    second = tmp_path / "util.py"
    first.write_text("calc = 1\n", encoding="utf-8")
    second.write_text("util = 1\n", encoding="utf-8")
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch(
            "call-multi",
            {
                "calc.py": {"type": "add", "content": "calc = 1\n"},
                "util.py": {
                    "type": "update",
                    "move_path": None,
                    "unified_diff": "@@ -1 +1 @@\n-util = 0\n+util = 1\n",
                },
            },
        ),
    ]
    pairs = mod.build_pairs(entries, "sess-codex", agent="codex")
    payload = mod.build_payload("sess-codex", pairs, agent="codex")
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    facts = validated.edit_observations
    assert {fact.file_path for fact in facts} == {"calc.py", "util.py"}
    assert all(fact.call_ref_id == "call-multi" for fact in facts)

    assert sum(postgres_store.store_edit_observation(fact) for fact in facts) == 2
    assert sum(postgres_store.store_edit_observation(fact) for fact in facts) == 0
    stored = postgres_store.read_edit_observations("acme")
    assert {fact.file_path for fact in stored} == {"calc.py", "util.py"}

    # Decisions keep the relative V4A paths OTLP emits; observations may be
    # absolute for native FileChange keys. Path-compatible join fills both.
    decisions = [
        DeveloperDecision(
            org_id="acme",
            session_id="sess-codex",
            agent_harness=AgentHarness.CODEX,
            file_path=name,
            verdict_kind="implicit_apply",
            interaction_mode=InteractionMode.AGENT,
            call_ref_kind="tool_call",
            call_ref_id="call-multi",
            occurred_at=facts[0].occurred_at,
        )
        for name in ("calc.py", "util.py")
    ]
    absolute = [
        fact.model_copy(update={"file_path": str(tmp_path / fact.file_path)})
        for fact in facts
    ]
    retentions = derive_edit_retention(decisions, absolute, four_gram_containment)
    assert {
        d.file_path: retentions[d.decision_id].edit_retention_score for d in decisions
    } == {
        "calc.py": 1.0,
        "util.py": 1.0,
    }


def test_codex_shell_patch_predicate_matches_the_decision_translator() -> None:
    # The transcript parser and the server-side decision translator must accept
    # the same shell commands, or a decision Fact appears with no matching
    # Edit observation. Leading whitespace is fine; a non-heredoc mention of
    # apply_patch is not an edit.
    heredoc = (
        "\n  apply_patch <<'PATCH'\n"
        "*** Begin Patch\n"
        "*** Update File: calc.py\n"
        "@@\n"
        "+value = True\n"
        "*** End Patch\n"
        "PATCH"
    )
    assert mod._codex_shell_patch(heredoc) == [
        (
            "calc.py",
            "calc.py",
            {
                "applied_text": "value = True",
                "removed_text": "",
                "operation": "replace",
            },
        )
    ]
    assert mod._codex_shell_patch("echo apply_patch <<'PATCH'") is None
    assert (
        mod._codex_shell_patch(
            "apply_patch *** Begin Patch\n*** Update File: calc.py\n*** End Patch\n"
        )
        is None
    )


def test_payload_privacy_contract(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    # Normative: only the documented attribute keys ever ship — no prompts,
    # no conversation, no tool results, no raw transcript.
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    entries = [
        {"type": "user", "timestamp": "t", "message": {"content": "secret prompt"}},
        _assistant_edit("toolu-1", str(target), "original"),
        _tool_result("toolu-1"),
    ]
    payload = mod.build_payload(
        "sess-1",
        mod.build_pairs(entries, agent="claude-code"),
        agent="claude-code",
    )
    [event] = payload["events"]
    assert set(event) == {
        "kind",
        "session_id",
        "call_ref_kind",
        "call_ref_id",
        "tool_name",
        "operation",
        "observed_at",
        "file_path",
        "applied_text",
        "observed_file_text",
        "agent_harness",
        "occurred_at",
    }
    assert "secret prompt" not in json.dumps(payload)


class _Capture(BaseHTTPRequestHandler):
    requests: list[tuple[str, dict, dict]] = []
    bodies: list[bytes] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Capture.bodies.append(body)
        _Capture.requests.append((self.path, dict(self.headers), json.loads(body)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"stored":1,"duplicates":0,"skipped":{}}')

    def log_message(self, *args):  # keep pytest output clean
        pass


@pytest.fixture
def capture_server():
    """A live local collector; yields the port the hook should POST to."""
    _Capture.requests.clear()
    _Capture.bodies.clear()
    server = HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


def _run_hook(payload: dict, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*TRANSCRIPT, *args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_cli_runs_session_end_and_snapshot(tmp_path: Path, capture_server) -> None:
    target = tmp_path / "app.py"
    target.write_text("survived", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [
            _assistant_edit("toolu-shim", str(target), "survived"),
            _tool_result("toolu-shim"),
        ],
    )
    cache = tmp_path / "cache"
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
        "SEDIMENT_INGEST_TOKEN": "synthetic-token",
        "SEDIMENT_DELTA_CACHE": str(cache),
    }
    session_end = subprocess.run(
        [*TRANSCRIPT, "--agent", "claude-code"],
        input=json.dumps(
            {"session_id": "sess-shim", "transcript_path": str(transcript)}
        ),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert session_end.returncode == 0, session_end.stderr
    [(path, _, _)] = _Capture.requests
    assert path == "/v1/events"

    snapshot = subprocess.run(
        [
            *TRANSCRIPT,
            "snapshot",
            "--agent",
            "claude-code",
        ],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "sess-shim",
                "tool_use_id": "toolu-snapshot",
                "tool_name": "Write",
                "tool_input": {"file_path": str(target), "content": "changed"},
            }
        ),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert snapshot.returncode == 0, snapshot.stderr
    assert list(cache.rglob("*.json"))


def test_end_to_end_session_end_hook(tmp_path: Path, capture_server) -> None:
    target = tmp_path / "app.py"
    target.write_text("survived", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [
            _assistant_edit("toolu-e2e", str(target), "as written by the agent"),
            _tool_result("toolu-e2e"),
        ],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
        "SEDIMENT_INGEST_TOKEN": "tok-123",
        "OTEL_RESOURCE_ATTRIBUTES": "team=x,user.id=developer-1",
    }
    result = _run_hook(
        {"session_id": "sess-e2e", "transcript_path": str(transcript)},
        env,
        "--agent",
        "claude-code",
    )
    assert result.returncode == 0, result.stderr
    [(path, headers, payload)] = _Capture.requests
    assert path == "/v1/events"
    assert headers.get("Authorization") == "Bearer tok-123"
    assert headers.get("User-Agent") == "sediment-delivery/1"
    [event] = payload["events"]
    assert event["session_id"] == "sess-e2e"
    assert event["observed_file_text"] == "survived"
    assert event["user_id"] == "developer-1"


def test_bearer_token_from_otlp_headers_env(tmp_path: Path, capture_server) -> None:
    target = tmp_path / "app.py"
    target.write_text("v", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [_assistant_edit("toolu-1", str(target), "v"), _tool_result("toolu-1")],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
        "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer%20tok-otel",
    }
    result = _run_hook(
        {"session_id": "s", "transcript_path": str(transcript)},
        env,
        "--agent",
        "claude-code",
    )
    assert result.returncode == 0, result.stderr
    [(_, headers, _)] = _Capture.requests
    assert headers.get("Authorization") == "Bearer tok-otel"


def test_generic_otel_endpoint_never_activates_the_hook(
    tmp_path: Path, capture_server
) -> None:
    # Normative (privacy): /v1/logs is the standard OTLP path, so any
    # collector in a machine's generic telemetry config would accept this
    # payload. Edit text pairs ship only to an explicit SEDIMENT_EVENTS_ENDPOINT
    # — OTEL_EXPORTER_OTLP_ENDPOINT alone means NOT opted in.
    target = tmp_path / "app.py"
    target.write_text("v", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [_assistant_edit("toolu-1", str(target), "v"), _tool_result("toolu-1")],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{capture_server}",
    }
    result = _run_hook({"session_id": "s", "transcript_path": str(transcript)}, env)
    assert result.returncode == 0, result.stderr
    assert _Capture.requests == []


def test_unconfigured_or_broken_paths_always_exit_zero(tmp_path: Path) -> None:
    # No endpoint = not opted in: exit 0 before touching anything.
    result = _run_hook(
        {"session_id": "s", "transcript_path": "/nope"}, {"PATH": "/usr/bin:/bin"}
    )
    assert result.returncode == 0
    assert result.stdout == ""
    # Endpoint set but unreachable, transcript missing, stdin garbage — the
    # hook still must never fail the session end.
    env = {"PATH": "/usr/bin:/bin", "SEDIMENT_EVENTS_ENDPOINT": "http://127.0.0.1:9"}
    assert (
        _run_hook(
            {"session_id": "s", "transcript_path": "/nope"},
            env,
            "--agent",
            "claude-code",
        ).returncode
        == 0
    )
    proc = subprocess.run(
        [*TRANSCRIPT, "--agent", "claude-code"],
        input="not json",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0


def _pi_header(session_id: str = "sess-pi") -> dict:
    return {
        "type": "session",
        "version": 3,
        "id": session_id,
        "timestamp": "2026-08-05T01:00:00.000Z",
        "cwd": "/repo",
    }


def _pi_tool_call(call_id: str, name: str, arguments: dict, *, ts_ms=1782578510649):
    return {
        "type": "message",
        "id": f"e-{call_id}",
        "parentId": None,
        "timestamp": "2026-08-05T01:00:01.000Z",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "toolCall",
                    "id": call_id,
                    "name": name,
                    "arguments": arguments,
                }
            ],
            "timestamp": ts_ms,
        },
    }


def _pi_tool_result(call_id: str, *, is_error=False, ts_ms=1782578510650):
    return {
        "type": "message",
        "id": f"r-{call_id}",
        "parentId": f"e-{call_id}",
        "timestamp": "2026-08-05T01:00:02.000Z",
        "message": {
            "role": "toolResult",
            "toolCallId": call_id,
            "toolName": "write",
            "content": [],
            "isError": is_error,
            "timestamp": ts_ms,
        },
    }


def test_pi_write_and_edit_pairs(tmp_path: Path) -> None:
    written = tmp_path / "new.py"
    written.write_text("print('final')", encoding="utf-8")
    edited = tmp_path / "app.py"
    edited.write_text("edited on disk", encoding="utf-8")
    entries = [
        _pi_header(),
        _pi_tool_call(
            "call-w", "write", {"path": str(written), "content": "print('hi')"}
        ),
        _pi_tool_result("call-w"),
        _pi_tool_call(
            "call-e",
            "edit",
            {"path": str(edited), "edits": [{"oldText": "x", "newText": "y"}]},
        ),
        _pi_tool_result("call-e"),
    ]
    pairs = mod.build_pairs(entries, "sess-pi", agent="pi")
    by_id = {p["tool_use_id"]: p for p in pairs}
    assert by_id["call-w"]["applied_text"] == "print('hi')"
    assert by_id["call-w"]["observed_file_text"] == "print('final')"
    assert by_id["call-w"]["tool_name"] == "write"
    assert by_id["call-e"]["applied_text"] == "y"
    assert by_id["call-e"]["time_unix_nano"] == 1782578510649_000_000


def test_pi_multi_span_edit_keeps_each_span(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    entries = [
        _pi_header(),
        _pi_tool_call(
            "call-e",
            "edit",
            {
                "path": str(target),
                "edits": [
                    {"oldText": "a", "newText": "b"},
                    {"oldText": "c", "newText": "d"},
                ],
            },
        ),
        _pi_tool_result("call-e"),
    ]
    pairs = mod.build_pairs(entries, "sess-pi", agent="pi")
    assert [
        (p["edit_part_index"], p["removed_text"], p["applied_text"]) for p in pairs
    ] == [(0, "a", "b"), (1, "c", "d")]


def test_pi_error_and_resultless_calls_excluded(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    entries = [
        _pi_header(),
        _pi_tool_call("call-err", "write", {"path": str(target), "content": "x"}),
        _pi_tool_result("call-err", is_error=True),
        _pi_tool_call("call-open", "write", {"path": str(target), "content": "y"}),
        _pi_tool_call("call-read", "read", {"path": "/etc/passwd"}),
        _pi_tool_result("call-read"),
    ]
    assert mod.build_pairs(entries, "sess-pi", agent="pi") == []


def test_pi_session_header_mismatch_ships_nothing(tmp_path: Path) -> None:
    # The shim pairs (session_id, session file) by construction; a mismatch
    # means the wrong file was handed over — emitting under a foreign session
    # id would corrupt the join, so nothing ships (ADR 0002).
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    entries = [
        _pi_header("sess-other"),
        _pi_tool_call("call-w", "write", {"path": str(target), "content": "x"}),
        _pi_tool_result("call-w"),
    ]
    assert mod.build_pairs(entries, "sess-pi", agent="pi") == []


def test_payload_carries_agent_attribute(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-1", str(target), "original"),
        _tool_result("toolu-1"),
    ]
    pairs = mod.build_pairs(entries, agent="claude-code")
    [event] = mod.build_payload("sess-1", pairs, agent="pi")["events"]
    assert event["agent_harness"] == "pi"
    [event] = mod.build_payload("sess-1", pairs, agent="claude-code")["events"]
    assert event["agent_harness"] == "claude-code"


def test_pi_payload_cross_pins_with_server_translator(tmp_path: Path) -> None:
    from sediment_capture import validate_native_events

    target = tmp_path / "app.py"
    target.write_text("final text", encoding="utf-8")
    entries = [
        _pi_header(),
        _pi_tool_call("call-1", "write", {"path": str(target), "content": "original"}),
        _pi_tool_result("call-1"),
    ]
    payload = mod.build_payload(
        "sess-pi", mod.build_pairs(entries, "sess-pi", agent="pi"), agent="pi"
    )
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    [outcome] = validated.edit_observations
    assert outcome.agent_harness is AgentHarness.PI
    assert outcome.session_id == "sess-pi"
    assert (outcome.applied_text, outcome.observed_file_text) == (
        "original",
        "final text",
    )


def test_unknown_agent_exits_zero_without_posting(capture_server) -> None:
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
    }
    proc = _run_hook(
        {"session_id": "s", "transcript_path": "/nope"}, env, "--agent", "bogus"
    )
    assert proc.returncode == 0
    assert _Capture.requests == []


def test_missing_agent_exits_zero_without_posting(
    tmp_path: Path, capture_server
) -> None:
    target = tmp_path / "app.py"
    target.write_text("observed", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [
            _assistant_edit("toolu-1", str(target), "applied"),
            _tool_result("toolu-1"),
        ],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
    }
    proc = _run_hook({"session_id": "s", "transcript_path": str(transcript)}, env)
    assert proc.returncode == 0
    assert _Capture.requests == []


def test_end_to_end_pi_session(tmp_path: Path, capture_server) -> None:
    target = tmp_path / "app.py"
    target.write_text("survived", encoding="utf-8")
    session_file = _write_transcript(
        tmp_path,
        [
            _pi_header("sess-pi-e2e"),
            _pi_tool_call(
                "call-e2e", "write", {"path": str(target), "content": "as written"}
            ),
            _pi_tool_result("call-e2e"),
        ],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
        "SEDIMENT_INGEST_TOKEN": "synthetic-token",
    }
    proc = _run_hook(
        {"session_id": "sess-pi-e2e", "transcript_path": str(session_file)},
        env,
        "--agent",
        "pi",
    )
    assert proc.returncode == 0, proc.stderr
    [(_, _, payload)] = _Capture.requests
    [event] = payload["events"]
    assert event["agent_harness"] == "pi"
    assert event["session_id"] == "sess-pi-e2e"
    assert event["applied_text"] == "as written"
    assert event["observed_file_text"] == "survived"


# External-delta snapshots. The PreToolUse hook is the only baseline that
# survives Claude Code's ~10 KiB cap on toolUseResult.originalFile, so these
# drive it the way the harness does: snapshot with the file in its pre-edit
# state, then let the edit (and whatever else) land on disk before session
# end.


@pytest.fixture(autouse=True)
def delta_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the snapshot cache into the test tree — no test may write to
    the developer's real one. Tests that read the cache take this path."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("SEDIMENT_DELTA_CACHE", str(cache))
    for name in (
        "SEDIMENT_EVENTS_ENDPOINT",
        "SEDIMENT_INGEST_TOKEN",
        "SEDIMENT_API_BEARER_TOKEN",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "SEDIMENT_DELIVERY_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    return cache


def _snapshot(
    session_id, call_id, file_path, *, phase="PreToolUse", **tool_input
) -> None:
    mod.cmd_snapshot(
        {
            "hook_event_name": phase,
            "session_id": session_id,
            "tool_use_id": call_id,
            "tool_name": tool_input.pop("tool_name", "Edit"),
            "tool_input": {"file_path": str(file_path), **tool_input},
        }
    )


def _land(session_id, call_id, file_path, text, *, tool_name="Edit") -> None:
    """Write the agent's own result, then run the hook that fires after it."""
    file_path.write_text(text, encoding="utf-8")
    _snapshot(session_id, call_id, file_path, phase="PostToolUse", tool_name=tool_name)


def test_external_lines_counted_between_agent_edit_and_session_end(
    tmp_path: Path,
) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\nb\nc\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-1", target, "a\nB\nc\n")  # the agent's edit lands
    target.write_text("a\nB\nc\nd\ne\n", encoding="utf-8")  # something else appends

    entries = [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (2, 0)


def test_untouched_file_reports_zero_not_absent(tmp_path: Path) -> None:
    # Zero is a real observation — "nobody else touched it" — and must be
    # distinguishable from the no-window case below.
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-1", target, "a\nB\n")

    entries = [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (0, 0)


def test_no_snapshot_omits_counts_entirely(tmp_path: Path) -> None:
    # Hook not installed, or installed mid-session: absent, never zero.
    target = tmp_path / "app.py"
    target.write_text("a\nB\n", encoding="utf-8")
    entries = [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert "external_lines_added" not in pair
    assert "external_lines_removed" not in pair


def test_replacement_of_agent_lines_counts_both_sides(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("keep\nold\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="old", new_string="agent")
    _land("sess-1", "toolu-1", target, "keep\nagent\n")
    target.write_text("keep\nhand\nwritten\n", encoding="utf-8")

    entries = [
        _assistant_edit("toolu-1", str(target), "agent"),
        _tool_result("toolu-1"),
    ]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (2, 1)


def test_second_agent_edit_closes_the_first_window(tmp_path: Path) -> None:
    # The agent's own later edit must not read as an external change: the
    # first window closes at the second edit's pre-state, not at session end.
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-1", target, "a\nB\n")
    _snapshot("sess-1", "toolu-2", target, old_string="B", new_string="C\nD")
    _land("sess-1", "toolu-2", target, "a\nC\nD\n")

    entries = [
        _assistant_edit("toolu-1", str(target), "B"),
        _tool_result("toolu-1"),
        _assistant_edit("toolu-2", str(target), "C\nD", ts="2026-07-24T01:00:02.000Z"),
        _tool_result("toolu-2"),
    ]
    first, second = sorted(
        mod.build_pairs(entries, "sess-1", agent="claude-code"),
        key=lambda p: p["tool_use_id"],
    )
    assert (first["external_lines_added"], first["external_lines_removed"]) == (0, 0)
    assert (second["external_lines_added"], second["external_lines_removed"]) == (0, 0)


def test_edit_without_a_post_hook_opens_no_window(tmp_path: Path) -> None:
    # Nothing read the file after the call, so its result is unknown.
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    target.write_text("a\nB\n", encoding="utf-8")
    entries = [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert "external_lines_added" not in pair


def test_post_hashes_come_from_disk_not_from_the_tool_input(tmp_path: Path) -> None:
    # The tool matched and wrote text that its input doesn't spell. Reading the
    # result keeps the agent's own change out of the external counts.
    target = tmp_path / "app.py"
    target.write_text("say(\u201chi\u201d)\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string='say("hi")', new_string="x")
    _land("sess-1", "toolu-1", target, "say(\u201cbye\u201d)\nmore\n")
    entries = [_assistant_edit("toolu-1", str(target), "x"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (0, 0)


def test_overlapping_edits_open_no_window() -> None:
    # The second call read the file before the first call's result was read.
    first = {**_snap("toolu-1", 1, "a\n", "a\nb\n"), "post_ts": 3}
    second = {**_snap("toolu-2", 2, "a\n", "a\nb\nc\n"), "post_ts": 4}
    deltas = mod.external_deltas(
        [first, second], {"app.py": "a\nb\nc\n"}, {"toolu-1", "toolu-2"}
    )
    assert deltas == {"toolu-2": (0, 0)}


def _snap(call_id, ts, pre, post, file_path="app.py"):
    return {
        "call_id": call_id,
        "file_path": file_path,
        "ts": ts,
        "post_ts": ts,
        "pre": mod._line_hashes(pre),
        "post": None if post is None else mod._line_hashes(post),
    }


def test_rejected_calls_are_transparent_to_the_window_chain() -> None:
    # A rejected call never touched the file, so it neither opens nor closes
    # a window. Letting it close one would end the applied edit's window
    # early and strand the change after it on a call that ships no pair.
    snapshots = [
        _snap("toolu-applied", 1, "a\nb\n", "a\nB\n"),
        _snap("toolu-rejected", 2, "a\nB\n", "a\nNOPE\n"),
    ]
    observed_file_states = {"app.py": "a\nB\nhand\n"}
    deltas = mod.external_deltas(snapshots, observed_file_states, {"toolu-applied"})
    assert deltas["toolu-applied"] == (1, 0)
    assert "toolu-rejected" not in deltas


def test_unread_post_still_closes_the_previous_window() -> None:
    # post opens a window, pre closes one — so a call whose post was never
    # read still bounds its predecessor.
    snapshots = [
        _snap("toolu-1", 1, "a\n", "a\nb\n"),
        _snap("toolu-2", 2, "a\nb\nsneaked\n", None),
    ]
    deltas = mod.external_deltas(
        snapshots, {"app.py": "whatever\n"}, {"toolu-1", "toolu-2"}
    )
    assert deltas["toolu-1"] == (1, 0)  # "sneaked", not the session-end state
    assert "toolu-2" not in deltas


def test_snapshot_cache_stores_no_file_content(tmp_path: Path, delta_cache) -> None:
    # Normative: the cache is local-only, but it still holds hashes, never
    # lines — the wire carries counts alone.
    target = tmp_path / "app.py"
    target.write_text("api_key = 'SUPER_SECRET_VALUE'\n", encoding="utf-8")
    _snapshot(
        "sess-1", "toolu-1", target, old_string="'SUPER_SECRET_VALUE'", new_string="X"
    )
    blob = "".join(p.read_text(encoding="utf-8") for p in delta_cache.rglob("*.json"))
    assert blob, "snapshot should have been written"
    assert "SUPER_SECRET_VALUE" not in blob
    assert "api_key" not in blob


def test_session_end_clears_the_cache(tmp_path: Path, delta_cache) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="a", new_string="b")
    assert list(delta_cache.rglob("*.json"))
    mod._clear_cache("sess-1")
    assert not list(delta_cache.rglob("*.json"))


def test_counts_cross_pin_with_server_translator(tmp_path: Path) -> None:
    from sediment_capture import validate_native_events

    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-1", target, "a\nB\n")
    target.write_text("a\nB\nextra\n", encoding="utf-8")

    entries = [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")]
    payload = mod.build_payload(
        "sess-1",
        mod.build_pairs(entries, "sess-1", agent="claude-code"),
        agent="claude-code",
    )
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    [outcome] = validated.edit_observations
    assert outcome.external_lines_added == 1
    assert outcome.external_lines_removed == 0


def test_deleted_file_counts_the_whole_removal(tmp_path: Path) -> None:
    # observed_file_text="" is a real observation, not a gap — the boundary
    # that has bitten this repo before. An agent edit whose file is gone by
    # session end reports every line as externally removed.
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-1", target, "a\nB\n")
    target.unlink()

    entries = [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert pair["observed_file_text"] == ""
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (0, 2)


def test_empty_file_snapshot_is_a_window_not_a_gap(tmp_path: Path) -> None:
    # A Write creating a file snapshots pre=[] — falsy, but a real state.
    target = tmp_path / "new.py"
    _snapshot("sess-1", "toolu-1", target, tool_name="Write", content="one\ntwo\n")
    _land("sess-1", "toolu-1", target, "one\ntwo\n", tool_name="Write")

    entries = [
        _assistant_edit("toolu-1", str(target), "one\ntwo\n", name="Write"),
        _tool_result("toolu-1"),
    ]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (0, 0)


def test_cache_sweep_cannot_escape_its_own_root(tmp_path: Path, monkeypatch) -> None:
    # The stale-session sweep deletes directories. It must only ever reach
    # children of the cache root this hook created — pointing the override at
    # a home directory must not turn a sweep into deleting that home.
    home = tmp_path / "home"
    (home / "irreplaceable").mkdir(parents=True)
    (home / "irreplaceable" / "thesis.txt").write_text("years", encoding="utf-8")
    old = time.time() - 400 * 24 * 3600
    os.utime(home / "irreplaceable", (old, old))
    monkeypatch.setenv("SEDIMENT_DELTA_CACHE", str(home))

    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="a", new_string="b")
    mod._clear_cache("sess-1")

    assert (home / "irreplaceable" / "thesis.txt").exists()
    # Our own dirs still live under a path we made, and got cleaned.
    assert not list((home / "sediment" / "deltas").glob("sess-1"))


def test_cache_sweep_reaps_stale_sessions(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-dead", "toolu-1", target, old_string="a", new_string="b")
    dead = mod._cache_dir("sess-dead")
    old = time.time() - 400 * 24 * 3600
    os.utime(dead, (old, old))

    _snapshot("sess-live", "toolu-2", target, old_string="a", new_string="c")
    mod._clear_cache("sess-live")
    assert not dead.exists()


def test_failed_post_keeps_the_snapshots(
    tmp_path: Path, monkeypatch, delta_cache, capsys
) -> None:
    # A dropped POST must not cost the counts: the next fire needs them.
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "synthetic-token")
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-1", target, "a\nB\nhand\n")
    transcript = _write_transcript(
        tmp_path,
        [_assistant_edit("toolu-1", str(target), "B"), _tool_result("toolu-1")],
    )

    payload = json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert mod.main(["--agent", "claude-code"]) == 0  # unreachable remains fail-soft
    assert list(delta_cache.rglob("*.json")), "snapshots must survive a failed POST"
    summary, diagnostic = _emission_summary(capsys)
    assert summary["delivery_mode"] == "best_effort"
    assert summary["outcome"] == "partial"
    assert summary["unsuccessful_requests"] == {"pending": 1}
    assert summary["unsubmitted_requests"] == 0
    assert "snapshots cannot reconstruct" in diagnostic
    assert not (tmp_path / "delivery").exists()


def test_rejected_edit_does_not_hide_a_later_external_change(tmp_path: Path) -> None:
    # Agent edits, proposes a second edit the human rejects, then the human
    # fixes the file by hand. That is the most diagnostic human-correction
    # pattern there is, and the applied edit's tail must carry it — the
    # rejected call ships no pair, so a window ending at its pre-state would
    # drop the change and report a confident (0, 0).
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-applied", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-applied", target, "a\nB\n")  # applied
    _snapshot("sess-1", "toolu-rejected", target, old_string="B", new_string="NOPE")
    # rejected: the file is untouched by it
    # human fixes it; no PostToolUse fires for a refused call
    target.write_text("a\nB\nhand-written\n", encoding="utf-8")

    entries = [
        _assistant_edit("toolu-applied", str(target), "B"),
        _tool_result("toolu-applied"),
        _assistant_edit(
            "toolu-rejected", str(target), "NOPE", ts="2026-07-24T01:00:02.000Z"
        ),
        _tool_result("toolu-rejected", is_error=True),
    ]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert pair["tool_use_id"] == "toolu-applied"
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (1, 0)


def test_dropped_pair_costs_its_file_the_counts(tmp_path: Path) -> None:
    # An applied edit whose pair is dropped still consumed a window. The
    # survivors on that file must not look fully covered — the server sums
    # windows forward and would understate by an unknown amount.
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-small", target, old_string="a", new_string="A")
    _land("sess-1", "toolu-small", target, "A\n")
    _snapshot("sess-1", "toolu-big", target, old_string="A", new_string="B")
    _land("sess-1", "toolu-big", target, "B\n")

    entries = [
        _assistant_edit("toolu-small", str(target), "A"),
        _tool_result("toolu-small"),
        # Oversized original: this pair drops, taking its window with it.
        _assistant_edit(
            "toolu-big",
            str(target),
            "x" * (mod.MAX_TEXT_BYTES + 1),
            ts="2026-07-24T01:00:02.000Z",
        ),
        _tool_result("toolu-big"),
    ]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert pair["tool_use_id"] == "toolu-small"
    assert "external_lines_added" not in pair


def test_a_drop_on_one_file_leaves_other_files_covered(tmp_path: Path) -> None:
    good, bad = tmp_path / "good.py", tmp_path / "bad.py"
    good.write_text("a\n", encoding="utf-8")
    bad.write_text("z\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-good", good, old_string="a", new_string="A")
    _land("sess-1", "toolu-good", good, "A\n")
    _snapshot("sess-1", "toolu-bad", bad, old_string="z", new_string="Z")
    _land("sess-1", "toolu-bad", bad, "Z\n")

    entries = [
        _assistant_edit("toolu-good", str(good), "A"),
        _tool_result("toolu-good"),
        _assistant_edit("toolu-bad", str(bad), "x" * (mod.MAX_TEXT_BYTES + 1)),
        _tool_result("toolu-bad"),
    ]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert pair["tool_use_id"] == "toolu-good"
    assert (pair["external_lines_added"], pair["external_lines_removed"]) == (0, 0)


def test_missing_snapshot_never_blames_the_agents_own_next_edit(tmp_path: Path) -> None:
    # The false-positive this whole measurement must never produce. Edit 1 is
    # snapshotted; edit 2 is applied but its snapshot is missing (hook
    # installed mid-session, unreadable file, failed write). Without the
    # whole-timeline check, edit 1's window would close against session-end
    # content and report edit 2 — the agent's own work — as external.
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="a", new_string="A")
    _land("sess-1", "toolu-1", target, "A\n")
    # edit 2 applies with NO snapshot recorded
    target.write_text("A\nagent-second-edit\n", encoding="utf-8")

    entries = [
        _assistant_edit("toolu-1", str(target), "A"),
        _tool_result("toolu-1"),
        _assistant_edit(
            "toolu-2",
            str(target),
            "agent-second-edit",
            ts="2026-07-24T01:00:02.000Z",
        ),
        _tool_result("toolu-2"),
    ]
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert len(pairs) == 2
    for pair in pairs:
        assert "external_lines_added" not in pair, pair["tool_use_id"]


def test_unread_post_costs_its_file_the_counts(tmp_path: Path) -> None:
    # An applied edit with no usable window is a hole like any other.
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="a", new_string="A")
    _land("sess-1", "toolu-1", target, "A\n")
    _snapshot("sess-1", "toolu-2", target, old_string="A", new_string="B")
    target.write_text("A\nB\n", encoding="utf-8")  # no PostToolUse read

    entries = [
        _assistant_edit("toolu-1", str(target), "A"),
        _tool_result("toolu-1"),
        _assistant_edit("toolu-2", str(target), "B", ts="2026-07-24T01:00:02.000Z"),
        _tool_result("toolu-2"),
    ]
    for pair in mod.build_pairs(entries, "sess-1", agent="claude-code"):
        assert "external_lines_added" not in pair, pair["tool_use_id"]


def test_dotted_session_ids_never_become_a_cache_path(tmp_path: Path) -> None:
    # The session id becomes a directory that _clear_cache deletes. "." and
    # ".." satisfy the charset but are not children of anything, so a
    # malformed payload could walk out of the root and take a sibling
    # session's snapshots with it.
    for hostile in (".", "..", "..."):
        assert mod._cache_dir(hostile) is None, hostile

    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("innocent-session", "toolu-1", target, old_string="a", new_string="b")
    survivor = mod._cache_dir("innocent-session")
    assert survivor.exists()

    mod._clear_cache("..")  # must be a no-op, not a rampage
    assert survivor.exists()
    # And the hostile id writes nothing in the first place.
    _snapshot("..", "toolu-2", target, old_string="a", new_string="c")
    assert not (mod._cache_root().parent / "toolu-2.json").exists()


def _raise_home() -> Path:
    raise RuntimeError("Could not determine home directory.")


def test_cache_no_ops_when_no_base_resolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No override, no XDG dir, and no passwd entry for the uid: the cache
    # must no-op rather than raise and take the whole emit down with it.
    monkeypatch.delenv("SEDIMENT_DELTA_CACHE", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(mod.Path, "home", staticmethod(_raise_home))
    assert mod._cache_root() is None
    assert mod._cache_dir("sess-1") is None
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-1", target, old_string="a", new_string="b")
    assert mod._load_snapshots("sess-1") == []
    mod._clear_cache("sess-1")  # must not raise


def test_emit_posts_without_resolvable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_server
) -> None:
    monkeypatch.delenv("SEDIMENT_DELTA_CACHE", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(mod.Path, "home", staticmethod(_raise_home))
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", f"http://127.0.0.1:{capture_server}")
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "synthetic-token")
    target = tmp_path / "app.py"
    target.write_text("final", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [_assistant_edit("toolu-1", str(target), "orig"), _tool_result("toolu-1")],
    )
    payload = json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert mod.main(["--agent", "claude-code"]) == 0
    [(path, _, body)] = _Capture.requests
    assert path == "/v1/events"
    [event] = body["events"]
    assert event["session_id"] == "sess-1"
    assert event["observed_file_text"] == "final"


# Rejected edits. The reject markers are copied from real transcripts: entry-level
# `toolUseResult` is the exact string, and the model-visible content opens
# with the phrase. Both were present on all 8 real rejects surveyed; each is
# accepted alone so neither is a single point of failure.


def _reject_result(tool_use_id, *, tool_use_result=True, phrase=True):
    entry = {
        "type": "user",
        "timestamp": "2026-07-24T01:00:01.000Z",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "is_error": True,
                    "content": (
                        "The user doesn't want to proceed with this tool use. "
                        "The tool use was rejected (eg. if it was a mistake)."
                        if phrase
                        else "<tool_use_error>something else</tool_use_error>"
                    ),
                }
            ]
        },
    }
    if tool_use_result:
        entry["toolUseResult"] = "User rejected tool use"
    return entry


def _error_result(tool_use_id, text):
    return {
        "type": "user",
        "timestamp": "2026-07-24T01:00:01.000Z",
        "toolUseResult": f"Error: {text}",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "is_error": True,
                    "content": f"<tool_use_error>{text}</tool_use_error>",
                }
            ]
        },
    }


def test_user_rejected_edit_yields_the_proposed_text() -> None:
    entries = [
        _assistant_edit("toolu-1", "/repo/app.py", "def better(): ..."),
        _reject_result("toolu-1"),
    ]
    [rejected] = mod.extract_rejected_edits(entries)
    assert rejected["tool_use_id"] == "toolu-1"
    assert rejected["proposed"] == "def better(): ..."
    assert rejected["file_path"] == "/repo/app.py"
    assert rejected["tool_name"] == "Edit"
    assert rejected["time_unix_nano"] > 0


def test_either_reject_marker_alone_is_enough() -> None:
    edit = _assistant_edit("toolu-1", "/repo/app.py", "proposed")
    only_result = [edit, _reject_result("toolu-1", phrase=False)]
    only_phrase = [edit, _reject_result("toolu-1", tool_use_result=False)]
    assert len(mod.extract_rejected_edits(only_result)) == 1
    assert len(mod.extract_rejected_edits(only_phrase)) == 1


def test_tool_errors_are_not_rejections() -> None:
    # The model's text was never judged by anyone, so it is not a preference
    # signal. These are the real Edit failure modes from the transcripts.
    for text in (
        "String to replace not found in file.",
        "File has not been read yet. Read it first before writing to it.",
        "File has been modified since read, either by the user or by a linter.",
    ):
        entries = [
            _assistant_edit("toolu-1", "/repo/app.py", "proposed"),
            _error_result("toolu-1", text),
        ]
        assert mod.extract_rejected_edits(entries) == [], text


def test_word_rejected_in_tool_output_is_not_a_rejection() -> None:
    # `git push` prints "! [rejected]"; source files contain the word. A
    # substring test turned 8 real rejects into 23 during this issue's survey.
    entries = [
        _assistant_edit("toolu-1", "/repo/app.py", "proposed"),
        _error_result("toolu-1", "To github.com:o/r.git\n ! [rejected]  main -> main"),
    ]
    assert mod.extract_rejected_edits(entries) == []


def test_applied_and_interrupted_edits_are_not_rejections(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("applied", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-ok", str(target), "applied"),
        _tool_result("toolu-ok"),
        _assistant_edit("toolu-interrupted", str(target), "never resolved"),
    ]
    assert mod.extract_rejected_edits(entries) == []
    assert [
        p["tool_use_id"] for p in mod.build_pairs(entries, agent="claude-code")
    ] == ["toolu-ok"]


def test_rejected_write_uses_the_content_field() -> None:
    entries = [
        _assistant_edit("toolu-1", "/repo/new.py", "whole file", name="Write"),
        _reject_result("toolu-1"),
    ]
    [rejected] = mod.extract_rejected_edits(entries)
    assert rejected["tool_name"] == "Write"
    assert rejected["proposed"] == "whole file"


def test_oversized_rejected_edit_dropped() -> None:
    entries = [
        _assistant_edit("toolu-1", "/repo/app.py", "x" * (mod.MAX_TEXT_BYTES + 1)),
        _reject_result("toolu-1"),
    ]
    assert mod.extract_rejected_edits(entries) == []


def test_foreign_session_rejections_skipped() -> None:
    entries = [
        {
            **_assistant_edit("toolu-old", "/repo/a.py", "old"),
            "sessionId": "sess-old",
        },
        {**_reject_result("toolu-old"), "sessionId": "sess-old"},
        {
            **_assistant_edit("toolu-own", "/repo/a.py", "own"),
            "sessionId": "sess-own",
        },
        {**_reject_result("toolu-own"), "sessionId": "sess-own"},
    ]
    assert [
        r["tool_use_id"] for r in mod.extract_rejected_edits(entries, "sess-own")
    ] == ["toolu-own"]


def test_payload_carries_both_record_types(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    target = tmp_path / "app.py"
    target.write_text("applied", encoding="utf-8")
    entries = [
        _assistant_edit("toolu-ok", str(target), "applied"),
        _tool_result("toolu-ok"),
        _assistant_edit("toolu-no", "/repo/other.py", "refused"),
        _reject_result("toolu-no"),
    ]
    payload = mod.build_payload(
        "sess-1",
        mod.build_pairs(entries, agent="claude-code"),
        agent="claude-code",
        rejected=mod.extract_rejected_edits(entries),
    )
    events = payload["events"]
    kinds = [e["kind"] for e in events]
    assert kinds == ["edit_observation", "rejected_edit"]
    refused = events[1]
    # A refused edit never reached the file, so no observed state ships.
    assert "observed_file_text" not in refused
    assert refused["proposed"] == "refused"
    assert set(refused) == {
        "kind",
        "session_id",
        "call_ref_kind",
        "call_ref_id",
        "tool_name",
        "operation",
        "file_path",
        "proposed",
        "agent_harness",
        "occurred_at",
    }


def test_rejected_payload_cross_pins_with_server_translator() -> None:
    # The two ends of the refusal contract, pinned against each other.
    from sediment_capture import validate_native_events

    entries = [
        _assistant_edit("toolu-no", "/repo/app.py", "def worse(): ..."),
        _reject_result("toolu-no"),
    ]
    payload = mod.build_payload(
        "sess-42",
        [],
        agent="claude-code",
        rejected=mod.extract_rejected_edits(entries),
    )
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    observations = validated.edit_observations
    [rejected] = validated.rejected_edits
    assert rejected.session_id == "sess-42"
    assert rejected.call_ref_id == "toolu-no"
    assert rejected.proposed == "def worse(): ..."
    assert rejected.file_path == "/repo/app.py"
    assert rejected.tool_name == "Edit"
    assert rejected.operation == "replace"
    assert rejected.raw == {}
    # A refusal is not an edit observation — no fabricated pair rides along.
    assert observations == []


def test_permission_deny_then_retry_fixture_emits_linkage_identifiers_only(
    monkeypatch,
) -> None:
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    [linkage] = mod.extract_retry_linkages(
        _retry_fixture(), "6a33dc79-9a77-444d-afa8-6ad48d500916"
    )
    assert linkage == {
        "rejected_call_id": "toolu_rejected",
        "accepted_call_id": "toolu_accepted",
        "tool_name": "Edit",
        "file_path": "/repo/app.py",
        "time_unix_nano": 1786682856100000000,
    }

    payload = mod.build_payload(
        "6a33dc79-9a77-444d-afa8-6ad48d500916",
        [],
        agent="claude-code",
        linkages=[linkage],
    )
    [event] = payload["events"]
    assert event["kind"] == "retry_linkage"
    assert set(event) == {
        "kind",
        "session_id",
        "rejected_call_id",
        "accepted_call_id",
        "tool_name",
        "file_path",
        "agent_harness",
        "occurred_at",
    }
    assert "Use the bounded comparison instead." not in json.dumps(payload)
    assert "return rejected" not in json.dumps(payload)
    assert "return accepted" not in json.dumps(payload)


def test_retry_linkage_extraction_is_stable_under_shuffled_entries() -> None:
    entries = _retry_fixture()
    assert mod.extract_retry_linkages(entries) == mod.extract_retry_linkages(
        list(reversed(entries))
    )


def test_retry_linkage_excludes_tool_failure_and_missing_user_correction() -> None:
    entries = _retry_fixture()
    failed = json.loads(json.dumps(entries))
    failed[-1]["message"]["content"][0]["is_error"] = True
    assert mod.extract_retry_linkages(failed) == []

    no_correction = [entries[0], entries[1], entries[3], entries[4]]
    assert mod.extract_retry_linkages(no_correction) == []


def test_retry_linkage_excludes_cross_file_and_cross_session_attempts() -> None:
    entries = _retry_fixture()
    cross_file = json.loads(json.dumps(entries))
    cross_file[3]["message"]["content"][0]["input"]["file_path"] = "/repo/b.py"
    assert mod.extract_retry_linkages(cross_file) == []

    cross_session = json.loads(json.dumps(entries))
    cross_session[3]["sessionId"] = "other-session"
    cross_session[4]["sessionId"] = "other-session"
    assert mod.extract_retry_linkages(cross_session) == []
    assert mod.extract_retry_linkages(cross_session, entries[0]["sessionId"]) == []


@pytest.mark.parametrize(
    ("entry_index", "component"),
    [
        (0, "rejected call"),
        (1, "rejection outcome"),
        (2, "developer text"),
        (3, "accepted retry call"),
        (4, "accepted outcome"),
    ],
)
@pytest.mark.parametrize(
    "session_value",
    [None, "", "other-session"],
    ids=["missing", "empty", "mismatch"],
)
def test_retry_linkage_requires_explicit_matching_session_on_every_component(
    entry_index: int, component: str, session_value: str | None
) -> None:
    del component  # Gives each parametrized case a readable test id.
    entries = json.loads(json.dumps(_retry_fixture()))
    expected_session = entries[0]["sessionId"]
    if session_value is None:
        entries[entry_index].pop("sessionId")
    else:
        entries[entry_index]["sessionId"] = session_value

    assert mod.extract_retry_linkages(entries, expected_session) == []


def test_pure_regenerate_sequence_remains_excluded() -> None:
    entries = _retry_fixture()
    entries[1] = _tool_result("toolu_rejected")
    assert mod.extract_retry_linkages(entries) == []


def test_end_to_end_hook_ships_refusals_too(tmp_path: Path, capture_server) -> None:
    # One streamed transcript must supply both observations and refusals.
    target = tmp_path / "app.py"
    target.write_text("kept", encoding="utf-8")
    transcript = _write_transcript(
        tmp_path,
        [
            _assistant_edit("toolu-ok", str(target), "kept"),
            _tool_result("toolu-ok"),
            _assistant_edit("toolu-no", "/repo/refused.py", "def refused(): ..."),
            _reject_result("toolu-no"),
        ],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
        "SEDIMENT_INGEST_TOKEN": "synthetic-token",
        "SEDIMENT_DELTA_CACHE": str(tmp_path / "cache"),
    }
    result = _run_hook(
        {"session_id": "sess-mix", "transcript_path": str(transcript)},
        env,
        "--agent",
        "claude-code",
    )
    assert result.returncode == 0, result.stderr
    [(_, _, payload)] = _Capture.requests
    events = payload["events"]
    kinds = [e["kind"] for e in events]
    assert "edit_observation" in kinds
    assert "rejected_edit" in kinds, "refusals lost on the real path"
    refused = next(e for e in events if e["kind"] == "rejected_edit")
    assert refused["proposed"] == "def refused(): ..."
    assert refused["call_ref_id"] == "toolu-no"


def test_refusal_only_session_still_posts(tmp_path: Path, capture_server) -> None:
    # A session whose every edit was refused has no pairs at all. It must
    # still POST — the old `if not pairs: return 0` would have dropped it.
    transcript = _write_transcript(
        tmp_path,
        [
            _assistant_edit("toolu-no", "/repo/a.py", "refused"),
            _reject_result("toolu-no"),
        ],
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
        "SEDIMENT_INGEST_TOKEN": "synthetic-token",
        "SEDIMENT_DELTA_CACHE": str(tmp_path / "cache"),
    }
    result = _run_hook(
        {"session_id": "sess-all-refused", "transcript_path": str(transcript)},
        env,
        "--agent",
        "claude-code",
    )
    assert result.returncode == 0, result.stderr
    assert _Capture.requests, "a refusal-only session must still ship"
    [(_, _, payload)] = _Capture.requests
    [event] = payload["events"]
    assert event["kind"] == "rejected_edit"


_CODEX_COMMAND = (
    "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: counter.js\n@@\n"
    "-old(counter, delta, result);\n+++counter; update_total(counter, delta, result);\n"
    "*** End Patch\nPATCH"
)
_CODEX_OUTPUT = (
    "Chunk ID: abc\nWall time: 0.1000 seconds\nProcess exited with code 0\nOutput:\nok"
)
_CODEX_APPLIED = "++counter; update_total(counter, delta, result);"


def _codex_shell_entries(
    cwd, *, output=_CODEX_OUTPUT, command=_CODEX_COMMAND, **arguments
):
    return [
        _codex_session("sess-codex", cwd),
        {
            "timestamp": "2026-08-28T22:12:36.898Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "shell",
                "arguments": json.dumps({"cmd": command, **arguments}),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "shell",
                "output": output,
            },
        },
    ]


def test_codex_native_variants_preserve_authored_increment_and_retention(tmp_path):
    from sediment_capture import validate_native_events
    from sediment_derive.survival_scoring import four_gram_containment

    source = (TRANSCRIPT_FIXTURES / "codex_native_file_changes.jsonl").read_text()
    entries = [
        json.loads(line)
        for line in source.replace("__ROOT__", str(tmp_path)).splitlines()
    ]
    (tmp_path / "counter.js").write_text(_CODEX_APPLIED + "\n")
    pairs = mod.build_pairs(entries, "sess-codex", agent="codex")
    assert len(pairs) == 2
    assert pairs[0]["applied_text"] == "old(counter, delta, result);\n"
    assert pairs[1]["applied_text"] == _CODEX_APPLIED
    payload = mod.build_payload("sess-codex", pairs, agent="codex")
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    facts = validated.edit_observations
    assert len(facts) == 2
    updated = next(fact for fact in facts if fact.call_ref_id == "native-update")
    assert (
        four_gram_containment(updated.applied_text, updated.observed_file_text) == 1.0
    )


@pytest.mark.parametrize("workdir_kind", ["absolute", "relative", "absent"])
def test_codex_shell_uses_execution_directory_and_preserves_increment(
    tmp_path, workdir_kind
):
    project = tmp_path / "project"
    project.mkdir()
    target = project / "counter.js"
    target.write_text(_CODEX_APPLIED)
    kwargs = (
        {}
        if workdir_kind == "absent"
        else {"workdir": str(project) if workdir_kind == "absolute" else "project"}
    )
    cwd = project if workdir_kind == "absent" else tmp_path
    entries = _codex_shell_entries(cwd, **kwargs)
    [pair] = mod.build_pairs(entries, "sess-codex", agent="codex")
    assert pair["file_path"] == "counter.js"
    assert pair["applied_text"] == pair["observed_file_text"] == _CODEX_APPLIED


@pytest.mark.parametrize("invalid", [None, "", 12, [], "missing", "not-directory"])
def test_codex_invalid_explicit_workdir_never_falls_back(tmp_path, invalid, capsys):
    (tmp_path / "counter.js").write_text(_CODEX_APPLIED)
    (tmp_path / "not-directory").write_text("file")
    entries = _codex_shell_entries(tmp_path, workdir=invalid)
    assert mod.build_pairs(entries, "sess-codex", agent="codex") == []
    assert capsys.readouterr().err.count("execution_directory_invalid") == 1


@pytest.mark.parametrize(
    "command", ["cd project && " + _CODEX_COMMAND, _CODEX_COMMAND + "\ncd project"]
)
def test_codex_directory_changing_command_declines_without_execution(
    tmp_path, command, capsys
):
    entries = _codex_shell_entries(tmp_path, command=command)
    assert mod.build_pairs(entries, "sess-codex", agent="codex") == []
    assert capsys.readouterr().err.count("execution_directory_unknown") == 1


@pytest.mark.parametrize(
    "output,reason",
    [
        ("Exit code: 0\nWall time: 0.1 seconds\nOutput:\nok", None),
        (_CODEX_OUTPUT, None),
        (_CODEX_OUTPUT.replace("code 0", "code 1"), "execution_failed"),
        ("Wall time: 0.1 seconds\nOutput:\nExit code: 0\n", "execution_status_unknown"),
        ("stdout\nExit code: 0\n", "execution_status_unknown"),
        (
            "Exit code: 0\nProcess exited with code 1\nWall time: 0.1 seconds\nOutput:\n",
            "execution_status_conflict",
        ),
        (
            "Exit code: false\nWall time: 0.1 seconds\nOutput:\n",
            "execution_status_unknown",
        ),
        ("", "execution_status_unknown"),
    ],
)
def test_codex_result_status_comes_only_from_anchored_metadata(
    tmp_path, output, reason, capsys
):
    (tmp_path / "counter.js").write_text(_CODEX_APPLIED)
    pairs = mod.build_pairs(
        _codex_shell_entries(tmp_path, output=output), "sess-codex", agent="codex"
    )
    if reason:
        assert pairs == []
        assert capsys.readouterr().err.count(reason) == 1
    else:
        assert len(pairs) == 1


@pytest.mark.parametrize(
    "kind", ["unreadable", "unresolved-parent", "dangling-link", "missing", "empty"]
)
def test_codex_observed_file_state_distinguishes_missing_from_unreadable(
    tmp_path, kind, capsys
):
    path = "counter.js"
    target = tmp_path / path
    if kind == "unreadable":
        target.write_bytes(b"\xff")
    elif kind == "unresolved-parent":
        path = "missing-parent/counter.js"
    elif kind == "dangling-link":
        target.symlink_to(tmp_path / "absent-target")
    elif kind == "empty":
        target.write_text("")
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch("native", {path: {"type": "add", "content": _CODEX_APPLIED}}),
    ]
    pairs = mod.build_pairs(entries, "sess-codex", agent="codex")
    if kind in {"missing", "empty"}:
        assert len(pairs) == 1
        assert pairs[0]["observed_file_text"] == ""
    else:
        assert pairs == []
        assert capsys.readouterr().err.count("observation_unreadable") == 1


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"type": "delete"}, "unsupported_patch_kind"),
        (
            {"type": "add", "unified_diff": "@@ -0,0 +1 @@\n+invented\n"},
            "malformed_patch",
        ),
        ({"type": "update", "unified_diff": "+unframed\n"}, "malformed_patch"),
        (
            {"type": "update", "unified_diff": "@@ -1,2 +1,2 @@\n-old\n+new\n"},
            "malformed_patch",
        ),
    ],
)
def test_codex_native_patch_grammar_declines_unproved_proposals(
    tmp_path, change, reason, capsys
):
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch("native", {"counter.js": change}),
    ]
    assert mod.build_pairs(entries, "sess-codex", agent="codex") == []
    assert capsys.readouterr().err.count(reason) == 1


def test_codex_missing_directory_is_unknown_but_explicit_absolute_workdir_suffices(
    tmp_path, capsys
):
    entries = _codex_shell_entries(tmp_path)
    del entries[0]["payload"]["cwd"]
    assert mod.build_pairs(entries, "sess-codex", agent="codex") == []
    assert capsys.readouterr().err.count("execution_directory_unknown") == 1
    (tmp_path / "counter.js").write_text(_CODEX_APPLIED)
    arguments = json.loads(entries[1]["payload"]["arguments"])
    arguments["workdir"] = str(tmp_path)
    entries[1]["payload"]["arguments"] = json.dumps(arguments)
    assert len(mod.build_pairs(entries, "sess-codex", agent="codex")) == 1


def test_codex_conflicting_result_records_decline_once(tmp_path, capsys):
    entries = _codex_shell_entries(tmp_path)
    entries.append(
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "shell",
                "output": _CODEX_OUTPUT.replace("code 0", "code 1"),
            },
        }
    )
    assert mod.build_pairs(entries, "sess-codex", agent="codex") == []
    assert capsys.readouterr().err.count("execution_status_conflict") == 1


def test_codex_stdout_cannot_override_nonzero_metadata(tmp_path, capsys):
    output = _CODEX_OUTPUT.replace("code 0", "code 1") + "\nExit code: 0\n"
    assert (
        mod.build_pairs(
            _codex_shell_entries(tmp_path, output=output), "sess-codex", agent="codex"
        )
        == []
    )
    assert capsys.readouterr().err.count("execution_failed") == 1


@pytest.mark.parametrize(
    "command",
    [
        _CODEX_COMMAND.replace("<<'PATCH'", "<<PATCH").replace(
            "+++counter", "+$counter"
        ),
        _CODEX_COMMAND + " ",
    ],
)
def test_codex_shell_grammar_declines_expansion_and_invalid_terminator(
    tmp_path, command
):
    assert (
        mod.build_pairs(
            _codex_shell_entries(tmp_path, command=command), "sess-codex", agent="codex"
        )
        == []
    )


def test_codex_oversized_hunk_count_declines_without_losing_valid_sibling(
    tmp_path, capsys
):
    bad = {
        "type": "update",
        "unified_diff": "@@ -1 +1," + "9" * 5000 + " @@\n-old\n+new\n",
    }
    good = {"type": "add", "content": "kept"}
    (tmp_path / "good.js").write_text("kept")
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch("bad", {"bad.js": bad}),
        _codex_patch("good", {"good.js": good}),
    ]
    [pair] = mod.build_pairs(entries, "sess-codex", agent="codex")
    assert pair["tool_use_id"] == "good"
    assert capsys.readouterr().err.count("malformed_patch") == 1


def test_codex_deleted_increment_has_zero_retention(tmp_path):
    from sediment_derive.survival_scoring import four_gram_containment

    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch(
            "deleted-increment",
            {
                "counter.js": {
                    "type": "update",
                    "move_path": None,
                    "unified_diff": "@@ -1 +1 @@\n-old(counter);\n+"
                    + _CODEX_APPLIED
                    + "\n",
                }
            },
        ),
    ]
    [pair] = mod.build_pairs(entries, "sess-codex", agent="codex")
    assert pair["applied_text"] == _CODEX_APPLIED
    assert pair["observed_file_text"] == ""
    assert (
        four_gram_containment(pair["applied_text"], pair["observed_file_text"]) == 0.0
    )


@pytest.mark.parametrize("context", ["", "@@\n", "@@ function counter\n"])
@pytest.mark.parametrize("move", [False, True])
@pytest.mark.parametrize("end_of_file", [False, True])
def test_codex_shell_first_update_hunk_preserves_text_and_retention(
    tmp_path, context, move, end_of_file
):
    from sediment_capture import validate_native_events
    from sediment_derive.survival_scoring import four_gram_containment

    target = tmp_path / ("moved.js" if move else "counter.js")
    prefix = "function counter\n" if context.startswith("@@ ") else ""
    target.write_text(prefix + _CODEX_APPLIED + "\n")
    body = (
        ("*** Move to: moved.js\n" if move else "")
        + context
        + "-old(counter, delta, result);\n+"
        + _CODEX_APPLIED
        + "\n"
        + ("*** End of File\n" if end_of_file else "")
    )
    command = (
        "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: counter.js\n"
        + body
        + "*** End Patch\nPATCH"
    )
    [pair] = mod.build_pairs(
        _codex_shell_entries(tmp_path, command=command), "sess-codex", agent="codex"
    )
    assert pair["file_path"] == "counter.js"
    assert pair["applied_text"] == _CODEX_APPLIED
    assert pair["observed_file_text"] == target.read_text()
    payload = mod.build_payload("sess-codex", [pair], agent="codex")
    validated = validate_native_events(payload["events"], org_id="acme")
    assert not validated.skips
    [fact] = validated.edit_observations
    assert four_gram_containment(fact.applied_text, fact.observed_file_text) == 1.0


@pytest.mark.parametrize(
    "body",
    [
        "",
        "*** End of File\n",
        "+valid\nunprefixed body\n",
        "+valid\n*** End of File\n+after end\n",
    ],
)
def test_codex_shell_headerless_hunk_keeps_malformed_body_guard(tmp_path, body, capsys):
    (tmp_path / "counter.js").write_text("valid\n")
    command = (
        "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: counter.js\n"
        + body
        + "*** End Patch\nPATCH"
    )
    assert (
        mod.build_pairs(
            _codex_shell_entries(tmp_path, command=command), "sess-codex", agent="codex"
        )
        == []
    )
    assert capsys.readouterr().err.count("malformed_patch") == 1


def test_codex_shell_headerless_hunk_accepts_a_second_file_marker(tmp_path):
    counter = tmp_path / "counter.js"
    sibling = tmp_path / "sibling.js"
    counter.write_text("valid\n")
    sibling.write_text("other\n")
    command = (
        "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: counter.js\n"
        "+valid\n*** Update File: sibling.js\n+other\n"
        "*** End Patch\nPATCH"
    )
    pairs = mod.build_pairs(
        _codex_shell_entries(tmp_path, command=command), "sess-codex", agent="codex"
    )
    by_path = {pair["file_path"]: pair for pair in pairs}
    assert set(by_path) == {"counter.js", "sibling.js"}
    assert by_path["counter.js"]["applied_text"] == "valid"
    assert by_path["sibling.js"]["applied_text"] == "other"
    assert by_path["counter.js"]["observed_file_text"] == counter.read_text()
    assert by_path["sibling.js"]["observed_file_text"] == sibling.read_text()


def _large_transcript(tmp_path, count=32):
    target = tmp_path / "large.py"
    observed = "a" * (256 * 1024)
    target.write_text(observed)
    entries = []
    expected = []
    for index in range(count):
        call_id = f"large-{index}"
        entries.extend(
            [
                _assistant_edit(call_id, str(target), "X", ts="2026-07-24T01:00:00Z"),
                _tool_result(call_id),
            ]
        )
        expected.append(
            {
                "kind": "edit_observation",
                "session_id": "sess-1",
                "agent_harness": "claude-code",
                "file_path": str(target),
                "call_ref_kind": "tool_call",
                "call_ref_id": call_id,
                "tool_name": "Edit",
                "operation": "replace",
                "applied_text": "X",
                "observed_file_text": observed,
                "occurred_at": "2026-07-24T01:00:00+00:00",
            }
        )
    return target, _write_transcript(tmp_path, entries), expected


def test_32_observation_hook_posts_complete_bounded_requests(tmp_path, capture_server):
    from sediment_cli.delivery import MAX_ENTRY_BYTES

    _, transcript, expected = _large_transcript(tmp_path)
    expected_with_user = [{**e, "user_id": "original-user"} for e in expected]
    result = _run_hook(
        {"session_id": "sess-1", "transcript_path": str(transcript)},
        {
            "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{capture_server}",
            "SEDIMENT_INGEST_TOKEN": "synthetic-token",
            "OTEL_RESOURCE_ATTRIBUTES": "user.id=original-user",
            "SEDIMENT_DELTA_CACHE": str(tmp_path / "cache"),
        },
        "--agent",
        "claude-code",
    )
    assert result.returncode == 0, result.stderr
    assert len(_Capture.bodies) > 1, result.stderr
    assert all(len(body) <= MAX_ENTRY_BYTES for body in _Capture.bodies)
    decoded = [json.loads(body) for body in _Capture.bodies]
    assert all(payload["schema_version"] == 1 for payload in decoded)
    events = [event for payload in decoded for event in payload["events"]]
    assert all(event.pop("observed_at") for event in events)
    assert events == expected_with_user


@pytest.mark.parametrize("headroom", [0, -1])
def test_transcript_packing_uses_exact_encoded_boundary(monkeypatch, headroom):
    delivery = mod.delivery
    events = [
        {"kind": "edit_observation", "text": text, "user_id": "雪"}
        for text in ['é雪 😀 "\\\n', "next"]
    ]
    payload = {"schema_version": 1, "events": events}
    encoded = json.dumps(payload, allow_nan=False).encode()
    monkeypatch.setattr(delivery, "MAX_ENTRY_BYTES", len(encoded) + headroom)
    prepared, oversized = mod._prepare_requests("http://127.0.0.1:9", payload)
    assert oversized == 0
    assert len(prepared) == (1 if headroom == 0 else 2)
    assert all(len(request.body) <= delivery.MAX_ENTRY_BYTES for request, _ in prepared)
    assert [
        event for request, _ in prepared for event in json.loads(request.body)["events"]
    ] == events
    if headroom == 0:
        assert prepared[0][0].body == encoded


def test_transcript_packing_preserves_mixed_records_and_encodes_each_once(monkeypatch):
    pairs = [
        {
            "tool_use_id": "edit",
            "time_unix_nano": 1784854800000000001,
            "tool_name": "Edit",
            "file_path": "a.py",
            "applied_text": "é\\\n",
            "observed_at": "2026-07-24T01:00:00+00:00",
            "observed_file_text": '"kept"',
            "external_lines_added": 2,
            "external_lines_removed": 0,
        }
    ]
    rejected = [
        {
            "tool_use_id": "rejected",
            "time_unix_nano": 1784854800000000002,
            "tool_name": "Write",
            "file_path": "a.py",
            "proposed": "雪",
        }
    ]
    linkages = [
        {
            "rejected_call_id": "rejected",
            "accepted_call_id": "edit",
            "time_unix_nano": 1784854800000000003,
            "tool_name": "Write",
            "file_path": "a.py",
        }
    ]
    payload = mod.build_payload(
        "sess-1",
        pairs,
        agent="claude-code",
        rejected=rejected,
        linkages=linkages,
    )
    events = payload["events"]
    largest_single = max(
        len(json.dumps({"schema_version": 1, "events": [event]}).encode())
        for event in events
    )
    original_dumps = json.dumps
    encoded_events = []

    def count_encoding(value, *args, **kwargs):
        if any(value is event for event in events):
            encoded_events.append(value)
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(mod.json, "dumps", count_encoding)
    monkeypatch.setattr(mod.delivery, "MAX_ENTRY_BYTES", largest_single)
    prepared, oversized = mod._prepare_requests("http://127.0.0.1:9", payload)
    assert oversized == 0
    assert len(prepared) == 3
    assert encoded_events == events
    assert [
        event for request, _ in prepared for event in json.loads(request.body)["events"]
    ] == events
    assert [count for _, count in prepared] == [1, 1, 1]


def _emission_summary(capsys):
    lines = capsys.readouterr().err.splitlines()
    [summary] = [
        line.split("emission_summary ", 1)[1]
        for line in lines
        if "emission_summary " in line
    ]
    return json.loads(summary), "\n".join(lines)


def _small_emission(tmp_path, monkeypatch, count=4):
    target = tmp_path / "source.py"
    target.write_text("before\n")
    _snapshot("sess-1", "small-0", target, old_string="before", new_string="after")
    target.write_text("after\n")
    transcript = _write_transcript(
        tmp_path,
        [
            entry
            for index in range(count)
            for entry in (
                _assistant_edit(f"small-{index}", str(target), "after"),
                _tool_result(f"small-{index}"),
            )
        ],
    )
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(tmp_path / "delivery"))
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "sess-1",
                    "transcript_path": str(transcript),
                }
            )
        ),
    )
    monkeypatch.setattr(mod.delivery, "MAX_ENTRY_BYTES", 560)
    return target, transcript


def test_individually_oversized_record_keeps_valid_siblings_and_snapshots(
    tmp_path, monkeypatch, delta_cache, capsys
):
    target, transcript = _small_emission(tmp_path, monkeypatch, count=2)
    entries = [
        _assistant_edit("small-0", str(target), "after"),
        _tool_result("small-0"),
        _assistant_edit("metadata" * 500, str(target), "after"),
        _tool_result("metadata" * 500),
        _assistant_edit("small-1", str(target), "after"),
        _tool_result("small-1"),
    ]
    _write_transcript(tmp_path, entries)
    assert mod.main(["--agent", "claude-code"]) == 0
    summary, diagnostic = _emission_summary(capsys)
    assert summary["candidate_records"] == {
        "edit_observations": 3,
        "rejected_edits": 0,
        "retry_linkages": 0,
    }
    assert summary["record_too_large"] == 1
    assert summary["queued_requests"] == summary["queued_records"] == 2
    assert summary["unsubmitted_records"] == 0
    assert summary["outcome"] == "partial"
    assert "snapshots cannot reconstruct" in diagnostic
    assert list(delta_cache.rglob("*.json"))
    assert mod.delivery.status(tmp_path / "delivery")["pending"] == 2


@pytest.mark.parametrize(
    "status", ["pending", "blocked", "declined", "io_error", "publication_error"]
)
def test_partial_publication_counts_attempts_and_unsubmitted_suffix(
    tmp_path, monkeypatch, delta_cache, capsys, status
):
    _small_emission(tmp_path, monkeypatch)
    delivery = mod.delivery
    actual_deliver = delivery.deliver
    attempted = []

    def deliver(request):
        attempted.append(request)
        if len(attempted) == 2:
            if status == "io_error":
                raise OSError("private-source-token")
            if status == "publication_error":
                raise RuntimeError("private-source-token")
            return delivery.Disposition(
                request.delivery_id, status, "transport_failure"
            )
        return actual_deliver(request)

    monkeypatch.setattr(delivery, "deliver", deliver)
    assert mod.main(["--agent", "claude-code"]) == 0
    summary, diagnostic = _emission_summary(capsys)
    interrupted = status in {"io_error", "publication_error"}
    expected_accepted = 1 if interrupted else 3
    expected_unsubmitted = 2 if interrupted else 0
    assert summary["prepared_requests"] == 4
    assert len(attempted) == 4 - expected_unsubmitted
    assert summary["queued_requests"] == summary["queued_records"] == expected_accepted
    assert summary["unsuccessful_requests"] == {status: 1}
    assert summary["unsuccessful_records"] == {status: 1}
    assert summary["unsubmitted_requests"] == expected_unsubmitted
    assert summary["unsubmitted_records"] == expected_unsubmitted
    assert summary["outcome"] == "partial"
    assert "private-source-token" not in diagnostic
    assert list(delta_cache.rglob("*.json"))
    assert delivery.status(tmp_path / "delivery")["pending"] == expected_accepted


def test_full_buffer_declines_chunks_without_losing_accepted_prefix(
    tmp_path, monkeypatch, delta_cache, capsys
):
    _small_emission(tmp_path, monkeypatch)
    delivery = mod.delivery
    monkeypatch.setattr(delivery, "MAX_ACTIVE_ENTRIES", 2)
    assert mod.main(["--agent", "claude-code"]) == 0
    summary, _ = _emission_summary(capsys)
    assert summary["queued_requests"] == summary["queued_records"] == 2
    assert summary["unsuccessful_requests"] == {"declined": 2}
    assert summary["unsuccessful_records"] == {"declined": 2}
    assert summary["unsubmitted_requests"] == summary["unsubmitted_records"] == 0
    assert delivery.status(tmp_path / "delivery")["pending"] == 2
    assert list(delta_cache.rglob("*.json"))


def test_multirequest_process_replay_preserves_postgres_facts_after_lost_ack(
    tmp_path, delta_cache, postgres_store
):
    from sediment_capture import validate_native_events
    from sediment_cli import delivery

    received = []
    stored_counts = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/events"
            assert self.headers["Authorization"] == "Bearer synthetic-token"
            body = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(body)
            validated = validate_native_events(payload["events"], org_id="acme")
            assert not validated.skips
            observations = validated.edit_observations
            stored = sum(
                postgres_store.store_edit_observation(fact) for fact in observations
            )
            stored_counts.append(stored)
            first_delivery = body not in received
            received.append(body)
            if first_delivery:
                # PostgreSQL committed each Fact; the sender never receives its
                # acknowledgment and must retain the exact prepared request.
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "stored": stored,
                        "duplicates": len(observations) - stored,
                        "skipped": {},
                    }
                ).encode()
            )

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        target, transcript, expected = _large_transcript(tmp_path)
        _snapshot("sess-1", "large-0", target, old_string="a", new_string="X")
        assert list(delta_cache.rglob("*.json"))
        directory = tmp_path / "delivery"
        env = {
            **os.environ,
            "OTEL_RESOURCE_ATTRIBUTES": "",
            "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            "SEDIMENT_INGEST_TOKEN": "synthetic-token",
            "SEDIMENT_DELIVERY_DIR": str(directory),
            "SEDIMENT_DELTA_CACHE": str(delta_cache),
        }
        result = _run_hook(
            {"session_id": "sess-1", "transcript_path": str(transcript)},
            env,
            "--agent",
            "claude-code",
        )
        assert result.returncode == 0, result.stderr
        import sqlite3

        buffer_file = directory / delivery.DB_FILENAME
        with sqlite3.connect(str(buffer_file)) as conn:
            originals = [
                row[0]
                for row in conn.execute(
                    "SELECT body FROM deliveries WHERE completed_at IS NULL "
                    "ORDER BY enqueued_at, delivery_id"
                ).fetchall()
            ]
        assert len(originals) == 2
        assert received == []
        assert not list(delta_cache.rglob("*.json"))
        events = [event for body in originals for event in json.loads(body)["events"]]
        assert all(event.pop("observed_at") for event in events)
        assert events == expected
        target.write_text("changed after enqueue")
        transcript.unlink()

        def replay():
            result = subprocess.run(
                [sys.executable, delivery.__file__, "replay"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        first = replay()
        assert first["attempted"] == first["pending"] == 2
        assert received == originals
        retained = postgres_store.read_edit_observations("acme")
        assert len(retained) == 32
        assert {fact.call_ref_id for fact in retained} == {
            f"large-{index}" for index in range(32)
        }
        assert all(
            fact.session_id == "sess-1"
            and fact.file_path == str(target)
            and fact.applied_text == "X"
            and fact.observed_file_text == "a" * (256 * 1024)
            and fact.occurred_at == datetime(2026, 7, 24, 1, tzinfo=UTC)
            for fact in retained
        )
        assert sum(stored_counts) == 32
        # Make retry scheduling due explicitly; don't sleep or change payloads.
        with sqlite3.connect(str(buffer_file)) as conn:
            conn.execute(
                "UPDATE deliveries SET next_attempt = 0 WHERE completed_at IS NULL"
            )
        second = replay()
        assert second["attempted"] == second["acknowledged"] == 2
        assert sorted(received[2:]) == sorted(originals)
        assert stored_counts[2:] == [0, 0]
        assert postgres_store.read_edit_observations("acme") == retained
        assert delivery.status(directory)["pending"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_buffered_transcript_replays_original_observation(
    tmp_path, monkeypatch, delta_cache, capture_server
):
    endpoint = f"http://127.0.0.1:{capture_server}"
    directory = tmp_path / "delivery"
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(directory))
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", endpoint)
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "token")
    target = tmp_path / "source.py"
    target.write_text("before\n")
    _snapshot("sess-1", "toolu-1", target, old_string="before", new_string="captured")
    target.write_text("captured\n")
    transcript = _write_transcript(
        tmp_path,
        [_assistant_edit("toolu-1", str(target), "captured"), _tool_result("toolu-1")],
    )
    hook = {"session_id": "sess-1", "transcript_path": str(transcript)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook)))
    assert mod.main(["--agent", "claude-code"]) == 0
    assert directory.exists(), "prepared observation was not retained"
    assert _Capture.requests == [], "buffered capture attempted HTTP before replay"
    assert not list(delta_cache.rglob("*.json")), (
        "durable acceptance must clear snapshots"
    )
    target.write_text("edited after original observation\n")
    transcript.unlink()  # replay cannot depend on either mutable source
    from sediment_cli import delivery

    result = subprocess.run(
        [sys.executable, delivery.__file__, "replay"],
        env={**os.environ, "SEDIMENT_DELIVERY_DIR": str(directory)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["acknowledged"] == 1
    [(_, _, payload)] = _Capture.requests
    [event] = payload["events"]
    assert event["observed_file_text"] == "captured\n"
    assert event["call_ref_id"] == "toolu-1"
    assert event["session_id"] == "sess-1"
    assert event["occurred_at"] == "2026-07-24T01:00:00+00:00"


@pytest.mark.parametrize("authenticated", [False, True])
def test_storage_fault_clears_snapshots_only_after_direct_acknowledgment(
    tmp_path, monkeypatch, delta_cache, capture_server, authenticated
):
    directory = tmp_path / "unsafe"
    directory.mkdir(mode=0o755)
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(directory))
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", f"http://127.0.0.1:{capture_server}")
    if authenticated:
        monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "synthetic-token")
    target = tmp_path / "source.py"
    target.write_text("before\n")
    _snapshot("sess-1", "toolu-1", target, old_string="before", new_string="captured")
    target.write_text("captured\n")
    transcript = _write_transcript(
        tmp_path,
        [_assistant_edit("toolu-1", str(target), "captured"), _tool_result("toolu-1")],
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})
        ),
    )
    assert mod.main(["--agent", "claude-code"]) == 0
    assert bool(list(delta_cache.rglob("*.json"))) is not authenticated
    assert len(_Capture.requests) == int(authenticated)
    if authenticated:
        event = _Capture.requests[0][2]["events"][0]
        assert event["observed_file_text"] == "captured\n"
        assert event["session_id"] == "sess-1"
        assert event["call_ref_id"] == "toolu-1"
        assert event["occurred_at"] == "2026-07-24T01:00:00+00:00"
    assert list(directory.iterdir()) == []


def test_buffer_directory_does_not_enable_transcript_capture(tmp_path, monkeypatch):
    directory = tmp_path / "delivery"
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(directory))
    monkeypatch.delenv("SEDIMENT_EVENTS_ENDPOINT", raising=False)

    class Unreadable:
        def read(self):
            raise AssertionError("capture consent must precede reading stdin")

    monkeypatch.setattr("sys.stdin", Unreadable())
    assert mod.main(["--agent", "pi"]) == 0
    assert not directory.exists()


@pytest.mark.parametrize("agent", ["claude-code", "codex", "pi"])
@pytest.mark.parametrize("failure", ["missing", "invalid_utf8"])
def test_unreadable_transcript_retains_snapshots_without_exposing_source(
    tmp_path, monkeypatch, delta_cache, capsys, agent, failure
):
    directory = tmp_path / "delivery"
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(directory))
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "http://127.0.0.1:9")
    target = tmp_path / "source.py"
    target.write_text("before\n")
    _snapshot("sess-1", "toolu-1", target, old_string="before", new_string="after")
    before = {path.name: path.read_bytes() for path in delta_cache.rglob("*.json")}
    assert before
    transcript = tmp_path / "private-transcript-source.jsonl"
    if failure == "invalid_utf8":
        transcript.write_bytes(b"private-source-text\xff\n")
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})
        ),
    )
    capsys.readouterr()
    assert mod.main(["--agent", agent]) == 0
    assert {
        path.name: path.read_bytes() for path in delta_cache.rglob("*.json")
    } == before
    assert not directory.exists()
    diagnostic = capsys.readouterr().err
    assert "transcript_unreadable" in diagnostic
    assert str(transcript) not in diagnostic
    assert "private-source-text" not in diagnostic
    assert "Traceback" not in diagnostic


@pytest.mark.parametrize("content", ["", '{"type":"system","text":"no edit"}\n'])
def test_readable_transcript_without_edits_clears_snapshots(
    tmp_path, monkeypatch, delta_cache, content
):
    directory = tmp_path / "delivery"
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(directory))
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "http://127.0.0.1:9")
    target = tmp_path / "source.py"
    target.write_text("before\n")
    _snapshot("sess-1", "toolu-1", target, old_string="before", new_string="after")
    assert list(delta_cache.rglob("*.json"))
    transcript = tmp_path / "readable-transcript.jsonl"
    transcript.write_text(content)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})
        ),
    )
    assert mod.main(["--agent", "claude-code"]) == 0
    assert not list(delta_cache.rglob("*.json"))
    assert not directory.exists()


def _assistant_multiedit(tool_use_id, file_path, edits, *, ts=None):
    return {
        "type": "assistant",
        "timestamp": ts or "2026-07-24T01:00:00.000Z",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "MultiEdit",
                    "input": {"file_path": file_path, "edits": edits},
                }
            ]
        },
    }


def _assistant_notebook_edit(
    tool_use_id,
    notebook_path,
    *,
    new_source="",
    cell_id=None,
    edit_mode="replace",
    ts=None,
):
    tool_input = {
        "notebook_path": notebook_path,
        "new_source": new_source,
        "edit_mode": edit_mode,
    }
    if cell_id is not None:
        tool_input["cell_id"] = cell_id
    return {
        "type": "assistant",
        "timestamp": ts or "2026-07-24T01:00:00.000Z",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "NotebookEdit",
                    "input": tool_input,
                }
            ]
        },
    }


def _notebook(cells: list[dict]) -> str:
    return json.dumps({"nbformat": 4, "nbformat_minor": 5, "cells": cells})


def test_multiedit_without_snapshot_invalidates_file_counts(
    tmp_path: Path,
) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    target.write_text("A\nb\n", encoding="utf-8")
    _snapshot("sess-1", "toolu-edit", target, old_string="b", new_string="B")
    _land("sess-1", "toolu-edit", target, "A\nB\n")
    target.write_text("A\nB\nhand\n", encoding="utf-8")

    entries = [
        _assistant_multiedit(
            "toolu-multi",
            str(target),
            [{"old_string": "a", "new_string": "A"}],
        ),
        _tool_result("toolu-multi"),
        _assistant_edit(
            "toolu-edit",
            str(target),
            "B",
            ts="2026-07-24T01:00:02.000Z",
        ),
        _tool_result("toolu-edit"),
    ]
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    by_id = {p["tool_use_id"]: p for p in pairs}
    assert "external_lines_added" not in by_id["toolu-edit"]
    assert "external_lines_added" not in by_id["toolu-multi"]


def test_edit_without_snapshot_still_holes_multiedit_counts(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    _snapshot(
        "sess-1",
        "toolu-multi",
        target,
        tool_name="MultiEdit",
        edits=[{"old_string": "a", "new_string": "A"}],
    )
    _land("sess-1", "toolu-multi", target, "A\nb\n")
    target.write_text("A\nB\n", encoding="utf-8")

    entries = [
        _assistant_multiedit(
            "toolu-multi",
            str(target),
            [{"old_string": "a", "new_string": "A"}],
        ),
        _tool_result("toolu-multi"),
        _assistant_edit(
            "toolu-edit",
            str(target),
            "B",
            ts="2026-07-24T01:00:02.000Z",
        ),
        _tool_result("toolu-edit"),
    ]
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert len(pairs) == 2
    for pair in pairs:
        assert "external_lines_added" not in pair, pair["tool_use_id"]


def test_notebook_edit_never_holes_file_edit_counts(tmp_path: Path) -> None:
    py = tmp_path / "app.py"
    nb = tmp_path / "nb.ipynb"
    py.write_text("a\n", encoding="utf-8")
    nb.write_text(
        _notebook(
            [{"id": "c1", "cell_type": "code", "source": ["x = 1\n"], "metadata": {}}]
        ),
        encoding="utf-8",
    )
    _snapshot("sess-1", "toolu-edit", py, old_string="a", new_string="A")
    _land("sess-1", "toolu-edit", py, "A\n")
    py.write_text("A\nhand\n", encoding="utf-8")

    entries = [
        _assistant_edit("toolu-edit", str(py), "A"),
        _tool_result("toolu-edit"),
        _assistant_notebook_edit(
            "toolu-nb",
            str(nb),
            new_source="x = 2\n",
            cell_id="c1",
            ts="2026-07-24T01:00:02.000Z",
        ),
        _tool_result("toolu-nb"),
    ]
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    by_tool = {p["tool_name"]: p for p in pairs}
    assert (
        by_tool["Edit"]["external_lines_added"],
        by_tool["Edit"]["external_lines_removed"],
    ) == (1, 0)
    assert "external_lines_added" not in by_tool["NotebookEdit"]


def test_multiedit_emits_one_pair_per_part(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    entries = [
        _assistant_multiedit(
            "toolu-m",
            str(target),
            [
                {"old_string": "alpha", "new_string": "ALPHA"},
                {"old_string": "beta", "new_string": "BETA"},
            ],
        ),
        _tool_result("toolu-m"),
    ]
    pairs = mod.build_pairs(entries, agent="claude-code")
    assert [p["tool_use_id"] for p in pairs] == ["toolu-m", "toolu-m"]
    assert [p["edit_part_index"] for p in pairs] == [0, 1]
    assert [p["applied_text"] for p in pairs] == ["ALPHA", "BETA"]
    assert all(p["observed_file_text"] == "alpha\nbeta\n" for p in pairs)


def test_multiedit_skips_empty_edits_list(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("x", encoding="utf-8")
    entries = [
        _assistant_multiedit("toolu-empty", str(target), []),
        _tool_result("toolu-empty"),
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []


def test_multiedit_skips_malformed_parts_keeps_valid(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("kept", encoding="utf-8")
    entries = [
        _assistant_multiedit(
            "toolu-partial",
            str(target),
            [
                {"old_string": "a", "new_string": "A"},
                "not-a-dict",
                {"old_string": "b"},
                {"old_string": "c", "new_string": "C"},
                {"old_string": "d", "new_string": ""},
            ],
        ),
        _tool_result("toolu-partial"),
    ]
    pairs = mod.build_pairs(entries, agent="claude-code")
    assert [p["edit_part_index"] for p in pairs] == [0, 3, 4]
    assert [p["applied_text"] for p in pairs] == ["A", "C", ""]
    assert all(p["tool_use_id"] == "toolu-partial" for p in pairs)


def test_multiedit_failed_call_emits_nothing(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("x", encoding="utf-8")
    entries = [
        _assistant_multiedit(
            "toolu-fail",
            str(target),
            [{"old_string": "x", "new_string": "y"}],
        ),
        _tool_result("toolu-fail", is_error=True),
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []
    assert mod.extract_rejected_edits(entries) == []


def test_refused_multiedit_keeps_each_part(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    entries = [
        _assistant_multiedit(
            "toolu-rej",
            str(target),
            [
                {"old_string": "a", "new_string": "A"},
                {"old_string": "b", "new_string": "B"},
            ],
        ),
        {
            "type": "user",
            "timestamp": "2026-07-24T01:00:01.000Z",
            "toolUseResult": "User rejected tool use",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu-rej",
                        "is_error": True,
                        "content": (
                            "The user doesn't want to proceed with this tool use."
                        ),
                    }
                ]
            },
        },
    ]
    parts = mod.extract_rejected_edits(entries)
    assert [
        (p["tool_use_id"], p["edit_part_index"], p["removed_text"], p["proposed"])
        for p in parts
    ] == [("toolu-rej", 0, "a", "A"), ("toolu-rej", 1, "b", "B")]


def test_notebook_edit_pairs_cell_source(tmp_path: Path) -> None:
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(
        _notebook(
            [
                {
                    "id": "cell-a",
                    "cell_type": "code",
                    "source": ["print('final')\n"],
                }
            ]
        ),
        encoding="utf-8",
    )
    entries = [
        _assistant_notebook_edit(
            "toolu-nb",
            str(notebook),
            new_source="print('applied')\n",
            cell_id="cell-a",
        ),
        _tool_result("toolu-nb"),
    ]
    [pair] = mod.build_pairs(entries, agent="claude-code")
    assert pair["tool_use_id"] == "toolu-nb"
    assert pair["tool_name"] == "NotebookEdit"
    assert pair["applied_text"] == "print('applied')\n"
    assert pair["observed_file_text"] == "print('final')\n"
    assert "external_lines_added" not in pair
    assert "edit_part_index" not in pair


def test_notebook_edit_missing_cell_observes_empty(tmp_path: Path) -> None:
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(_notebook([]), encoding="utf-8")
    entries = [
        _assistant_notebook_edit(
            "toolu-gone",
            str(notebook),
            new_source="x = 1\n",
            cell_id="missing",
        ),
        _tool_result("toolu-gone"),
    ]
    [pair] = mod.build_pairs(entries, agent="claude-code")
    assert pair["observed_file_text"] == ""


def test_notebook_edit_invalid_cell_id_skipped(tmp_path: Path) -> None:
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(
        _notebook([{"id": "cell-a", "cell_type": "code", "source": ["ok"]}]),
        encoding="utf-8",
    )
    entries = [
        _assistant_notebook_edit(
            "toolu-bad",
            str(notebook),
            new_source="x",
            cell_id="",
            edit_mode="replace",
        ),
        _tool_result("toolu-bad"),
        _assistant_notebook_edit(
            "toolu-none",
            str(notebook),
            new_source="x",
            cell_id=None,
            edit_mode="replace",
        ),
        _tool_result("toolu-none"),
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []


def test_notebook_edit_delete_emits_no_observation(tmp_path: Path) -> None:
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(
        _notebook([{"id": "cell-a", "cell_type": "code", "source": ["still here"]}]),
        encoding="utf-8",
    )
    entries = [
        _assistant_notebook_edit(
            "toolu-del",
            str(notebook),
            new_source="ignored",
            cell_id="cell-a",
            edit_mode="delete",
        ),
        _tool_result("toolu-del"),
    ]
    assert mod.build_pairs(entries, agent="claude-code") == []
    assert mod.extract_edits(entries) == []


def test_notebook_edit_delete_refusal_emits_rejected_edit(tmp_path: Path) -> None:
    notebook = tmp_path / "nb.ipynb"
    entries = [
        _assistant_notebook_edit(
            "toolu-del-rej",
            str(notebook),
            new_source="",
            cell_id="cell-a",
            edit_mode="delete",
        ),
        {
            "type": "user",
            "timestamp": "2026-07-24T01:00:01.000Z",
            "toolUseResult": "User rejected tool use",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu-del-rej",
                        "is_error": True,
                        "content": (
                            "The user doesn't want to proceed with this tool use."
                        ),
                    }
                ]
            },
        },
    ]
    [rejected] = mod.extract_rejected_edits(entries)
    assert rejected["tool_use_id"] == "toolu-del-rej"
    assert rejected["file_path"] == str(notebook)
    assert rejected["proposed"] == ""
    assert rejected["tool_name"] == "NotebookEdit"


def test_notebook_edit_insert_requires_unique_cell_match(tmp_path: Path) -> None:
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(
        _notebook(
            [
                {"id": "c1", "cell_type": "code", "source": ["unique()\n"]},
                {"id": "c2", "cell_type": "code", "source": ["dup()\n"]},
                {"id": "c3", "cell_type": "code", "source": ["dup()\n"]},
            ]
        ),
        encoding="utf-8",
    )
    unique = [
        _assistant_notebook_edit(
            "toolu-ins",
            str(notebook),
            new_source="unique()\n",
            edit_mode="insert",
        ),
        _tool_result("toolu-ins"),
    ]
    [pair] = mod.build_pairs(unique, agent="claude-code")
    assert pair["observed_file_text"] == "unique()\n"

    ambiguous = [
        _assistant_notebook_edit(
            "toolu-amb",
            str(notebook),
            new_source="dup()\n",
            edit_mode="insert",
        ),
        _tool_result("toolu-amb"),
    ]
    assert mod.build_pairs(ambiguous, agent="claude-code") == []


def test_multiedit_payload_ships_edit_part_index(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\nb\n", encoding="utf-8")
    entries = [
        _assistant_multiedit(
            "toolu-wire",
            str(target),
            [
                {"old_string": "a", "new_string": "A"},
                {"old_string": "b", "new_string": "B"},
            ],
        ),
        _tool_result("toolu-wire"),
    ]
    pairs = mod.build_pairs(entries, agent="claude-code")
    payload = mod.build_payload("sess-wire", pairs, agent="claude-code")
    events = payload["events"]
    assert len(events) == 2
    for index, event in enumerate(events):
        assert event["call_ref_id"] == "toolu-wire"
        assert event["edit_part_index"] == index


def test_nanos_and_iso_round_trip_preserves_exact_microseconds() -> None:
    for microsecond in (0, 1, 2, 6, 7, 123456, 999999):
        iso = f"2026-09-12T12:00:00.{microsecond:06d}+00:00"
        nanos = mod._nanos(iso)
        assert nanos is not None
        expected = "2026-09-12T12:00:00+00:00" if microsecond == 0 else iso
        assert mod._iso_from_ns(nanos) == expected


def test_claude_one_shot_iterator_supplies_all_three_event_types():
    entries = _retry_fixture()
    edits, rejected, links = mod._parse_claude_transcript(
        iter(entries), entries[0]["sessionId"]
    )
    assert [e["tool_use_id"] for e in edits] == [links[0]["accepted_call_id"]]
    assert [e["tool_use_id"] for e in rejected] == [links[0]["rejected_call_id"]]
    assert len(links) == 1
    entries[-1].pop("timestamp")
    assert mod.extract_retry_linkages(reversed(entries)) == links


def test_claude_correction_must_precede_retry():
    entries = _retry_fixture()
    entries[2]["timestamp"] = entries[3]["timestamp"]
    assert mod.extract_retry_linkages(entries) == []


@pytest.mark.parametrize("same_time", [False, True])
def test_retry_excludes_later_or_simultaneous_failure_in_any_order(same_time):
    entries = _retry_fixture()
    failure = _retry_fixture()[-1]
    if not same_time:
        failure["timestamp"] = "2026-08-14T04:47:37.250Z"
    failure["message"]["content"][0]["is_error"] = True
    for order in ([failure, *entries], [*entries, failure]):
        edits, refused, links = mod._parse_claude_transcript(
            iter(order), entries[0]["sessionId"]
        )
        assert not edits and not links
        assert [call["tool_use_id"] for call in refused] == ["toolu_rejected"]


def test_same_message_retries_follow_block_order_instead_of_tool_id():
    entries = _retry_fixture()
    call, result = _retry_fixture()[-2:]
    second = call["message"]["content"][0]
    second["id"] = "aaa"
    success = result["message"]["content"][0]
    success["tool_use_id"] = "aaa"
    entries[3]["message"]["content"].append(second)
    entries[4]["message"]["content"].append(success)
    for order in (iter(entries), reversed(entries)):
        [link] = mod.extract_retry_linkages(order)
        assert link["accepted_call_id"] == "toolu_accepted"


def _claude_deletion(call_id, path, old, lines, *, hunks=None, **result):
    call = _assistant_edit(call_id, str(path), "")
    call["message"]["content"][0]["input"]["old_string"] = old
    applied = _tool_result(call_id)
    applied["toolUseResult"] = {
        "structuredPatch": hunks or [{"lines": lines}],
        **result,
    }
    return [call, applied]


def _stored_edits(entries, agent="claude-code"):
    """Send one extraction through the API's own validation."""
    edits, rejected, _ = mod._parse_claude_transcript(entries, None)
    pairs = (
        mod._pair_edits(edits, None)
        if agent == "claude-code"
        else mod.build_pairs(entries, agent=agent)
    )
    payload = mod.build_payload("sess-1", pairs, agent=agent, rejected=rejected)
    result = validate_native_events(payload["events"], org_id="acme")
    assert not result.skips
    return result, mod._unknown_evidence(payload["events"])


def test_claude_deletion_ships_context_that_the_patch_proves(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\nc\n", encoding="utf-8")
    # The tool also removed the line break after the named text.
    entries = _claude_deletion("toolu-1", target, "b", [" a", "-b", " c"])
    result, unknown = _stored_edits(entries)
    [edit] = result.edit_observations
    assert (edit.operation, edit.removed_text) == ("delete", "b\n")
    assert (edit.context_before, edit.context_after) == ("a\n", "c")
    assert edit.context_coverage == "partial"
    assert edit.applied_text == ""
    assert unknown["deletion_context"] == 1


@pytest.mark.parametrize(
    "case",
    ["no patch", "two hunks", "repeated span", "other change", "rendered tabs"],
)
def test_unproved_deletion_context_is_counted_unknown(tmp_path: Path, case) -> None:
    target = tmp_path / "app.py"
    target.write_text("\ta\n" if case == "rendered tabs" else "a\n")
    hunks = {
        "no patch": [],
        "two hunks": [{"lines": [" a", "-b"]}, {"lines": ["-b", " c"]}],
        "repeated span": [{"lines": [" a", "-b", "-b", " c"]}],
        "other change": [{"lines": [" a", "-b", "+B2", " c"]}],
        "rendered tabs": [{"lines": ["    a", "-b", " c"]}],
    }[case]
    entries = _claude_deletion("toolu-1", target, "b", [])
    entries[1]["toolUseResult"]["structuredPatch"] = hunks
    result, unknown = _stored_edits(entries)
    [edit] = result.edit_observations
    assert edit.operation == "delete"
    assert edit.removed_text.rstrip("\n") == "b"
    assert (edit.context_before, edit.context_after) == (None, None)
    assert edit.context_coverage == "unknown"
    assert unknown["deletion_context"] == 1


def test_deletion_context_is_bounded_on_both_sides(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("a\n", encoding="utf-8")
    long = "\u00e9" * mod.MAX_CONTEXT_BYTES
    lines = [f" {long}", "-b", f" {long}"]
    result, _ = _stored_edits(_claude_deletion("toolu-1", target, "b", lines))
    [edit] = result.edit_observations
    for side in (edit.context_before, edit.context_after):
        assert 0 < len(side.encode()) <= mod.MAX_CONTEXT_BYTES
    assert edit.context_before.endswith("\u00e9\n")
    assert edit.context_after.startswith("\u00e9")


def test_oversized_removed_text_never_costs_the_observation(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("new", encoding="utf-8")
    call = _assistant_edit("toolu-1", str(target), "new")
    call["message"]["content"][0]["input"]["old_string"] = "x" * (
        mod.MAX_TEXT_BYTES + 1
    )
    result, _ = _stored_edits([call, _tool_result("toolu-1")])
    [edit] = result.edit_observations
    assert edit.removed_text is None
    assert edit.applied_text == "new"


def test_claude_write_is_a_create_only_when_the_result_says_so(tmp_path: Path) -> None:
    target = tmp_path / "new.py"
    target.write_text("x\n", encoding="utf-8")
    created = _tool_result("toolu-1")
    created["toolUseResult"] = {"type": "create", "structuredPatch": []}
    entries = [
        _assistant_edit("toolu-1", str(target), "x\n", name="Write"),
        created,
        _assistant_edit("toolu-2", str(target), "x\n", name="Write"),
        _tool_result("toolu-2"),
    ]
    result, _ = _stored_edits(entries)
    assert [e.operation for e in result.edit_observations] == ["create", "replace"]


def test_refusal_keeps_the_producer_event_id_across_extractions() -> None:
    refusal = {**_reject_result("toolu-1"), "uuid": "entry-1"}
    entries = [_assistant_edit("toolu-1", "/repo/app.py", "new"), refusal]
    first, second = (_stored_edits(entries)[0].rejected_edits for _ in range(2))
    assert [r.source_event_id for r in (*first, *second)] == ["entry-1", "entry-1"]

    # One entry for two results names neither refusal.
    shared = copy.deepcopy(refusal)
    shared["message"]["content"] += _reject_result("toolu-2")["message"]["content"]
    entries = [
        _assistant_edit("toolu-1", "/repo/app.py", "new"),
        _assistant_edit("toolu-2", "/repo/app.py", "new"),
        shared,
    ]
    rejected = _stored_edits(entries)[0].rejected_edits
    assert [r.source_event_id for r in rejected] == [None, None]


def test_observation_never_borrows_the_edit_event_id(tmp_path: Path) -> None:
    # One ID for two readings would make the second a conflict.
    target = tmp_path / "app.py"
    target.write_text("x", encoding="utf-8")
    applied = {**_tool_result("toolu-1"), "uuid": "entry-1"}
    entries = [_assistant_edit("toolu-1", str(target), "x"), applied]
    [edit] = _stored_edits(entries)[0].edit_observations
    assert edit.source_event_id is None
    assert edit.observed_at is not None


def test_undated_edit_is_counted_not_dated_by_receipt(tmp_path: Path, capsys) -> None:
    target = tmp_path / "app.py"
    target.write_text("x", encoding="utf-8")
    call = _assistant_edit("toolu-1", str(target), "x")
    del call["timestamp"]
    read = _assistant_edit("toolu-2", str(target), "x", name="Read")
    del read["timestamp"]
    assert mod.extract_edits([call, _tool_result("toolu-1"), read]) == []
    assert capsys.readouterr().err.count("reason=event_time_unknown") == 1


def test_pi_deletion_uses_the_recorded_patch(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    target.write_text("1\n3\n", encoding="utf-8")
    result = _pi_tool_result("call-e")
    result["message"]["details"] = {
        "patch": "--- app.py\n+++ app.py\n@@ -1,3 +1,2 @@\n 1\n-2\n 3\n"
    }
    edits = [{"oldText": "2\n", "newText": ""}]
    entries = [
        _pi_header(),
        _pi_tool_call("call-e", "edit", {"path": str(target), "edits": edits}),
        result,
    ]
    [edit] = _stored_edits(entries, agent="pi")[0].edit_observations
    assert (edit.operation, edit.removed_text) == ("delete", "2\n")
    assert (edit.context_before, edit.context_after) == ("1\n", "3")
    assert edit.edit_part_index is None


def test_codex_removal_only_patch_is_a_deletion(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("1\n3\n", encoding="utf-8")
    diff = "@@ -1,3 +1,2 @@\n 1\n-2\n 3\n"
    entries = [
        _codex_session("sess-codex", tmp_path),
        _codex_patch("native", {"app.py": {"type": "update", "unified_diff": diff}}),
    ]
    [edit] = _stored_edits(entries, agent="codex")[0].edit_observations
    assert (edit.operation, edit.removed_text) == ("delete", "2\n")
    assert (edit.context_before, edit.context_after) == ("1\n", "3")


@pytest.mark.parametrize("restored", [False, True])
@pytest.mark.parametrize("ending", ["", "\n"])
def test_deletion_context_proven_by_real_readings(tmp_path, restored, ending):
    target = tmp_path / "app.py"
    original = "a\nb\nc" + ending
    retained = "a\nc" + ending
    target.write_text(original)
    _snapshot("sess-1", "toolu-1", target)
    _land("sess-1", "toolu-1", target, retained)
    if restored:
        target.write_text(original)
    entries = _claude_deletion("toolu-1", target, "b", [" a", "-b", " c"])
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    events = mod.build_payload("sess-1", pairs, agent="claude-code")["events"]
    [item] = validate_native_events(events, org_id="acme").edit_observations
    assert item.context_coverage == "complete"
    assert (item.context_before, item.removed_text, item.context_after) == (
        "a\n",
        "b\n",
        "c" + ending,
    )
    assert item.observed_file_text == (original if restored else retained)
    assert mod._unknown_evidence(events)["deletion_context"] == 0


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("extra\na\nb\nc\n", "a\nc\n"),
        ("a\nb\nc\n", "a\nc\nextra\n"),
        ("a\nb\nc", "a\nc\n"),
    ],
)
def test_patch_needs_both_file_digests_for_complete_context(tmp_path, before, after):
    target = tmp_path / "app.py"
    target.write_text(before)
    _snapshot("sess-1", "toolu-1", target)
    _land("sess-1", "toolu-1", target, after)
    entries = _claude_deletion("toolu-1", target, "b", [" a", "-b", " c"])
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert pair["context_coverage"] == "partial"


@pytest.mark.parametrize("version", [None, 2])
def test_simulated_post_is_never_a_reading(tmp_path, delta_cache, version):
    target = tmp_path / "app.py"
    target.write_text("real\n")
    cached = _snap("toolu-1", 1, "old\n", "predicted\n", str(target))
    del cached["post_ts"]
    if version:
        cached["version"] = version
    directory = delta_cache / "sediment" / "deltas" / "sess-1"
    directory.mkdir(parents=True)
    (directory / "toolu-1.json").write_text(json.dumps(cached))
    entries = [_assistant_edit("toolu-1", str(target), "real"), _tool_result("toolu-1")]
    [pair] = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert "external_lines_added" not in pair
    assert "external_lines_removed" not in pair


def test_empty_write_needs_an_existing_file(tmp_path, capsys):
    target = tmp_path / "empty"
    entries = [
        _assistant_edit("w", str(target), "", name="Write"),
        dict(_tool_result("w"), toolUseResult={"type": "create"}),
    ]
    target.touch()
    [item] = _stored_edits(entries)[0].edit_observations
    assert (item.operation, item.applied_text, item.observed_file_text) == (
        "create",
        "",
        "",
    )
    target.unlink()
    assert not mod.build_pairs(entries, agent="claude-code")
    assert capsys.readouterr().err.count("reason=empty_write_file_missing") == 1


def test_later_result_owns_patch_and_refusal_identity_in_both_orders(tmp_path):
    target = tmp_path / "app.py"
    target.write_text("a\nc\n")
    call, success = _claude_deletion("c", target, "b", [" a", "-b", " c"])
    failure = dict(
        _tool_result("c", is_error=True),
        uuid="failed",
        timestamp="2026-07-24T01:00:00.500Z",
    )
    refusal = dict(_reject_result("c"), uuid="declined")
    for first, last in ((failure, success), (success, failure)):
        [item] = _stored_edits([call, first, last])[0].edit_observations
        assert (item.removed_text, item.context_coverage) == ("b\n", "partial")
    for first, last in ((failure, refusal), (refusal, failure)):
        [denied] = _stored_edits([call, first, last])[0].rejected_edits
        assert denied.source_event_id == "declined"


def test_result_ties_decline_conflicting_evidence_in_both_orders(tmp_path):
    call, success = _claude_deletion("c", tmp_path / "app.py", "b", [" a", "-b", " c"])
    refusal = dict(_reject_result("c"), uuid="one")
    for a, b in ((success, _tool_result("c")), (refusal, dict(refusal, uuid="two"))):
        for entries in ([call, a, b], [call, b, a]):
            assert mod._parse_claude_transcript(entries, None) == ([], [], [])
    [same] = mod.extract_rejected_edits([call, refusal, refusal])
    assert same["source_event_id"] == "one"


@pytest.mark.parametrize("count", [4999, 5000, 5001])
def test_refused_multiedit_respects_event_limit(count):
    from sediment_capture import MAX_EVENTS_PER_BATCH, NativeEventBatch

    assert mod.MAX_EVENTS_PER_BATCH == MAX_EVENTS_PER_BATCH
    call = _assistant_multiedit(
        "m", "file.py", [{"old_string": "a", "new_string": "b"}] * count
    )
    rejected = mod.extract_rejected_edits([call, _reject_result("m")])
    payload = mod.build_payload("session", [], agent="claude-code", rejected=rejected)
    batches, skipped = mod._prepare_requests("http://127.0.0.1:9", payload)
    assert not skipped
    assert [size for _, size in batches] == ([count] if count <= 5000 else [5000, 1])
    for request, size in batches:
        assert len(NativeEventBatch.model_validate_json(request.body).events) == size
    assert [
        event["edit_part_index"]
        for request, _ in batches
        for event in json.loads(request.body)["events"]
    ] == list(range(count))


def test_buffered_packing_accounts_for_expanded_credentials(tmp_path, monkeypatch):
    from sediment_cli import delivery

    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("SEDIMENT_DELIVERY_REDACT", "1")
    events = [
        {
            "kind": "rejected_edit",
            "proposed": "api_key=abcdefgh12345678",
            "edit_part_index": i,
        }
        for i in range(2)
    ]
    payload = {"schema_version": 1, "events": events}
    monkeypatch.setattr(delivery, "MAX_ENTRY_BYTES", len(json.dumps(payload).encode()))
    batches, skipped = mod._prepare_requests("http://127.0.0.1:9", payload)
    assert not skipped and [count for _, count in batches] == [1, 1]
    for request, _ in batches:
        assert b"abcdefgh12345678" not in request.body
        assert delivery._redact_body(request.body) == request.body
        assert delivery.deliver(request).status == "queued"


@pytest.mark.parametrize("failed_at", [2000, 3000])
def test_pi_superseded_or_tied_success_cannot_prove_application(tmp_path, failed_at):
    target = tmp_path / "file"
    target.write_text("kept")
    call = _pi_tool_call(
        "w", "write", {"path": str(target), "content": "kept"}, ts_ms=1000
    )
    ok = _pi_tool_result("w", ts_ms=2000)
    failed = _pi_tool_result("w", is_error=True, ts_ms=failed_at)
    for results in ([ok, failed], [failed, ok]):
        assert not mod.build_pairs([_pi_header(), call, *results], agent="pi")
        later = _pi_tool_result("w", ts_ms=4000)
        assert (
            len(mod.build_pairs([_pi_header(), call, *results, later], agent="pi")) == 1
        )


@pytest.mark.parametrize("agent", ["pi", "claude-code"])
def test_reading_counts_dropped_trailing_part(tmp_path, monkeypatch, capsys, agent):
    target = tmp_path / "file"
    target.write_text("first")
    texts = ["first", "x" * (mod.MAX_TEXT_BYTES + 1)]
    if agent == "pi":
        args = {"path": str(target), "edits": [{"newText": x} for x in texts]}
        entries = [_pi_header(), _pi_tool_call("m", "edit", args), _pi_tool_result("m")]
    else:
        entries = [
            _assistant_multiedit("m", str(target), [{"new_string": x} for x in texts]),
            _tool_result("m"),
        ]
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(tmp_path / "queue"))
    pairs = mod.build_pairs(entries, agent=agent)
    payload = mod.build_payload("sess-pi", pairs, agent=agent)
    [event] = payload["events"]
    assert event["edit_part_index"] == 0
    assert event["source_event_id"].endswith(":2:present")
    assert mod.build_payload("sess-pi", pairs, agent=agent) == payload
    assert not mod._publish("http://127.0.0.1:9", payload)
    summary, _ = _emission_summary(capsys)
    assert summary["missing_edit_parts"] == 1
    assert summary["outcome"] == "partial"


def test_pi_empty_write_proves_file_presence(tmp_path):
    target = tmp_path / "empty"
    target.touch()
    args = {"path": str(target), "content": ""}
    entries = [_pi_header(), _pi_tool_call("w", "write", args), _pi_tool_result("w")]
    [item] = _stored_edits(entries, agent="pi")[0].edit_observations
    assert item.source_event_id.endswith(":1:present")
    target.unlink()
    assert not mod.build_pairs(entries, agent="pi")


@pytest.mark.parametrize("phase", ["absent", "pre", "both"])
def test_multiedit_windows_use_normalized_paths(tmp_path, delta_cache, phase):
    target = tmp_path / "file"
    alias = f"{tmp_path}/./file"
    target.write_text("a\nb\n")
    _snapshot("sess-1", "one", target)
    _land("sess-1", "one", target, "A\nb\n")
    if phase != "absent":
        _snapshot("sess-1", "two", alias, tool_name="MultiEdit")
    target.write_text("A\nB\n")
    if phase == "both":
        _snapshot("sess-1", "two", alias, tool_name="MultiEdit", phase="PostToolUse")
    target.write_text("A\nB\nextra\n")
    entries = [
        _assistant_edit("one", str(target), "A"),
        _tool_result("one"),
        _assistant_multiedit("two", alias, [{"old_string": "b", "new_string": "B"}]),
        _tool_result("two"),
    ]
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    assert len(pairs) == 2
    if phase == "both":
        assert [
            (p["external_lines_added"], p["external_lines_removed"]) for p in pairs
        ] == [(0, 0), (1, 0)]
    else:
        assert all("external_lines_added" not in p for p in pairs)


@pytest.mark.parametrize("field", ["applied_text", "observed_file_text"])
def test_text_that_redaction_makes_too_long_is_counted_not_replaced(
    tmp_path, monkeypatch, field
):
    # A bare marker would score a kept edit as deleted.
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("SEDIMENT_DELIVERY_REDACT", "1")
    target = tmp_path / "app.py"
    target.write_text("kept = 1\n")
    entries = [_assistant_edit("c", str(target), "kept = 1"), _tool_result("c")]
    pairs = mod.build_pairs(entries, agent="claude-code")
    suffix = "\napi_key='abcdefgh'\n"
    long = dict(pairs[0], tool_use_id="long")
    long[field] = "x" * (mod.MAX_TEXT_BYTES - len(suffix)) + suffix
    payload = mod.build_payload("s", [*pairs, long], agent="claude-code")
    [(request, count)], oversized = mod._prepare_requests("http://127.0.0.1:9", payload)
    assert (count, oversized) == (1, 1)
    [event] = json.loads(request.body)["events"]
    assert event["call_ref_id"] == "c"
    # A sender that doesn't pack events leaves the skip to the API.
    body = json.dumps(dict(payload, events=payload["events"][1:])).encode()
    clean = json.loads(mod.delivery._redact_body(body))["events"]
    assert validate_native_events(clean, org_id="a").skips == {"oversized_text": 1}


@pytest.mark.parametrize(
    ("before", "lines", "after", "removed", "context"),
    [
        ("a\nb\n", [" a", "-b"], "a\n", "b\n", ("a\n", "")),
        ("b\nc\n", ["-b", " c"], "c\n", "b\n", ("", "c\n")),
        ("b\n", ["-b"], "", "b\n", ("", "")),
        ("b", ["-b", "\\ No newline at end of file"], "", "b", ("", "")),
        (
            "a\nb",
            [" a", "-b", "\\ No newline at end of file"],
            "a\n",
            "b",
            ("a\n", ""),
        ),
    ],
)
def test_deletion_at_a_file_edge_has_complete_context(
    tmp_path, before, lines, after, removed, context
):
    target = tmp_path / "app.py"
    target.write_text(before)
    _snapshot("sess-1", "toolu-1", target)
    _land("sess-1", "toolu-1", target, after)
    entries = _claude_deletion("toolu-1", target, "b", lines)
    pairs = mod.build_pairs(entries, "sess-1", agent="claude-code")
    events = mod.build_payload("sess-1", pairs, agent="claude-code")["events"]
    assert "context_located" not in events[0]
    [item] = validate_native_events(events, org_id="acme").edit_observations
    assert (item.context_coverage, item.removed_text) == ("complete", removed)
    assert (item.context_before, item.context_after) == context
    # Without the hooks, the patch still can't prove an edge.
    [patch_only] = _stored_edits(entries)[0].edit_observations
    assert patch_only.context_coverage != "complete"
