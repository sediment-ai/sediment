# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the attribution hook client and zipapp packaging (cli/sediment_cli/attribution.py).

Every test drives the real CLI against real git repos and real HTTP servers
(no mocks), per the repo testing conventions.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from sediment_cli import attribution, capture, client, delivery
from sediment_cli.client import validate_server_url

SEDIMENT = str(Path(sys.executable).with_name("sediment"))
CAPTURE = [sys.executable, "-I", "-m", "sediment_cli.capture"]


@pytest.fixture(autouse=True)
def _hermetic_path(monkeypatch):
    """Pin PATH for every test: the hook installer resolves an installed
    `sediment` executable from PATH at install time, so a developer's real
    ~/.local/bin/sediment would silently flip every hook fixture from the
    zipapp fallback form to the installed form. /usr/bin:/bin keeps git and
    sh available; subprocesses run via absolute sys.executable."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")


@pytest.fixture(autouse=True)
def _isolate_real_state(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolated = tmp_path_factory.mktemp("attribution-home")
    monkeypatch.setenv("HOME", str(isolated))
    monkeypatch.setattr(client, "CONFIG_PATH", isolated / ".sediment/config.json")
    monkeypatch.setenv("SEDIMENT_ATTRIBUTION_LOG", str(isolated / "attribution.log"))
    for name in (
        "SEDIMENT_EVENTS_ENDPOINT",
        "SEDIMENT_INGEST_TOKEN",
        "SEDIMENT_API_BEARER_TOKEN",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "SEDIMENT_DELIVERY_DIR",
    ):
        monkeypatch.delenv(name, raising=False)


def run_cli(
    args: list[str],
    cwd: Path,
    stdin: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "SEDIMENT_ATTRIBUTION_LOG": str(attribution_log(cwd)),
        **(extra_env or {}),
    }
    # Exercise the module fallback without an installed command on PATH.
    command = [SEDIMENT]
    if args[0] in {"install", "doctor", "uninstall"} and "--fleet" not in args:
        command = CAPTURE
    return subprocess.run(
        [*command, *args],
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


class _CursorDecisionCapture(BaseHTTPRequestHandler):
    requests: list[tuple[str, str | None, dict]] = []
    response_status = 200
    response_body = b'{"stored":1,"duplicates":0,"skipped":{}}'

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.requests.append(
            (self.path, self.headers.get("Authorization"), json.loads(body))
        )
        self.send_response(self.response_status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(type(self).response_body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def cursor_decision_endpoint(monkeypatch):
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "cursor-token")
    _CursorDecisionCapture.requests.clear()
    _CursorDecisionCapture.response_status = 200
    _CursorDecisionCapture.response_body = b'{"stored":1,"duplicates":0,"skipped":{}}'
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CursorDecisionCapture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def attribution_log(cwd: Path) -> Path:
    # Keep logs beside the repo. Mark logs successful operations and misses,
    # so a test that `git add -A`s
    # the repo after marking would otherwise sweep this file into a commit
    # -- and a later stamp's write to it then blocks any git checkout as an
    # uncommitted local change to a tracked file.
    return cwd.parent / f"{cwd.name}-attribution-test.log"


def log_entries(repo: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in attribution_log(repo).read_text().strip().splitlines()
    ]


def log_events(repo: Path) -> list[str]:
    return [entry["event"] for entry in log_entries(repo)]


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, f"git {args} failed: {out.stderr}"
    return out.stdout.strip()


def make_repo(
    path: Path,
    *,
    repo_slug: str = "acme/widget",
    repository_id: str | None = "101",
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "t@local")
    git(path, "config", "user.name", "t")
    if repo_slug:
        git(path, "config", "sediment.repo", repo_slug)
    if repository_id is not None:
        git(path, "config", "sediment.repositoryProvider", "github")
        git(path, "config", "sediment.repositoryHost", "github.com")
        git(path, "config", "sediment.repositoryId", repository_id)
    (path / "a.py").write_text("x = 1\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return path


def mark(
    repo: Path,
    tool: str = "claude-code",
    session: str = "sess-1",
    extra_env: dict[str, str] | None = None,
) -> None:
    payload = json.dumps({"session_id": session, "cwd": str(repo)})
    result = run_cli(
        ["mark", "--tool", tool], cwd=repo, stdin=payload, extra_env=extra_env
    )
    assert result.returncode == 0


def git_dir(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--absolute-git-dir"))


def hooks_dir(repo: Path) -> Path:
    return git_dir(repo) / "hooks"


def marker_file(repo: Path) -> Path:
    return git_dir(repo) / "sediment-sessions"


def test_mark_writes_and_dedupes(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    mark(repo)
    mark(repo)  # same session — must dedupe
    mark(repo, tool="codex", session="sess-2")
    lines = marker_file(repo).read_text().strip().splitlines()
    assert len(lines) == 2
    entries = [json.loads(line) for line in lines]
    assert {(e["tool"], e["session_id"]) for e in entries} == {
        ("claude-code", "sess-1"),
        ("codex", "sess-2"),
    }


def test_mark_uses_thread_id_fallback(tmp_path: Path) -> None:
    # Codex payloads may carry thread_id instead of session_id.
    repo = make_repo(tmp_path / "r")
    payload = json.dumps({"thread_id": "th-9", "cwd": str(repo)})
    assert run_cli(["mark", "--tool", "codex"], cwd=repo, stdin=payload).returncode == 0
    [entry] = [json.loads(line) for line in marker_file(repo).read_text().splitlines()]
    assert entry["session_id"] == "th-9"


def test_mark_outside_worktree_is_noop(tmp_path: Path) -> None:
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    payload = json.dumps({"session_id": "s", "cwd": str(outside)})
    result = run_cli(["mark", "--tool", "claude-code"], cwd=outside, stdin=payload)
    assert result.returncode == 0
    assert not list(outside.rglob("sediment-sessions"))


def test_mark_malformed_stdin_exits_zero(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    for bad in ("", "not json", '["list"]', '{"cwd": 3}'):
        assert run_cli(["mark", "--tool", "codex"], cwd=repo, stdin=bad).returncode == 0
    assert not marker_file(repo).exists()


def _cursor_payload(repo: Path, **overrides: object) -> dict:
    payload = {
        "conversation_id": "cursor-session-1",
        "generation_id": "cursor-generation-1",
        "hook_event_name": "postToolUse",
        "tool_name": "Write",
        "tool_use_id": "cursor-call-1",
        "cwd": str(repo),
        "tool_input": {"path": str(repo / "private.py"), "content": "secret"},
        "tool_output": '{"result":"private output"}',
        "model": "private-model",
        "transcript_path": "/private/transcript.jsonl",
        "user_email": "private@example.com",
    }
    payload.update(overrides)
    return payload


def _otlp_string_attributes(record: dict) -> dict[str, object]:
    values: dict[str, object] = {}
    for attribute in record["attributes"]:
        value = attribute["value"]
        values[attribute["key"]] = next(iter(value.values()))
    return values


def _native_cursor_payload(repo: Path) -> dict:
    fixture = Path(__file__).parent / "fixtures/cursor/post-tool-use-3.18.25.json"
    return json.loads(fixture.read_text().replace("/fixture/repository", str(repo)))


@pytest.mark.parametrize("include_tool_input", [False, True])
def test_cursor_native_workspace_write_reaches_commit_observation(
    tmp_path: Path, cursor_decision_endpoint: str, include_tool_input: bool
) -> None:
    repo = make_repo(tmp_path / "edited")
    unrelated = make_repo(tmp_path / "hook-working-directory")
    payload = _native_cursor_payload(repo)
    (repo / "cursor_native.py").write_text(payload["tool_input"]["contents"])
    if not include_tool_input:
        del payload["tool_input"]
    assert (
        run_cli(["install", str(repo), "--no-agents", "--no-env"], cwd=repo).returncode
        == 0
    )

    result = run_cli(["cursor-hook"], cwd=unrelated, stdin=json.dumps(payload))

    assert result.returncode == 0, result.stderr
    assert marker_file(repo).exists(), result.stderr
    assert not marker_file(unrelated).exists()
    git(repo, "add", "cursor_native.py")
    commit = subprocess.run(
        ["git", "commit", "-qm", "write from Cursor"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
            "SEDIMENT_INGEST_TOKEN": "cursor-token",
        },
    )
    assert commit.returncode == 0, commit.stderr
    head = git(repo, "rev-parse", "HEAD")
    [(_path, _auth, body)] = _CursorDecisionCapture.requests
    assert body == {
        "schema_version": 1,
        "events": [
            {
                "kind": "session_commit_observation",
                "repo": "acme/widget",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": "101",
                "commit_sha": head,
                "session_id": payload["conversation_id"],
            }
        ],
    }


@pytest.mark.parametrize("reverse_roots", [False, True])
def test_cursor_absolute_write_selects_nested_repository(
    tmp_path: Path, cursor_decision_endpoint: str, reverse_roots: bool
) -> None:
    outer = make_repo(tmp_path / "outer")
    nested = make_repo(outer / "nested")
    other = make_repo(tmp_path / "other")
    payload = _native_cursor_payload(nested)
    payload["cwd"] = str(outer)
    payload["workspace_roots"] = [str(outer), str(other)]
    if reverse_roots:
        payload["workspace_roots"].reverse()
    (nested / "cursor_native.py").write_text(payload["tool_input"]["contents"])
    assert (
        run_cli(
            ["install", str(nested), "--no-agents", "--no-env"], cwd=nested
        ).returncode
        == 0
    )

    result = run_cli(["cursor-hook"], cwd=other, stdin=json.dumps(payload))

    assert result.returncode == 0, result.stderr
    assert marker_file(nested).exists(), result.stderr
    assert not marker_file(outer).exists()
    assert not marker_file(other).exists()
    git(nested, "add", "cursor_native.py")
    commit = subprocess.run(
        ["git", "commit", "-qm", "write in nested repository"],
        cwd=nested,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
            "SEDIMENT_INGEST_TOKEN": "cursor-token",
        },
    )
    assert commit.returncode == 0, commit.stderr
    head = git(nested, "rev-parse", "HEAD")
    [(_path, _auth, body)] = _CursorDecisionCapture.requests
    assert body["events"][0]["session_id"] == payload["conversation_id"]
    assert body["events"][0]["commit_sha"] == head


@pytest.mark.parametrize("event", ["postToolUse", "postToolUseFailure"])
def test_cursor_relative_write_resolves_within_one_workspace(
    tmp_path: Path, event: str
) -> None:
    workspace = tmp_path / "workspace"
    repo = make_repo(workspace / "nested")
    payload = _native_cursor_payload(repo)
    payload["workspace_roots"] = [str(workspace)]
    payload["tool_input"]["path"] = "nested/cursor_native.py"
    payload["hook_event_name"] = event

    result = run_cli(["cursor-hook"], cwd=tmp_path, stdin=json.dumps(payload))

    assert result.returncode == 0, result.stderr
    assert marker_file(repo).exists(), result.stderr


@pytest.mark.parametrize("relative_path", [None, "cursor_native.py"])
def test_cursor_ambiguous_roots_skip_mark_but_keep_decision(
    tmp_path: Path, cursor_decision_endpoint: str, relative_path: str | None
) -> None:
    first = make_repo(tmp_path / "first")
    second = make_repo(tmp_path / "second")
    payload = _native_cursor_payload(first)
    payload["workspace_roots"] = [str(first), str(second)]
    if relative_path is None:
        del payload["tool_input"]
    else:
        payload["tool_input"]["path"] = relative_path
        # An existing same-named file doesn't establish which root the tool used.
        (first / relative_path).write_text("unrelated prior file\n")

    result = run_cli(
        ["cursor-hook"],
        cwd=first,
        stdin=json.dumps(payload),
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )

    assert result.returncode == 0, result.stderr
    assert not marker_file(first).exists()
    assert not marker_file(second).exists()
    assert "ambiguous repository directory; Attribution mark skipped" in result.stderr
    assert len(_CursorDecisionCapture.requests) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"workspace_roots": "not-an-array"},
        {"workspace_roots": ["relative/path"]},
        {"workspace_roots": [None]},
        {"workspace_roots": ["/fixture/repository", 17]},
        {"workspace_roots": ["/fixture/repository", "/missing-directory"]},
        {"cwd": "relative/path"},
        {"tool_input": {"path": 17}},
        {"tool_input": {"path": "/missing-directory/file.py"}},
        {"tool_input": {"path": "\u0000"}},
        {"tool_input": {"path": "/fixture/repository"}},
    ],
)
def test_cursor_invalid_repository_paths_skip_mark_with_diagnostic(
    tmp_path: Path, cursor_decision_endpoint: str, overrides: dict
) -> None:
    repo = make_repo(tmp_path / "repository")
    payload = _native_cursor_payload(repo)
    del payload["tool_input"]
    payload.update(
        json.loads(json.dumps(overrides).replace("/fixture/repository", str(repo)))
    )

    result = run_cli(
        ["cursor-hook"],
        cwd=repo,
        stdin=json.dumps(payload),
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )

    assert result.returncode == 0, result.stderr
    assert not marker_file(repo).exists()
    assert "repository directory; Attribution mark skipped" in result.stderr
    assert len(_CursorDecisionCapture.requests) == 1
    assert str(repo) not in result.stderr


def test_cursor_successful_write_marks_and_emits_implicit_accept(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    payload = _cursor_payload(repo)

    result = run_cli(
        ["cursor-hook"],
        cwd=repo,
        stdin=json.dumps(payload),
        extra_env={
            "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
            "SEDIMENT_INGEST_TOKEN": "cursor-token",
            "OTEL_RESOURCE_ATTRIBUTES": "team=design,user.id=cursor-user",
        },
    )

    assert result.returncode == 0, result.stderr
    [marker] = [json.loads(line) for line in marker_file(repo).read_text().splitlines()]
    assert (marker["tool"], marker["session_id"]) == (
        "cursor",
        "cursor-session-1",
    )
    [(path, authorization, body)] = _CursorDecisionCapture.requests
    assert path == "/v1/events"
    assert authorization == "Bearer cursor-token"
    assert body["schema_version"] == 1
    [event] = body["events"]
    assert event == {
        "kind": "developer_decision",
        "agent_harness": "cursor",
        "session_id": "cursor-session-1",
        "user_id": "cursor-user",
        "call_ref_kind": "tool_call",
        "call_ref_id": "cursor-call-1",
        "tool_name": "Write",
        "verdict_kind": "implicit_apply",
        "interaction_mode": "agent",
    }
    serialized = json.dumps(body)
    for private_value in (
        "secret",
        "private output",
        "private-model",
        "/private/transcript.jsonl",
        "private@example.com",
        "private.py",
    ):
        assert private_value not in serialized


@pytest.mark.parametrize("event", ["postToolUseFailure", "afterTabFileEdit"])
def test_cursor_failure_and_tab_mark_without_decision(
    tmp_path: Path, cursor_decision_endpoint: str, event: str
) -> None:
    repo = make_repo(tmp_path / event)
    overrides: dict[str, object] = {
        "hook_event_name": event,
        "conversation_id": f"cursor-{event}",
    }
    if event == "afterTabFileEdit":
        overrides.update(
            cwd=None,
            file_path=str(repo / "tab.py"),
            tool_name=None,
            tool_use_id=None,
        )
    payload = _cursor_payload(repo, **overrides)

    result = run_cli(
        ["cursor-hook"],
        cwd=tmp_path,
        stdin=json.dumps(payload),
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )

    assert result.returncode == 0, result.stderr
    [marker] = [json.loads(line) for line in marker_file(repo).read_text().splitlines()]
    assert marker == {
        "tool": "cursor",
        "session_id": f"cursor-{event}",
        "stamped_at": marker["stamped_at"],
        "generation": marker["generation"],
    }
    assert _CursorDecisionCapture.requests == []


def test_cursor_missing_call_id_marks_without_inventing_decision(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    payload = _cursor_payload(repo, tool_use_id="")

    result = run_cli(
        ["cursor-hook"],
        cwd=repo,
        stdin=json.dumps(payload),
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )

    assert result.returncode == 0
    [marker] = [json.loads(line) for line in marker_file(repo).read_text().splitlines()]
    assert marker["session_id"] == "cursor-session-1"
    assert _CursorDecisionCapture.requests == []


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        json.dumps({"hook_event_name": [], "conversation_id": "cursor-session"}),
        json.dumps({"hook_event_name": {}, "conversation_id": "cursor-session"}),
        json.dumps({"hook_event_name": "postToolUse", "conversation_id": ""}),
        json.dumps(
            {"hook_event_name": "unsupported", "conversation_id": "cursor-session"}
        ),
    ],
)
def test_cursor_malformed_or_unsupported_input_exits_zero(
    tmp_path: Path, cursor_decision_endpoint: str, payload: str
) -> None:
    repo = make_repo(tmp_path / "r")

    result = run_cli(
        ["cursor-hook"],
        cwd=repo,
        stdin=payload,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )

    assert result.returncode == 0
    assert not marker_file(repo).exists()
    assert _CursorDecisionCapture.requests == []


def test_cursor_invalid_endpoint_and_delivery_failure_exit_zero(tmp_path: Path) -> None:
    for index, endpoint in enumerate(
        ("http://ingest.example.com", "http://127.0.0.1:9")
    ):
        repo = make_repo(tmp_path / f"r-{index}")

        result = run_cli(
            ["cursor-hook"],
            cwd=repo,
            stdin=json.dumps(_cursor_payload(repo)),
            extra_env={
                "SEDIMENT_EVENTS_ENDPOINT": endpoint,
                "SEDIMENT_INGEST_TOKEN": "must-not-leak",
            },
        )

        assert result.returncode == 0
        assert "must-not-leak" not in result.stderr
        assert marker_file(repo).exists()


def test_cursor_non_2xx_delivery_exits_zero(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    _CursorDecisionCapture.response_status = 503

    result = run_cli(
        ["cursor-hook"],
        cwd=repo,
        stdin=json.dumps(_cursor_payload(repo)),
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )

    assert result.returncode == 0
    assert marker_file(repo).exists()
    assert "decision delivery failed" in result.stderr


def test_mark_unhooked_repo_logs_once_per_session(tmp_path: Path) -> None:
    # A repo with no sediment post-commit hook (e.g. a clone the agent made
    # itself): the marker can never be consumed, so mark must leave a
    # greppable trace — once per new marker, not per tool call.
    repo = make_repo(tmp_path / "r")
    mark(repo)
    mark(repo)  # same session — deduped marker, no second log line
    mark(repo, session="sess-2")
    entries = log_entries(repo)
    assert len(entries) == 4  # mark + unhooked-repo per new marker
    assert [e["event"] for e in entries] == [
        "mark",
        "unhooked-repo",
        "mark",
        "unhooked-repo",
    ]
    assert {e["session_id"] for e in entries} == {"sess-1", "sess-2"}
    assert entries[0]["git_dir"] == str(repo / ".git")


def test_mark_hooked_repo_logs_mark_but_no_miss(tmp_path: Path) -> None:
    # Mark leaves a breadcrumb even in the healthy case, so a missing
    # note-created for the same session is diagnosable without a cross-pod
    # differential — but a hooked repo logs no unhooked-repo/config-error
    # miss, same as before.
    repo = make_repo(tmp_path / "r")
    assert run_cli(["install", str(repo), "--no-agents"], cwd=repo).returncode == 0
    mark(repo)
    assert marker_file(repo).exists()
    assert log_events(repo) == ["mark"]


def test_attribution_log_rotates_at_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "attribution.log"
    monkeypatch.setenv("SEDIMENT_ATTRIBUTION_LOG", str(log))
    monkeypatch.setattr(attribution, "ATTRIBUTION_LOG_CAP_BYTES", 64)
    log.write_text("x" * 100 + "\n")
    attribution._log_event(
        "unhooked-repo",
        git_dir=str(tmp_path / ".git"),
        tool="claude-code",
        session_id="sess-1",
    )
    assert (tmp_path / "attribution.log.1").read_text().startswith("x")
    [line] = log.read_text().strip().splitlines()
    assert json.loads(line)["session_id"] == "sess-1"


def test_repo_slug_from_remote_covers_url_forms(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", repo_slug="")

    def parse(url: str) -> str | None:
        git(repo, "config", "remote.origin.url", url)
        return attribution._resolve_repo_slug(repo)

    assert parse("https://github.com/Acme/Repo.git") == "acme/repo"
    assert parse("git@github.com:acme/repo.git") == "acme/repo"
    assert parse("git@localhost:acme/repo.git") == "acme/repo"
    assert parse("ssh://git@github.com/acme/repo") == "acme/repo"
    assert parse("github.com:acme/widget.git") == "acme/widget"
    assert parse("github.com:acme/widget") == "acme/widget"
    assert parse("gh:acme/widget.git") == "acme/widget"
    assert parse("git@c:acme/widget.git") == "acme/widget"
    assert parse("https://gitlab.example.com/group/sub/repo.git") is None
    assert parse("git@gitlab.com:group/sub/repo.git") is None
    assert parse("https://user:secret@github.com/acme/repo.git") == "acme/repo"
    assert parse("/local/path/repo.git") is None
    assert parse("foo/bar:acme/widget.git") is None
    assert parse("C:/acme/widget.git") is None
    assert parse("C:acme/widget.git") is None
    assert parse("ftp://github.com/acme/widget.git") is None
    assert parse("github.com:acme") is None
    assert parse("") is None


def test_safe_server_url_trims_before_removing_trailing_slash() -> None:
    assert (
        delivery.normalized_server_url("https://example.com/ ") == "https://example.com"
    )
    assert validate_server_url("https://example.com/ ") == "https://example.com"
    assert delivery.normalized_server_url("https://example.com/\n") is None


def test_stamp_delivers_session_commit_observations_and_clears_markers(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r", repo_slug="")
    git(repo, "remote", "add", "origin", "git@github.com:acme/billing.git")
    mark(repo)
    mark(repo, tool="codex", session="sess-2")
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )
    assert result.returncode == 0, result.stderr
    assert not marker_file(repo).exists()
    head = git(repo, "rev-parse", "HEAD")
    [(path, auth, payload)] = _CursorDecisionCapture.requests
    assert path == "/v1/events"
    assert auth == "Bearer cursor-token"
    assert payload == {
        "schema_version": 1,
        "events": [
            {
                "kind": "session_commit_observation",
                "repo": "acme/billing",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": "101",
                "commit_sha": head,
                "session_id": "sess-1",
            },
            {
                "kind": "session_commit_observation",
                "repo": "acme/billing",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": "101",
                "commit_sha": head,
                "session_id": "sess-2",
            },
        ],
    }
    [logged] = [e for e in log_entries(repo) if e["event"] == "observation-delivered"]
    assert logged["sha"] == head
    assert logged["session_ids"] == "sess-1,sess-2"
    assert logged["delivery_status"] == "acknowledged"


def test_stamp_offline_enqueues_to_wal_and_replays_cleanly(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    mark(repo, session="sess-offline")
    head = git(repo, "rev-parse", "HEAD")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    wal_dir = tmp_path / "wal"
    env = {
        "SEDIMENT_DELIVERY_DIR": str(wal_dir),
        "SEDIMENT_EVENTS_ENDPOINT": f"http://127.0.0.1:{port}",
        "SEDIMENT_INGEST_TOKEN": "wal-token",
    }
    stamped = run_cli(["stamp"], cwd=repo, extra_env=env)
    assert stamped.returncode == 0, stamped.stderr
    assert not marker_file(repo).exists()
    [logged] = [e for e in log_entries(repo) if e["event"] == "observation-delivered"]
    assert logged["delivery_status"] == "queued"

    _CursorDecisionCapture.requests.clear()
    _CursorDecisionCapture.response_status = 200
    _CursorDecisionCapture.response_body = b'{"stored":1,"duplicates":0,"skipped":{}}'
    server = ThreadingHTTPServer(("127.0.0.1", port), _CursorDecisionCapture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from sediment_cli import delivery

        replayed = delivery.replay(wal_dir, env=env)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert replayed["pending"] == 0
    [(path, auth, payload)] = _CursorDecisionCapture.requests
    assert path == "/v1/events"
    assert auth == "Bearer wal-token"
    assert payload["events"][0]["session_id"] == "sess-offline"
    assert payload["events"][0]["commit_sha"] == head


def test_stamp_without_markers_is_noop(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )
    assert result.returncode == 0
    assert _CursorDecisionCapture.requests == []
    assert not attribution_log(repo).exists()


def test_stamp_network_failure_without_wal_retains_markers_and_exits_zero(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "r")
    mark(repo, session="sess-retry")
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={
            "SEDIMENT_EVENTS_ENDPOINT": "http://127.0.0.1:9",
            "SEDIMENT_INGEST_TOKEN": "tok",
        },
    )
    assert result.returncode == 0
    assert marker_file(repo).exists()
    assert "stamp_delivery_failed" in result.stderr


def test_stamp_unconfigured_or_unresolved_repo_skips_softly(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r", repo_slug="")
    mark(repo)
    assert run_cli(["stamp"], cwd=repo).returncode == 0
    assert marker_file(repo).exists()
    assert "stamp_repo_unresolved" in log_events(repo)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"stored":0,"duplicates":0,"skipped":1}', "pending"),
        (b'{"stored":0,"duplicates":0,"skipped":{"invalid_event":1}}', "pending"),
        (
            b'{"stored":0,"duplicates":0,"skipped":{"invalid_event":1},'
            b'"retryable_skips":0}',
            "declined",
        ),
    ],
)
def test_stamp_keeps_markers_when_every_event_is_skipped(
    tmp_path: Path, cursor_decision_endpoint: str, body: bytes, status: str
) -> None:
    repo = make_repo(tmp_path / "r")
    mark(repo, session="sess-skipped")
    _CursorDecisionCapture.response_body = body
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )
    assert result.returncode == 0, result.stderr
    assert marker_file(repo).exists()
    assert "observation-skipped" in result.stderr
    [logged] = [e for e in log_entries(repo) if e["event"] == "observation-skipped"]
    assert logged["delivery_status"] == status
    assert logged["session_ids"] == "sess-skipped"


@pytest.mark.parametrize(
    ("provider", "sent"),
    [("github", True), (" GitHub ", True), ("gitlab", True), ("git/hub", False)],
)
def test_stamp_leaves_the_supported_providers_to_the_server(
    tmp_path: Path, cursor_decision_endpoint: str, provider: str, sent: bool
) -> None:
    repo = make_repo(tmp_path / "r")
    git(repo, "config", "sediment.repositoryProvider", provider)
    mark(repo)
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )
    assert result.returncode == 0, result.stderr
    if not sent:
        assert "stamp_repository_identity_unresolved" in result.stderr
        assert _CursorDecisionCapture.requests == []
        return
    [(_, _, body)] = _CursorDecisionCapture.requests
    [event] = body["events"]
    assert event["repository_provider"] == provider.strip().lower()
    assert "source_push_id" not in event


@pytest.mark.parametrize("managed", [False, True])
def test_cursor_decision_survives_an_outage_in_the_buffer(
    tmp_path: Path, managed: bool
) -> None:
    from sediment_cli import delivery

    repo = make_repo(tmp_path / "r")
    queue = tmp_path / "queue"
    env = {
        "SEDIMENT_EVENTS_ENDPOINT": "http://127.0.0.1:9",
        "SEDIMENT_INGEST_TOKEN": "cursor-token",
        "SEDIMENT_DELIVERY_DIR": str(queue),
    }
    args = ["cursor-hook"]
    if managed:
        env_file = tmp_path / "env.sh"
        env_file.write_text("".join(f"export {k}={v}\n" for k, v in env.items()))
        args += ["--env-file", str(env_file)]
    result = run_cli(
        args,
        cwd=repo,
        stdin=json.dumps(_cursor_payload(repo)),
        extra_env={} if managed else env,
    )
    assert result.returncode == 0, result.stderr
    assert "delivery failed" not in result.stderr
    assert delivery.status(queue)["pending"] == 1


@pytest.mark.parametrize(
    "body",
    [
        b'{"stored":1,"duplicates":0,"skipped":1}',
        b'{"stored":0,"duplicates":1,"skipped":{}}',
    ],
)
def test_stamp_clears_markers_when_an_event_is_stored_or_duplicated(
    tmp_path: Path, cursor_decision_endpoint: str, body: bytes
) -> None:
    repo = make_repo(tmp_path / "r")
    mark(repo, session="sess-kept")
    _CursorDecisionCapture.response_body = body
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )
    assert result.returncode == 0, result.stderr
    assert not marker_file(repo).exists()
    assert "observation-skipped" not in result.stderr


def test_stamp_env_fills_delivery_dir_beside_a_process_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    env_file = home / ".sediment" / "env.sh"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(
        "export SEDIMENT_EVENTS_ENDPOINT='http://from-file'\n"
        "export SEDIMENT_INGEST_TOKEN='file-token'\n"
        "export SEDIMENT_DELIVERY_DIR='/from/file'\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "http://from-process")
    monkeypatch.delenv("SEDIMENT_INGEST_TOKEN", raising=False)
    monkeypatch.delenv("SEDIMENT_DELIVERY_DIR", raising=False)
    env, _ = attribution._stamp_settings(make_repo(tmp_path / "repo"))
    assert env["SEDIMENT_EVENTS_ENDPOINT"] == "http://from-process"
    assert env["SEDIMENT_INGEST_TOKEN"] == "file-token"
    assert env["SEDIMENT_DELIVERY_DIR"] == "/from/file"


def test_stamp_env_keeps_process_delivery_dir_when_file_supplies_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    env_file = home / ".sediment" / "env.sh"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(
        "export SEDIMENT_EVENTS_ENDPOINT='http://from-file'\n"
        "export SEDIMENT_INGEST_TOKEN='file-token'\n"
        "export SEDIMENT_DELIVERY_DIR='/from/file'\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SEDIMENT_EVENTS_ENDPOINT", raising=False)
    monkeypatch.delenv("SEDIMENT_INGEST_TOKEN", raising=False)
    monkeypatch.setenv("SEDIMENT_DELIVERY_DIR", "/from/process")
    env, _ = attribution._stamp_settings(make_repo(tmp_path / "repo"))
    assert env["SEDIMENT_EVENTS_ENDPOINT"] == "http://from-file"
    assert env["SEDIMENT_INGEST_TOKEN"] == "file-token"
    assert env["SEDIMENT_DELIVERY_DIR"] == "/from/process"


def test_stamp_reads_managed_env_file_when_hook_env_is_bare(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    home = tmp_path / "env-home"
    env_file = home / ".sediment" / "env.sh"
    env_file.parent.mkdir(parents=True)
    env_file.write_text(
        f"export SEDIMENT_EVENTS_ENDPOINT='{cursor_decision_endpoint}'\n"
        "export SEDIMENT_INGEST_TOKEN='cursor-token'\n"
    )
    mark(repo, session="sess-envfile", extra_env={"HOME": str(home)})
    result = run_cli(["stamp"], cwd=repo, extra_env={"HOME": str(home)})
    assert result.returncode == 0, result.stderr
    assert not marker_file(repo).exists()
    assert len(_CursorDecisionCapture.requests) == 1
    assert _CursorDecisionCapture.requests[0][2]["events"][0]["session_id"] == (
        "sess-envfile"
    )


def test_zipapp_runs_hooks_outside_checkout(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    mod = capture
    bundle = mod.build_hooks_zipapp(tmp_path / "isolated" / mod.HOOK_BUNDLE_FILENAME)
    repo = make_repo(tmp_path / "repo")
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": "/usr/bin:/bin",
        "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
        "SEDIMENT_INGEST_TOKEN": "cursor-token",
    }
    marked = subprocess.run(
        [sys.executable, "-I", str(bundle), "mark", "--tool", "claude-code"],
        cwd=tmp_path,
        input=json.dumps({"session_id": "sess-pyz", "cwd": str(repo)}),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert marked.returncode == 0, marked.stderr
    stamped = subprocess.run(
        [sys.executable, "-I", str(bundle), "stamp"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert stamped.returncode == 0, stamped.stderr
    assert not marker_file(repo).exists()
    assert (
        _CursorDecisionCapture.requests[0][2]["events"][0]["session_id"] == "sess-pyz"
    )


@pytest.mark.usefixtures("isolated_hook_paths")
def test_installed_hook_stamps_new_head_and_consumes_marker(
    tmp_path: Path, cursor_decision_endpoint: str, monkeypatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    installed = run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert installed.returncode == 0, installed.stderr
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", cursor_decision_endpoint)
    mark(repo, session="verify-stamp")
    assert marker_file(repo).exists()

    git(repo, "commit", "--allow-empty", "-qm", "verify")

    [(path, _, payload)] = _CursorDecisionCapture.requests
    assert path == "/v1/events"
    [event] = payload["events"]
    assert event["kind"] == "session_commit_observation"
    assert event["session_id"] == "verify-stamp"
    assert event["repo"] == "acme/widget"
    assert event["repository_id"] == "101"
    assert event["commit_sha"] == git(repo, "rev-parse", "HEAD")
    assert not marker_file(repo).exists()


def test_install_creates_post_commit_hook_only(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    result = run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert result.returncode == 0
    hooks = hooks_dir(repo)
    content = (hooks / "post-commit").read_text()
    assert "sediment-attribution" in content
    assert (hooks / "post-commit").stat().st_mode & 0o111
    assert not (hooks / "prepare-commit-msg").exists()
    assert not (hooks / "pre-push").exists()


def test_install_is_idempotent_and_preserves_existing_hooks(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    hooks = hooks_dir(repo)
    hooks.mkdir(exist_ok=True)
    (hooks / "post-commit").write_text("#!/bin/sh\necho existing-hook\n")
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)  # twice
    content = (hooks / "post-commit").read_text()
    assert content.count("echo existing-hook") == 1  # preserved
    assert content.count("# >>> sediment-attribution >>>") == 1  # not duplicated


@pytest.fixture(params=("local", "fleet"))
def hook_installation(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, list[str]]:
    """A repository plus the hooks directory each installer writes.

    Local install and ``install --fleet`` both call ``_install_hook_block``,
    so a status-preserving block has to land in both places.
    """
    repo = make_repo(tmp_path / "r")
    # Fleet hooks invoke ``python3`` from PATH. The active interpreter's
    # directory is first; ``_sediment_executable`` still skips foreign venvs.
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:/usr/bin:/bin")
    if request.param == "local":
        return repo, hooks_dir(repo), ["install", str(repo), "--no-agents"]
    bundle = tmp_path / "bundle"
    hooks = bundle / "git-template" / "hooks"
    hooks.mkdir(parents=True)
    return (
        repo,
        hooks,
        ["install", "--fleet", "--out", str(bundle), "--prefix", str(bundle)],
    )


def _run_hook(hook: Path, cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(hook), *args], cwd=cwd, capture_output=True, text=True, timeout=60
    )


@pytest.mark.parametrize("hook_name", ("post-commit",))
@pytest.mark.parametrize("status", (0, 23))
def test_installed_hook_preserves_repository_status(
    hook_installation: tuple[Path, Path, list[str]],
    hook_name: str,
    status: int,
) -> None:
    repo, hooks, install_args = hook_installation
    hook = hooks / hook_name
    original = f"#!/bin/sh\n(exit {status})\n"
    hook.write_text(original)
    hook.chmod(0o755)
    assert _run_hook(hook, repo).returncode == status
    for _ in range(2):
        result = run_cli(install_args, cwd=repo)
        assert result.returncode == 0, result.stderr
        result = _run_hook(hook, repo)
        assert result.returncode == status, result.stderr
    assert hook.read_text().count("# >>> sediment-attribution >>>") == 1
    capture._remove_hook_block(hook)
    assert hook.read_text() == original
    assert _run_hook(hook, repo).returncode == status


@pytest.mark.parametrize("status", (0, 23))
@pytest.mark.parametrize("errexit", (False, True))
def test_reinstalled_hook_preserves_tail_code_and_incoming_status(
    hook_installation: tuple[Path, Path, list[str]],
    status: int,
    errexit: bool,
) -> None:
    repo, hooks, install_args = hook_installation
    hook = hooks / "post-commit"
    original = (
        f"#!/bin/sh\nset -e\n(exit {status}) && :\n"
        if errexit
        else f"#!/bin/sh\n(exit {status})\n"
    )
    hook.write_text(original)
    assert run_cli(install_args, cwd=repo).returncode == 0
    tail = (
        "sediment_tail_status=$?\n"
        'printf "tail:%s\\n" "$sediment_tail_status"\n'
        "(exit 31)\n"
    )
    hook.write_text(hook.read_text() + tail)
    assert run_cli(install_args, cwd=repo).returncode == 0
    result = _run_hook(hook, repo)
    assert result.returncode == 31, result.stderr
    assert result.stdout == f"tail:{status}\n"
    capture._remove_hook_block(hook)
    assert hook.read_text() == original + tail


@pytest.mark.parametrize("shell", ("sh", "bash", "dash", "ash", "ksh", "zsh"))
@pytest.mark.parametrize("status", (0, 23))
def test_capture_failure_preserves_hook_status(
    tmp_path: Path, shell: str, status: int
) -> None:
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is unavailable")
    hook = tmp_path / "post-commit"
    hook.write_text(f"#!{executable}\nset -eu\n(exit {status}) && :\n")
    assert capture._install_hook_block(
        hook, "printf 'capture attempted\\n'; (exit 71) || true"
    )
    result = subprocess.run([str(hook)], capture_output=True, text=True, timeout=60)
    assert result.stdout == "capture attempted\n"
    assert result.returncode == status


def test_doctor_recognizes_hooks_after_status_preserving_install(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = make_repo(tmp_path / "r")
    hook = hooks_dir(repo) / "post-commit"
    hook.write_text("#!/bin/sh\nfalse\n")
    hook.chmod(0o755)
    assert run_cli(["install", str(repo), "--no-agents"], cwd=repo).returncode == 0
    result = doctor(repo, home, str(repo))
    assert findings(result)[f"hooks[{repo}]"].startswith("ok")
    uninstall = run_cli(["uninstall", str(repo)], cwd=repo)
    assert uninstall.returncode == 0
    assert "sediment-attribution" not in hook.read_text()
    assert "false" in hook.read_text()


def test_install_respects_core_hooks_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    custom = repo / ".husky"
    custom.mkdir()
    git(repo, "config", "core.hooksPath", ".husky")
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert "sediment-attribution" in (custom / "post-commit").read_text()


def test_install_in_linked_worktree_targets_common_hooks_dir(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    main = make_repo(tmp_path / "main")
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked))
    result = run_cli(["install", str(linked), "--no-agents"], cwd=linked)
    assert result.returncode == 0
    common_hooks = main / ".git" / "hooks"
    assert "sediment-attribution" in (common_hooks / "post-commit").read_text()
    mark(linked, session="sess-wt")
    (linked / "wt.py").write_text("w = 1\n")
    git(linked, "add", "-A")
    commit = subprocess.run(
        ["git", "commit", "-qm", "worktree commit"],
        cwd=linked,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
            "SEDIMENT_INGEST_TOKEN": "cursor-token",
        },
    )
    assert commit.returncode == 0, commit.stderr
    assert _CursorDecisionCapture.requests[0][2]["events"][0]["session_id"] == "sess-wt"


def test_install_refuses_corrupt_agent_config(tmp_path: Path) -> None:
    # Adversarial-review finding (merge-blocker): a settings.json with a JSON
    # typo must NOT be replaced with a default — refuse and preserve the file.
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    corrupt = '{"model": "opus", "permissions": {"allow": ["Bash"]},}'
    (home / ".claude" / "settings.json").write_text(corrupt)
    repo = make_repo(tmp_path / "r")
    result = run_cli(
        ["install", str(repo)],
        cwd=repo,
        extra_env={"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")},
    )
    assert result.returncode == 0  # git hooks still install
    assert "NOT installed" in result.stderr
    assert (home / ".claude" / "settings.json").read_text() == corrupt  # untouched


def test_install_skips_non_dict_hooks_key(tmp_path: Path) -> None:
    # {"hooks": []} previously crashed with AttributeError mid-install.
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    original = json.dumps({"hooks": []})
    (home / ".claude" / "settings.json").write_text(original)
    repo = make_repo(tmp_path / "r")
    result = run_cli(
        ["install", str(repo)],
        cwd=repo,
        extra_env={"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")},
    )
    assert result.returncode == 0
    assert "Traceback" not in result.stderr
    assert (home / ".claude" / "settings.json").read_text() == original


def test_install_refuses_non_sh_hook(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    hooks = hooks_dir(repo)
    hooks.mkdir(exist_ok=True)
    python_hook = "#!/usr/bin/env python3\nprint('hi')\n"
    (hooks / "post-commit").write_text(python_hook)
    result = run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert result.returncode == 0
    assert (hooks / "post-commit").read_text() == python_hook
    assert "not an sh script" in result.stderr


def test_install_refuses_fish_hook(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    hooks = hooks_dir(repo)
    hooks.mkdir(exist_ok=True)
    fish_hook = "#!/usr/bin/env fish\necho hi\n"
    (hooks / "post-commit").write_text(fish_hook)
    result = run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert result.returncode == 0
    assert (hooks / "post-commit").read_text() == fish_hook
    assert "not an sh script" in result.stderr
    (hooks / "post-commit").write_text("#!/usr/bin/env bash\necho hi\n")
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert "sediment-attribution" in (hooks / "post-commit").read_text()


def test_stamp_dedupes_duplicate_markers(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    entry = json.dumps(
        {
            "tool": "claude-code",
            "session_id": "sess-dup",
            "stamped_at": "2026-07-09T00:00:00+00:00",
        }
    )
    marker_file(repo).write_text(entry + "\n" + entry + "\n")
    run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={"SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint},
    )
    assert len(_CursorDecisionCapture.requests) == 1
    events = _CursorDecisionCapture.requests[0][2]["events"]
    assert len(events) == 1
    assert events[0]["session_id"] == "sess-dup"


def test_install_and_uninstall_touch_only_post_commit(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    hooks = hooks_dir(repo)
    hooks.mkdir(exist_ok=True)
    foreign = "#!/bin/sh\necho keep-me\n"
    for name in ("prepare-commit-msg", "pre-push"):
        (hooks / name).write_text(foreign)
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    assert "sediment-attribution" in (hooks / "post-commit").read_text()
    run_cli(["uninstall", str(repo)], cwd=repo)
    assert "sediment-attribution" not in (hooks / "post-commit").read_text()
    for name in ("prepare-commit-msg", "pre-push"):
        assert (hooks / name).read_text() == foreign


def test_uninstall_keeps_foreign_hook_sharing_our_block(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text("{}")
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")}
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    settings_path = home / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["hooks"]["PostToolUse"][0]["hooks"].append(
        {"type": "command", "command": "my-formatter.sh"}
    )
    settings_path.write_text(json.dumps(settings))
    run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)
    settings = json.loads(settings_path.read_text())
    [block] = settings["hooks"]["PostToolUse"]
    assert [h["command"] for h in block["hooks"]] == ["my-formatter.sh"]


def test_claude_matcher_covers_multiedit(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    repo = make_repo(tmp_path / "r")
    run_cli(
        ["install", str(repo)],
        cwd=repo,
        extra_env={"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")},
    )
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    matcher = settings["hooks"]["PostToolUse"][0]["matcher"]
    assert "MultiEdit" in matcher.split("|")


def test_uninstall_removes_only_our_block(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    hooks = hooks_dir(repo)
    hooks.mkdir(exist_ok=True)
    (hooks / "post-commit").write_text("#!/bin/sh\necho keep-me\n")
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    run_cli(["uninstall", str(repo)], cwd=repo)
    content = (hooks / "post-commit").read_text()
    assert "keep-me" in content
    assert "sediment-attribution" not in content


def test_agent_hook_install_and_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Point HOME/CODEX_HOME at temp dirs so the user's real configs are never
    # touched; pre-seed a Claude settings.json to prove we merge, not clobber.
    home = tmp_path / "home"
    codex_home = tmp_path / "codex"
    codex_home.mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"model": "opus", "hooks": {"SessionStart": [{"hooks": []}]}})
    )
    repo = make_repo(tmp_path / "r")
    env_patch = {"HOME": str(home), "CODEX_HOME": str(codex_home)}
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env_patch)
    assert result.returncode == 0
    assert "run /hooks and trust the Sediment hook" in result.stdout
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["model"] == "opus"  # untouched
    assert len(settings["hooks"]["SessionStart"]) == 1  # untouched
    assert any(
        "mark --tool claude-code" in h["command"]
        for b in settings["hooks"]["PostToolUse"]
        for h in b["hooks"]
    )
    codex_cfg = json.loads((codex_home / "hooks.json").read_text())
    assert any(
        "mark --tool codex" in h["command"]
        for b in codex_cfg["hooks"]["PostToolUse"]
        for h in b["hooks"]
    )
    # idempotent: run again, no duplicates
    run_cli(["install", str(repo)], cwd=repo, extra_env=env_patch)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert len(settings["hooks"]["PostToolUse"]) == 1
    # uninstall --agents removes our entries but nothing else
    run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env_patch)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["hooks"]["PostToolUse"] == []
    assert settings["model"] == "opus"


def test_cursor_hook_install_is_additive_idempotent_and_uninstall_is_scoped(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    cursor_dir = home / ".cursor"
    cursor_dir.mkdir(parents=True)
    config_path = cursor_dir / "hooks.json"
    foreign = {"command": "./hooks/foreign.sh", "timeout": 30}
    config_path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "sessionStart": [foreign],
                    "postToolUse": [{"command": "./hooks/another.sh"}],
                },
            }
        )
    )
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "codex")}

    first = run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    second = run_cli(["install", str(repo)], cwd=repo, extra_env=env)

    assert first.returncode == second.returncode == 0
    config = json.loads(config_path.read_text())
    assert config["version"] == 1
    assert config["theme"] == "dark"
    assert config["hooks"]["sessionStart"] == [foreign]
    expected = {
        "postToolUse": "Write",
        "postToolUseFailure": "Write",
        "afterTabFileEdit": None,
    }
    for event, matcher in expected.items():
        entries = config["hooks"][event]
        sediment = [entry for entry in entries if "cursor-hook" in entry["command"]]
        assert len(sediment) == 1
        if matcher is None:
            assert "matcher" not in sediment[0]
        else:
            assert sediment[0]["matcher"] == matcher
    assert config["hooks"]["postToolUse"][0] == {"command": "./hooks/another.sh"}

    removed = run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)

    assert removed.returncode == 0
    config = json.loads(config_path.read_text())
    assert config["hooks"]["sessionStart"] == [foreign]
    assert config["hooks"]["postToolUse"] == [{"command": "./hooks/another.sh"}]
    assert config["hooks"]["postToolUseFailure"] == []
    assert config["hooks"]["afterTabFileEdit"] == []


@pytest.fixture
def cursor_managed_install(tmp_path, monkeypatch, cursor_decision_endpoint):
    mod = capture
    repo = make_repo(tmp_path / "repo")
    assert (
        run_cli(["install", str(repo), "--no-agents", "--no-env"], cwd=repo).returncode
        == 0
    )
    config = Path.home() / ".cursor" / "hooks.json"
    config.parent.mkdir()
    environment = tmp_path / "capture env's.sh"
    monkeypatch.setattr(attribution, "ENV_FILE", environment)
    monkeypatch.setattr(
        mod, "_capture_credentials", lambda: (cursor_decision_endpoint, "cursor-token")
    )
    mod.cmd_install_env("developer")
    # A GUI process has neither the endpoint nor the credential from this file.
    monkeypatch.delenv("SEDIMENT_INGEST_TOKEN", raising=False)
    return mod, repo, config, environment


def test_cursor_managed_hook_leaves_parent_credentials_intact(
    cursor_managed_install, monkeypatch
):
    _, repo, _, environment = cursor_managed_install
    inherited = {
        "SEDIMENT_EVENTS_ENDPOINT": "http://127.0.0.1:1",
        "SEDIMENT_INGEST_TOKEN": "parent-token",
        "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer parent-token",
        "OTEL_RESOURCE_ATTRIBUTES": "user.id=parent",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(_native_cursor_payload(repo)))
    )
    assert attribution.cmd_cursor_hook(str(environment)) == 0
    [(_, auth, payload)] = _CursorDecisionCapture.requests
    assert auth == "Bearer cursor-token"
    assert payload["events"][0]["user_id"] == "developer"
    assert {key: os.environ[key] for key in inherited} == inherited


@pytest.mark.parametrize("stale_parent", [False, True])
def test_cursor_installed_hook_loads_managed_environment(
    cursor_managed_install, monkeypatch, stale_parent
):
    mod, repo, config, _ = cursor_managed_install
    if stale_parent:
        monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "http://127.0.0.1:1")
        monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "another-deployments-token")
    mod._agents()[2].edit()
    command = json.loads(config.read_text())["hooks"]["postToolUse"][0]["command"]

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_native_cursor_payload(repo)),
        text=True,
        capture_output=True,
        cwd=repo,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert len(_CursorDecisionCapture.requests) == 1, result.stderr
    path, authorization, payload = _CursorDecisionCapture.requests[0]
    assert path == "/v1/events"
    assert authorization == "Bearer cursor-token"
    assert marker_file(repo).exists()
    assert payload["events"][0]["user_id"] == "developer"
    assert mod._agents()[2].check()[0] == mod.DOCTOR_OK
    assert mod._doctor_capture_endpoint(managed=True, required=True)[0] == mod.DOCTOR_OK


def test_cursor_no_env_reinstall_preserves_external_environment(cursor_managed_install):
    mod, repo, config, environment = cursor_managed_install
    original = environment.read_bytes()
    mod._agents()[2].edit()
    mod._agents()[2].edit(env=False)
    command = json.loads(config.read_text())["hooks"]["postToolUse"][0]["command"]
    assert command == mod._script_invocation("cursor-hook")
    assert environment.read_bytes() == original
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_native_cursor_payload(repo)),
        text=True,
        capture_output=True,
        cwd=repo,
        timeout=20,
    )
    assert result.returncode == 0
    assert not _CursorDecisionCapture.requests
    assert "SEDIMENT_EVENTS_ENDPOINT" in result.stderr
    assert marker_file(repo).exists()
    assert mod._agents()[2].check()[0] == mod.DOCTOR_OK
    assert (
        mod._doctor_capture_endpoint(managed=False, required=True)[0] == mod.DOCTOR_FAIL
    )
    mod._agents()[2].edit()
    assert (
        "--env-file"
        in json.loads(config.read_text())["hooks"]["postToolUse"][0]["command"]
    )


@pytest.mark.parametrize(
    "bad_environment", [None, "export SECRET='unterminated", "exit 0\n"]
)
def test_cursor_managed_environment_failure_keeps_marker_and_reports(
    cursor_managed_install, bad_environment
):
    mod, repo, config, environment = cursor_managed_install
    mod._agents()[2].edit()
    if bad_environment is None:
        environment.unlink()
    else:
        environment.write_text(bad_environment)
    command = json.loads(config.read_text())["hooks"]["postToolUse"][0]["command"]
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_native_cursor_payload(repo)),
        text=True,
        capture_output=True,
        cwd=repo,
        timeout=20,
    )
    assert result.returncode == 0
    assert marker_file(repo).exists()
    assert not _CursorDecisionCapture.requests
    assert "capture environment" in result.stderr
    assert "unterminated" not in result.stderr
    assert "sediment login --capture" in result.stderr
    assert mod._agents()[2].check()[0] == mod.DOCTOR_FAIL
    # `--agent cursor` reports the environment once, in the capture endpoint row.
    assert mod._agents()[2].check(selected=True)[0] == mod.DOCTOR_OK
    assert (
        mod._doctor_capture_endpoint(managed=True, required=True)[0] == mod.DOCTOR_FAIL
    )


def test_cursor_managed_environment_does_not_execute_shell(cursor_managed_install):
    mod, repo, config, environment = cursor_managed_install
    target = repo / "must-not-exist"
    with environment.open("a") as stream:
        stream.write(f"export UNRELATED=$(touch {target})\n")
    mod._agents()[2].edit()
    command = json.loads(config.read_text())["hooks"]["postToolUse"][0]["command"]
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_native_cursor_payload(repo)),
        text=True,
        capture_output=True,
        cwd=repo,
        timeout=20,
    )
    assert result.returncode == 0
    assert not target.exists()
    assert not _CursorDecisionCapture.requests
    assert "capture environment" in result.stderr


def test_cursor_managed_environment_never_borrows_inherited_credentials(
    cursor_managed_install, monkeypatch, capsys
):
    mod, repo, config, environment = cursor_managed_install
    environment.write_text(
        "\n".join(
            line
            for line in environment.read_text().splitlines()
            if not line.startswith(
                ("export SEDIMENT_INGEST_TOKEN=", "export OTEL_EXPORTER_OTLP_HEADERS=")
            )
        )
        + "\n"
    )
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "another-deployments-token")
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer another-token"
    )
    mod._agents()[2].edit()
    command = json.loads(config.read_text())["hooks"]["postToolUse"][0]["command"]
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_native_cursor_payload(repo)),
        text=True,
        capture_output=True,
        cwd=repo,
        timeout=20,
    )
    assert result.returncode == 0
    assert not _CursorDecisionCapture.requests
    assert "credentials_missing" in result.stderr
    assert "another" not in result.stderr
    assert (
        mod._doctor_capture_endpoint(managed=True, required=True)[0] == mod.DOCTOR_FAIL
    )
    monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", "https://example.org")
    _respond(monkeypatch, b'{"found":false}')
    assert (
        mod.main(["doctor", str(repo), "--agent", "cursor", "--session-id", "test"])
        == 1
    )
    output = capsys.readouterr().out
    assert "FAIL  capture endpoint:" in output
    assert "another-deployments-token" not in output


@pytest.mark.parametrize(
    "original",
    [
        "{not json",
        json.dumps({"version": None, "hooks": {}}),
        json.dumps({"version": 2, "hooks": {}}),
        json.dumps({"version": 1, "hooks": []}),
        json.dumps({"version": 1, "hooks": {"postToolUse": {}}}),
        json.dumps({"version": 1, "hooks": {"postToolUse": [None]}}),
        json.dumps({"version": 1, "hooks": {"postToolUse": [{"command": 7}]}}),
        json.dumps(
            {
                "version": 1,
                "hooks": {"postToolUse": [{"command": "foreign", "matcher": 7}]},
            }
        ),
    ],
)
def test_cursor_install_refuses_incompatible_config_untouched(
    tmp_path: Path, original: str
) -> None:
    home = tmp_path / "home"
    cursor_dir = home / ".cursor"
    cursor_dir.mkdir(parents=True)
    config_path = cursor_dir / "hooks.json"
    config_path.write_text(original)
    repo = make_repo(tmp_path / "r")

    result = run_cli(
        ["install", str(repo)],
        cwd=repo,
        extra_env={"HOME": str(home), "CODEX_HOME": str(tmp_path / "codex")},
    )

    assert result.returncode == 0
    assert "cursor" in result.stderr
    assert config_path.read_text() == original


def test_install_skips_agents_when_not_detected(tmp_path: Path) -> None:
    # Agents whose config directories don't exist must be skipped, never
    # fabricate config from nothing.
    home = tmp_path / "home"
    home.mkdir()
    # No ~/.claude, no ~/.codex, no ~/.pi/agent — every agent is absent.
    repo = make_repo(tmp_path / "r")
    env_patch = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "codex")}
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env_patch)
    assert result.returncode == 0  # git hooks still install
    assert "skipped" in result.stderr
    assert "claude-code" in result.stderr
    assert "codex" in result.stderr
    assert "pi extension" in result.stderr
    # No agent config files were fabricated.
    assert not (home / ".claude").exists()
    assert not (home / ".claude" / "settings.json").exists()
    assert not (tmp_path / "codex").exists()
    assert not (tmp_path / "codex" / "hooks.json").exists()
    assert not (home / ".pi").exists()
    assert not (home / ".pi" / "agent" / "settings.json").exists()


def test_install_picks_up_agent_after_reinstall(tmp_path: Path) -> None:
    # Re-running install after installing the agent picks it up.
    home = tmp_path / "home"
    home.mkdir()
    codex_home = tmp_path / "codex"
    repo = make_repo(tmp_path / "r")
    env_patch = {"HOME": str(home), "CODEX_HOME": str(codex_home)}

    # First install: no agents present.
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env_patch)
    assert result.returncode == 0
    assert "skipped" in result.stderr

    # Simulate installing pi: create ~/.pi/agent/ with its own settings.
    (home / ".pi" / "agent").mkdir(parents=True)
    (home / ".pi" / "agent" / "settings.json").write_text(
        json.dumps({"extensions": ["/other/ext.ts"]})
    )
    # Second install: pi detected, picks it up.
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env_patch)
    assert result.returncode == 0
    assert "pi extension: skipped" not in result.stderr
    assert "pi extension added" in result.stdout
    settings = json.loads((home / ".pi" / "agent" / "settings.json").read_text())
    assert len(settings["extensions"]) == 2  # foreign + ours


def test_end_to_end_commit_delivers_observation(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r")
    run_cli(["install", str(repo), "--no-agents"], cwd=repo)
    mark(repo, session="sess-e2e")
    (repo / "new.py").write_text("n = 1\n")
    git(repo, "add", "-A")
    commit = subprocess.run(
        ["git", "commit", "-qm", "agent work"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
            "SEDIMENT_INGEST_TOKEN": "cursor-token",
        },
    )
    assert commit.returncode == 0, commit.stderr
    head = git(repo, "rev-parse", "HEAD")
    [(_path, _auth, payload)] = _CursorDecisionCapture.requests
    assert payload["events"] == [
        {
            "kind": "session_commit_observation",
            "repo": "acme/widget",
            "repository_provider": "github",
            "repository_host": "github.com",
            "repository_id": "101",
            "commit_sha": head,
            "session_id": "sess-e2e",
        }
    ]
    assert not marker_file(repo).exists()


def test_stamp_skips_when_repository_identity_is_unconfigured(
    tmp_path: Path, cursor_decision_endpoint: str
) -> None:
    repo = make_repo(tmp_path / "r", repository_id=None)
    mark(repo)
    result = run_cli(
        ["stamp"],
        cwd=repo,
        extra_env={
            "SEDIMENT_EVENTS_ENDPOINT": cursor_decision_endpoint,
            "SEDIMENT_INGEST_TOKEN": "cursor-token",
        },
    )
    assert result.returncode == 0
    assert "stamp_repository_identity_unresolved" in result.stderr
    assert _CursorDecisionCapture.requests == []
    assert marker_file(repo).exists()


def test_reinstall_hook_block_with_backslash_command_does_not_crash(
    tmp_path: Path,
) -> None:
    mod = capture
    hook = tmp_path / "post-commit"
    command = r'"C:\Program Files\py.exe" "C:\opt\gamma_1.pyz" stamp || true'

    assert mod._install_hook_block(hook, command) is True
    assert mod._install_hook_block(hook, command) is True
    content = hook.read_text()
    assert content.count(mod.HOOK_BLOCK_BEGIN) == 1
    assert command in content


def test_is_our_hook_tolerates_non_string_command() -> None:
    mod = capture
    assert mod._is_our_hook({"command": None}) is False
    assert mod._is_our_hook({"command": 123}) is False
    assert mod._is_our_hook({}) is False
    assert mod._is_our_hook({"command": 'x "y/sediment_attribution.py" z'}) is False
    assert mod._is_our_hook({"command": 'x "y/sediment-hooks.pyz" z'}) is True
    assert mod._is_our_hook({"command": '"p" "q/attribution.py" mark'}) is False
    assert (
        mod._is_our_hook({"command": '"/u/.local/bin/sediment" mark || true'}) is True
    )


def test_transcript_hook_ownership_requires_a_sediment_invocation() -> None:
    mod = capture
    for command in (
        "python3 -m sediment_cli.transcript --agent claude-code",
        'python3 "/opt/sediment/sediment-hooks.pyz" transcript --agent claude-code',
        '"/u/.local/bin/sediment" transcript --agent claude-code || true',
    ):
        assert mod._is_our_hook({"command": command}) is True
    assert (
        mod._is_our_hook(
            {"command": 'python3 "/opt/another-tool/transcript.py" --archive'}
        )
        is False
    )


FLEET_FIXTURES = Path(__file__).parent / "fixtures" / "fleet"
FLEET_BUNDLE_FILES = (
    "git-template/hooks/post-commit",
    "gitconfig",
    "claude-managed-settings.json",
    "codex-hooks.json",
)


def test_fleet_emit_matches_fixtures(tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    result = run_cli(
        ["install", "--fleet", "--out", str(out), "--prefix", "/opt/sediment"],
        cwd=tmp_path,
    )
    assert result.returncode == 0
    for rel in FLEET_BUNDLE_FILES:
        expected = (FLEET_FIXTURES / Path(rel).name).read_text()
        assert (out / rel).read_text() == expected, rel
    assert (out / "sediment-hooks.pyz").is_file()
    assert (out / "git-template" / "hooks" / "post-commit").stat().st_mode & 0o111
    assert not (out / "git-template" / "hooks" / "prepare-commit-msg").exists()
    assert not (out / "git-template" / "hooks" / "pre-push").exists()


def test_fleet_emit_default_out_dir(tmp_path: Path) -> None:
    result = run_cli(["install", "--fleet"], cwd=tmp_path)
    assert result.returncode == 0
    assert (tmp_path / "sediment-fleet" / "gitconfig").exists()


def test_fleet_emit_is_idempotent(tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    args = ["install", "--fleet", "--out", str(out), "--prefix", "/opt/sediment"]
    assert run_cli(args, cwd=tmp_path).returncode == 0
    first = {rel: (out / rel).read_text() for rel in FLEET_BUNDLE_FILES}
    assert run_cli(args, cwd=tmp_path).returncode == 0
    for rel in FLEET_BUNDLE_FILES:
        assert (out / rel).read_text() == first[rel], rel


def test_fleet_flags_require_and_exclude(tmp_path: Path) -> None:
    # No silently-ignored flag mixes: fleet flags demand --fleet, per-repo
    # args are rejected with --fleet, --out and --apply exclude each other.
    for args in (
        ["install", "--out", "x"],
        ["install", "--apply"],
        ["install", "--prefix", "/opt/sediment"],
        ["install", str(tmp_path), "--fleet"],
        ["install", "--fleet", "--no-agents"],
        ["install", "--fleet", "--out", "x", "--apply"],
    ):
        result = subprocess.run(
            [str(Path(sys.executable).with_name("sediment")), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=15,
        )
        # Mutually exclusive flags are a usage error.
        assert result.returncode == (
            2 if "--out" in args and "--apply" in args else 1
        ), args
        assert "error" in result.stderr, args


def test_fleet_rejects_unsafe_prefix(tmp_path: Path) -> None:
    # A relative prefix silently breaks stamping fleet-wide (hooks are
    # best-effort); backslashes corrupt the gitconfig fragment's escaping.
    for prefix in ("opt/sediment", "C:\\Sediment", '/opt/sedi"ment', "/opt/$x"):
        result = run_cli(["install", "--fleet", "--prefix", prefix], cwd=tmp_path)
        assert result.returncode == 1, prefix
        assert "absolute POSIX path" in result.stderr, prefix
    assert not (tmp_path / "sediment-fleet").exists()  # nothing emitted


def fleet_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[object, Path, Path, Path]:
    """Load the module wired for a safe --apply: system gitconfig redirected
    via GIT_CONFIG_SYSTEM, managed settings into tmp. Returns
    (module, prefix, system gitconfig path, managed-settings path)."""
    mod = capture
    prefix = tmp_path / "opt" / "sediment"
    system_gitconfig = tmp_path / "system-gitconfig"
    managed = tmp_path / "managed" / "managed-settings.json"
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system_gitconfig))
    monkeypatch.setattr(mod, "_MANAGED", managed)
    return mod, prefix, system_gitconfig, managed


def git_file_config(config: str | Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "config", "--file", str(config), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_fleet_apply_provisions_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, prefix, system_gitconfig, managed = fleet_apply(tmp_path, monkeypatch)
    rc = mod.main(["install", "--fleet", "--apply", "--prefix", str(prefix)])
    assert rc == 0
    assert (prefix / "sediment-hooks.pyz").exists()
    hook = (prefix / "git-template" / "hooks" / "post-commit").read_text()
    assert f'"{prefix}/sediment-hooks.pyz" stamp' in hook
    out = git_file_config(system_gitconfig, "--get", "init.templateDir")
    assert out.stdout.strip() == f"{prefix}/git-template"
    settings = json.loads(managed.read_text())
    [block] = settings["hooks"]["PostToolUse"]
    assert block["matcher"] == mod.CLAUDE_MATCHER
    assert (
        f'"{prefix}/sediment-hooks.pyz" mark --tool claude-code'
        in (block["hooks"][0]["command"])
    )


def test_fleet_apply_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, prefix, _system_gitconfig, managed = fleet_apply(tmp_path, monkeypatch)
    args = ["install", "--fleet", "--apply", "--prefix", str(prefix)]
    assert mod.main(args) == 0
    assert mod.main(args) == 0
    settings = json.loads(managed.read_text())
    assert len(settings["hooks"]["PostToolUse"]) == 1


def test_fleet_apply_refuses_foreign_template_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    # A pre-existing init.templateDir belongs to someone else — never clobber.
    mod, prefix, system_gitconfig, _ = fleet_apply(tmp_path, monkeypatch)
    git_file_config(system_gitconfig, "init.templateDir", "/somewhere/else")
    rc = mod.main(["install", "--fleet", "--apply", "--prefix", str(prefix)])
    assert rc == 1
    assert "not overwritten" in capsys.readouterr().err
    out = git_file_config(system_gitconfig, "--get", "init.templateDir")
    assert out.stdout.strip() == "/somewhere/else"


def test_fleet_apply_updates_stale_prefix_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Re-apply with a new --prefix must rewrite the managed-settings command;
    # "already present" would leave a hook invoking the deleted old prefix,
    # silently killing notes attribution behind `|| true`.
    mod, _, system_gitconfig, managed = fleet_apply(tmp_path, monkeypatch)
    old_prefix = tmp_path / "opt" / "old"
    new_prefix = tmp_path / "opt" / "new"
    assert mod.main(["install", "--fleet", "--apply", "--prefix", str(old_prefix)]) == 0
    assert mod.main(["install", "--fleet", "--apply", "--prefix", str(new_prefix)]) == 0
    settings = json.loads(managed.read_text())
    [block] = settings["hooks"]["PostToolUse"]  # updated in place, not duplicated
    [hook] = block["hooks"]
    assert str(new_prefix) in hook["command"]
    assert str(old_prefix) not in hook["command"]
    # init.templateDir repointed too: the old value carried our marker block
    out = git_file_config(system_gitconfig, "--get", "init.templateDir")
    assert out.stdout.strip() == f"{new_prefix}/git-template"


def test_fleet_apply_stops_before_config_when_hook_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    # A refused (non-sh) hook in the prefix template dir must abort --apply
    # BEFORE init.templateDir is wired: pointing the system gitconfig at a
    # template dir carrying a foreign hook would activate it on every clone.
    mod, prefix, system_gitconfig, _ = fleet_apply(tmp_path, monkeypatch)
    hooks_dir = prefix / "git-template" / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "post-commit").write_text("#!/usr/bin/env python3\nprint('x')\n")
    rc = mod.main(["install", "--fleet", "--apply", "--prefix", str(prefix)])
    assert rc == 1
    assert "bundle incomplete" in capsys.readouterr().err
    out = git_file_config(system_gitconfig, "--get", "init.templateDir")
    assert out.stdout.strip() == ""  # never wired


def test_fleet_apply_refuses_corrupt_managed_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    mod, prefix, _, managed = fleet_apply(tmp_path, monkeypatch)
    managed.parent.mkdir(parents=True)
    corrupt = '{"hooks": {,}'
    managed.write_text(corrupt)
    rc = mod.main(["install", "--fleet", "--apply", "--prefix", str(prefix)])
    assert rc == 1
    assert "NOT installed" in capsys.readouterr().err
    assert managed.read_text() == corrupt  # untouched


def test_install_uninstall_survive_non_string_command_in_config(tmp_path: Path) -> None:
    # A malformed-but-parseable agent config (a hook whose command is null)
    # must not crash install/uninstall — the installer is best-effort.
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {"hooks": {"PostToolUse": [{"hooks": [{"type": "command"}]}]}}
        )  # a hook dict with no (→ null-like) command
    )
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")}

    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    assert result.returncode == 0
    assert "Traceback" not in result.stderr
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    # our entry was added alongside the pre-existing foreign hook
    assert any(
        "mark --tool claude-code" in h.get("command", "")
        for b in settings["hooks"]["PostToolUse"]
        for h in b["hooks"]
        if isinstance(h.get("command"), str)
    )

    result = run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)
    assert result.returncode == 0
    assert "Traceback" not in result.stderr


def test_transcripts_flag_installs_session_end_hook(tmp_path: Path) -> None:
    # Opt-in only (ADR 0007): the default install must never add the
    # SessionEnd extractor — it ships edit text pairs, a different privacy
    # class than the stamper's session-id-only hooks.
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    codex_home = tmp_path / "cx"
    codex_home.mkdir()
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(codex_home)}
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert "SessionEnd" not in settings["hooks"]

    result = run_cli(["install", str(repo), "--transcripts"], cwd=repo, extra_env=env)
    assert result.returncode == 0
    assert "transcript hook (SessionEnd): added" in result.stdout
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    [block] = settings["hooks"]["SessionEnd"]
    [hook] = block["hooks"]
    assert "-m sediment_cli.transcript" in hook["command"]
    assert hook["command"].endswith("transcript --agent claude-code || true")
    codex = json.loads((codex_home / "hooks.json").read_text())
    [codex_block] = codex["hooks"]["SessionEnd"]
    [codex_hook] = codex_block["hooks"]
    assert "-m sediment_cli.transcript" in codex_hook["command"]
    assert codex_hook["command"].endswith("transcript --agent codex || true")

    # uninstall --agents removes the transcript entry along with the marks.
    run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["hooks"]["SessionEnd"] == []
    codex = json.loads((codex_home / "hooks.json").read_text())
    assert codex["hooks"]["SessionEnd"] == []
    assert not any(
        "sediment" in h.get("command", "")
        for blocks in settings["hooks"].values()
        for b in blocks
        for h in b.get("hooks", [])
    )


def test_transcript_install_preserves_a_foreign_transcript_hook(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    foreign = 'python3 "/opt/another-tool/transcript.py" --archive'
    settings_path = home / ".claude" / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionEnd": [{"hooks": [{"type": "command", "command": foreign}]}]
                }
            }
        )
    )
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")}

    result = run_cli(["install", str(repo), "--transcripts"], cwd=repo, extra_env=env)

    assert result.returncode == 0
    settings = json.loads(settings_path.read_text())
    commands = [
        hook["command"]
        for block in settings["hooks"]["SessionEnd"]
        for hook in block["hooks"]
    ]
    assert foreign in commands
    assert any("sediment" in command for command in commands if command != foreign)


def test_transcript_uninstall_preserves_a_foreign_transcript_hook(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    foreign = 'python3 "/opt/another-tool/transcript.py" --archive'
    settings_path = home / ".claude" / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionEnd": [{"hooks": [{"type": "command", "command": foreign}]}]
                }
            }
        )
    )
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")}

    result = run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)

    assert result.returncode == 0
    settings = json.loads(settings_path.read_text())
    assert len(settings["hooks"]["SessionEnd"]) == 1
    [block] = settings["hooks"]["SessionEnd"]
    [hook] = block["hooks"]
    assert hook["command"] == foreign


def test_transcripts_flag_rejected_with_fleet(tmp_path: Path) -> None:
    result = run_cli(["install", "--fleet", "--transcripts"], cwd=tmp_path)
    assert result.returncode == 1
    assert "--transcripts" in result.stderr


# doctor: one test per failure class, each built as the real broken state
# rather than a mocked one. Every test pins HOME, CODEX_HOME and both git
# config scopes into tmp_path: doctor reads the developer's real agent configs
# and real git config otherwise, which would make these tests pass or fail
# depending on whose machine ran them.


def doctor_env(home: Path) -> dict[str, str]:
    return {
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        # Empty, nonexistent files: git treats a missing config file as empty,
        # so init.templateDir is unset unless a test sets it.
        "GIT_CONFIG_GLOBAL": str(home / "gitconfig-global"),
        "GIT_CONFIG_SYSTEM": str(home / "gitconfig-system"),
    }


def doctor(
    cwd: Path, home: Path, *args: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return run_cli(
        ["doctor", *args], cwd=cwd, extra_env={**doctor_env(home), **(extra_env or {})}
    )


def findings(result: subprocess.CompletedProcess) -> dict[str, str]:
    """Findings keyed by check name, so a test asserts on the check it is
    about and stays insensitive to the order or the presence of others."""
    out = {}
    for line in result.stdout.splitlines():
        if ": " not in line or line.split(maxsplit=1)[0] not in ("ok", "FAIL", "info"):
            continue
        status, rest = line.split(maxsplit=1)
        check, _, detail = rest.partition(": ")
        out[check] = f"{status} {detail}"
    return out


def installed_repo(
    tmp_path: Path, home: Path, name: str = "r", *, env: bool = False
) -> Path:
    """A repo in the state a correct install leaves: post-commit hook and agent
    hook entries under the fixture HOME.

    Creates the agent config directories so the presence gate lets the
    per-agent installers through."""
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    (home / ".cursor").mkdir(parents=True, exist_ok=True)
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    repo = make_repo(tmp_path / name)
    # These fixtures exercise hook structure without capture enrollment.
    result = run_cli(
        ["install", str(repo), *([] if env else ["--no-env"])],
        cwd=repo,
        extra_env=doctor_env(home),
    )
    assert result.returncode == 0, result.stderr
    return repo


def test_doctor_passes_on_a_correct_install(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    result = doctor(repo, home, str(repo))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL" not in result.stdout
    found = findings(result)
    assert found[f"hooks[{repo}]"].startswith("ok")


def test_doctor_reports_missing_agent_hook_entries(tmp_path: Path) -> None:
    # The agent is on this machine but install never ran: no agent entry
    # means no session is ever marked, and nothing downstream can notice.
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    repo = make_repo(tmp_path / "r")
    result = doctor(repo, home)
    assert result.returncode == 1
    codex = findings(result)["codex hook"]
    assert codex.startswith("FAIL")
    assert "mark --tool codex" in codex and "run install" in codex


def test_doctor_reports_cursor_absent_healthy_malformed_and_stale(
    tmp_path: Path,
) -> None:
    absent_home = tmp_path / "absent-home"
    absent_home.mkdir()
    repo = make_repo(tmp_path / "r")
    absent = doctor(repo, absent_home)
    assert findings(absent)["cursor hooks"].startswith("info")

    home = tmp_path / "home"
    installed_repo(tmp_path, home, name="installed")
    healthy = doctor(repo, home)
    assert findings(healthy)["cursor hooks"].startswith("ok")

    path = home / ".cursor" / "hooks.json"
    path.write_text("{not json")
    malformed = doctor(repo, home)
    assert malformed.returncode == 1
    assert "not valid JSON" in findings(malformed)["cursor hooks"]

    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "postToolUse": [
                        {
                            "command": '"/deleted/sediment" cursor-hook || true',
                            "matcher": "Write",
                        }
                    ],
                    "postToolUseFailure": [
                        {
                            "command": '"/deleted/sediment" cursor-hook || true',
                            "matcher": "Write",
                        }
                    ],
                    "afterTabFileEdit": [
                        {"command": '"/deleted/sediment" cursor-hook || true'}
                    ],
                },
            }
        )
    )
    stale = doctor(repo, home)
    assert stale.returncode == 1
    assert "does not exist" in findings(stale)["cursor hooks"]


def test_doctor_reports_missing_cursor_bundle_without_rebuilding_it(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    bundle = home / ".sediment" / capture.HOOK_BUNDLE_FILENAME
    bundle.unlink()

    result = doctor(repo, home)

    assert result.returncode == 1
    assert "does not exist" in findings(result)["cursor hooks"]
    assert not bundle.exists()


def test_doctor_rejects_cursor_hook_with_obsolete_arguments(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    path = home / ".cursor" / "hooks.json"
    config = json.loads(path.read_text())
    config["hooks"]["postToolUse"][0]["command"] += " --obsolete"
    path.write_text(json.dumps(config))

    result = doctor(repo, home)

    assert result.returncode == 1
    assert "stale command" in findings(result)["cursor hooks"]


@pytest.mark.parametrize(
    "invalid_entry",
    [None, {}, {"command": 7}, {"command": "foreign", "matcher": 7}],
)
def test_doctor_rejects_invalid_cursor_hook_entries(
    tmp_path: Path, invalid_entry: object
) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    path = home / ".cursor" / "hooks.json"
    config = json.loads(path.read_text())
    config["hooks"]["postToolUse"].append(invalid_entry)
    path.write_text(json.dumps(config))

    result = doctor(repo, home)

    assert result.returncode == 1
    assert "invalid postToolUse entry" in findings(result)["cursor hooks"]


def test_cursor_install_write_failure_is_fail_soft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = capture
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        mod,
        "_write_json_atomic",
        lambda _path, _data: (_ for _ in ()).throw(PermissionError("secret")),
    )

    status = mod._agents()[2].edit()

    assert status == "skipped"
    warning = capsys.readouterr().err
    assert "cursor hooks NOT installed" in warning
    assert "PermissionError" in warning
    assert "secret" not in warning


def test_cursor_uninstall_write_failure_is_fail_soft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = capture
    home = tmp_path / "home"
    cursor_dir = home / ".cursor"
    cursor_dir.mkdir(parents=True)
    path = cursor_dir / "hooks.json"
    original = {
        "version": 1,
        "hooks": {
            event: [
                dict(
                    command=mod._script_invocation("cursor-hook"),
                    **({"matcher": matcher} if matcher else {}),
                )
            ]
            for event, matcher in attribution._CURSOR_HOOKS.items()
        },
    }
    path.write_text(json.dumps(original))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        mod,
        "_write_json_atomic",
        lambda _path, _data: (_ for _ in ()).throw(PermissionError("secret")),
    )

    removed = mod._agents()[2].edit("remove") == "removed"

    assert removed is False
    assert json.loads(path.read_text()) == original
    warning = capsys.readouterr().err
    assert "cursor hook entries NOT removed" in warning
    assert "PermissionError" in warning
    assert "secret" not in warning


def test_install_no_agents_help_names_every_supported_agent(tmp_path: Path) -> None:
    result = run_cli(["install", "--help"], cwd=tmp_path)

    assert result.returncode == 0
    assert "Claude Code, Codex, Cursor, and pi" in " ".join(result.stdout.split())


def test_doctor_names_a_provider_that_the_server_would_decline(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    name = f"repository[{repo}]"
    assert findings(doctor(repo, home, str(repo)))[name].startswith("ok")
    git(repo, "config", "sediment.repositoryProvider", "gitlab")
    finding = findings(doctor(repo, home, str(repo)))[name]
    assert finding.startswith("info")
    assert "gitlab is unsupported" in finding and "github" in finding


def test_doctor_does_not_fail_for_an_agent_this_machine_lacks(tmp_path: Path) -> None:
    # install skips an undetected agent, so doctor must not call the
    # same machine broken — otherwise every Codex-less laptop exits 1 and
    # the quickstart has no verification step that can pass.
    home = tmp_path / "home"
    home.mkdir()
    repo = make_repo(tmp_path / "r")
    result = doctor(repo, home)
    # Codex only: the claude-code check also reads an MDM-managed path
    # outside HOME, so its verdict is machine-dependent.
    codex = findings(result)["codex hook"]
    assert codex.startswith("info"), codex
    assert "not detected" in codex


def test_doctor_finds_claude_entry_in_managed_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fleet machine has no per-user ~/.claude/settings.json — the entry is
    # in the MDM-managed file. Calling that machine unhooked would send an
    # operator chasing a working install. In-process so the managed path can
    # be redirected off the real /Library or /etc location.
    mod = capture
    home = tmp_path / "home"
    managed = tmp_path / "managed" / "managed-settings.json"
    managed.parent.mkdir(parents=True)
    archive = mod.build_hooks_zipapp(tmp_path / mod.HOOK_BUNDLE_FILENAME)
    managed.write_text(
        json.dumps(
            {
                "hooks": {
                    "PostToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f'python3 "{archive}" '
                                    "mark --tool claude-code || true",
                                }
                            ]
                        }
                    ]
                }
            }
        )
    )
    monkeypatch.setattr(mod, "_MANAGED", managed)
    monkeypatch.setenv("HOME", str(home))
    finding = mod._agents()[0].check()
    assert finding[0] == mod.DOCTOR_OK
    assert str(managed) in finding[2]


def test_doctor_flags_unparseable_agent_config(tmp_path: Path) -> None:
    # install refuses to touch a config that does not parse and says so once,
    # on stderr, at install time. doctor is the only thing that can say it
    # later — reporting "absent" here would suggest a fix that will not work.
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "hooks.json").write_text("{not json")
    repo = make_repo(tmp_path / "r")
    result = doctor(repo, home)
    assert result.returncode == 1
    assert "not valid JSON" in findings(result)["codex hook"]


def test_doctor_explains_missing_commit_identity_without_printing_remote(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    repo = make_repo(tmp_path / "repo", repo_slug="", repository_id=None)
    git(
        repo,
        "remote",
        "add",
        "origin",
        "https://private-token@github.com/acme/widget.git",
    )
    result = doctor(repo, home, ".")
    assert "repositoryId" in findings(result)[f"repository[{repo}]"]
    assert "private-token" not in result.stdout + result.stderr


def test_doctor_flags_repo_with_no_hooks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = make_repo(tmp_path / "r")
    result = doctor(repo, home, str(repo))
    assert result.returncode == 1
    hooks = findings(result)[f"hooks[{repo}]"]
    assert hooks.startswith("FAIL")
    assert "post-commit missing" in hooks


def test_doctor_flags_hook_pointing_at_a_moved_script(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    hook = repo / ".git" / "hooks" / "post-commit"
    moved = tmp_path / "moved-checkout" / "sediment-hooks.pyz"
    text = hook.read_text()
    bundle = capture._referenced_script(text)
    assert bundle is not None
    hook.write_text(text.replace(str(bundle), str(moved)))
    result = doctor(repo, home, str(repo))
    assert result.returncode == 1
    assert "does not exist" in findings(result)[f"hooks[{repo}]"]


def test_doctor_flags_foreign_template_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    foreign = tmp_path / "someone-elses-template"
    (foreign / "hooks").mkdir(parents=True)
    (foreign / "hooks" / "post-commit").write_text("#!/bin/sh\necho hi\n")
    repo = make_repo(tmp_path / "r")
    global_config = doctor_env(home)["GIT_CONFIG_GLOBAL"]
    git_file_config(global_config, "init.templateDir", str(foreign))
    result = doctor(repo, home)
    assert result.returncode == 1
    fleet = findings(result)["fleet template"]
    assert fleet.startswith("FAIL")
    assert "not sediment's" in fleet


def test_doctor_unset_template_dir_is_not_a_failure(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    result = doctor(repo, home, str(repo))
    assert result.returncode == 0
    assert findings(result)["fleet template"].startswith("info")


def test_doctor_unreadable_fleet_bundle_degrades_not_tracebacks(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    out = tmp_path / "bundle"
    prefix = tmp_path / "deployed"
    emit = run_cli(
        ["install", "--fleet", "--out", str(out), "--prefix", str(prefix)],
        cwd=tmp_path,
    )
    assert emit.returncode == 0, emit.stderr
    shutil.copytree(out, prefix)
    deployed_bundle = prefix / "sediment-hooks.pyz"
    deployed_bundle.chmod(0o000)
    global_config = doctor_env(home)["GIT_CONFIG_GLOBAL"]
    git_file_config(global_config, "init.templateDir", str(prefix / "git-template"))
    try:
        result = doctor(tmp_path, home)
    finally:
        deployed_bundle.chmod(0o644)
    assert "Traceback" not in result.stderr
    fleet = findings(result)["fleet template"]
    assert fleet.startswith("info")
    assert "could not read" in fleet


def test_doctor_never_infers_consumption_from_marker_age(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    marker_file(repo).write_text(
        json.dumps(
            {
                "tool": "claude-code",
                "session_id": "sess-stale",
                "stamped_at": "2020-01-01T00:00:00+00:00",
            }
        )
        + "\n"
    )
    result = doctor(repo, home, str(repo))
    assert result.returncode == 0
    assert "info 1 pending generation" in findings(result)[f"markers[{repo}]"]


def test_doctor_summarizes_log_misses_without_failing(tmp_path: Path) -> None:
    # The log is history, and the live checks decide the verdict: failing on
    # it would keep doctor red long after the cause was fixed. Its value is
    # naming the unhooked repos nobody passed on the command line.
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    attribution_log(repo).write_text(
        "\n".join(
            json.dumps(entry)
            for entry in (
                {
                    "at": "2026-08-01T00:00:00+00:00",
                    "event": "unhooked-repo",
                    "git_dir": "/elsewhere/clone/.git",
                },
                {
                    "at": "2026-08-02T00:00:00+00:00",
                    "event": "stamp_delivery_failed",
                    "sha": "a" * 40,
                },
                {"at": "2026-08-03T00:00:00+00:00", "event": "observation-delivered"},
            )
        )
        + "\n"
    )
    result = doctor(repo, home, str(repo))
    assert result.returncode == 0, result.stdout
    log = findings(result)["attribution log"]
    assert log.startswith("info")
    assert "1 unhooked-repo" in log and "1 stamp_delivery_failed" in log
    assert "/elsewhere/clone/.git" in log  # the actionable half
    assert "observation-delivered" not in log  # a success, not a miss


def test_doctor_flags_a_path_that_is_not_a_repo(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    result = doctor(tmp_path, home, str(plain))
    assert result.returncode == 1
    assert findings(result)[f"repo[{plain}]"].startswith("FAIL")


def test_doctor_with_no_repo_args_runs_machine_checks_only(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = installed_repo(tmp_path, home)
    result = doctor(repo, home)
    assert result.returncode == 0, result.stdout
    assert set(findings(result)) == {
        "claude-code hook",
        "claude-code transcript hook",
        "claude-code snapshot hook",
        "claude-code post-edit snapshot hook",
        "codex hook",
        "codex transcript hook",
        "cursor hooks",
        "pi extension",  # info on machines without pi; never a verdict there
        "fleet template",
        "attribution log",
        "server",  # info when not logged in
        "capture endpoint",  # info when dedicated hook delivery is unset
        "delivery",  # info when durable delivery is not enrolled
    }


def _pi_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    (home / ".pi" / "agent").mkdir(parents=True)
    return {"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")}


def _pi_settings(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".pi" / "agent" / "settings.json"


def test_install_registers_pi_extension(tmp_path: Path) -> None:
    env = _pi_env(tmp_path)
    repo = make_repo(tmp_path / "r")
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    assert result.returncode == 0
    settings = json.loads(_pi_settings(tmp_path).read_text())
    [entry] = settings["extensions"]
    assert Path(entry).parent.name == "shims"
    assert Path(entry).name == "pi"
    assert Path(entry).is_dir()  # points at the real shim, not a stale path
    # Idempotent: a second install must not duplicate the entry.
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    assert json.loads(_pi_settings(tmp_path).read_text())["extensions"] == [entry]


def test_install_pi_preserves_foreign_settings(tmp_path: Path) -> None:
    env = _pi_env(tmp_path)
    _pi_settings(tmp_path).write_text(
        json.dumps({"extensions": ["/other/ext.ts"], "theme": "dark"})
    )
    repo = make_repo(tmp_path / "r")
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    settings = json.loads(_pi_settings(tmp_path).read_text())
    assert settings["theme"] == "dark"
    assert settings["extensions"][0] == "/other/ext.ts"  # foreign entry kept
    assert len(settings["extensions"]) == 2


def test_install_pi_refuses_corrupt_settings(tmp_path: Path) -> None:
    env = _pi_env(tmp_path)
    corrupt = '{"extensions": [",}'
    _pi_settings(tmp_path).write_text(corrupt)
    repo = make_repo(tmp_path / "r")
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    assert result.returncode == 0  # git hooks still install
    assert "NOT installed" in result.stderr
    assert _pi_settings(tmp_path).read_text() == corrupt  # untouched


def test_install_pi_skips_non_list_extensions(tmp_path: Path) -> None:
    env = _pi_env(tmp_path)
    original = json.dumps({"extensions": "oops"})
    _pi_settings(tmp_path).write_text(original)
    repo = make_repo(tmp_path / "r")
    result = run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    assert result.returncode == 0
    assert "NOT installed" in result.stderr
    assert _pi_settings(tmp_path).read_text() == original


def test_uninstall_agents_removes_pi_entry(tmp_path: Path) -> None:
    env = _pi_env(tmp_path)
    _pi_settings(tmp_path).write_text(json.dumps({"extensions": ["/other/ext.ts"]}))
    repo = make_repo(tmp_path / "r")
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    result = run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)
    assert result.returncode == 0
    extensions = json.loads(_pi_settings(tmp_path).read_text())["extensions"]
    assert extensions == ["/other/ext.ts"]  # ours gone, foreign kept


def test_doctor_pi_extension(tmp_path: Path) -> None:
    env = _pi_env(tmp_path)
    repo = make_repo(tmp_path / "r")

    def pi_line() -> str:
        result = run_cli(["doctor", str(repo)], cwd=repo, extra_env=env)
        return next(
            line for line in result.stdout.splitlines() if "pi extension" in line
        )

    assert pi_line().startswith("FAIL")  # pi present, extension not registered
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    assert pi_line().startswith("ok")


def test_doctor_pi_not_detected_is_info_not_fail(tmp_path: Path) -> None:
    # pi is an opt-in second harness: a machine without it must not go red.
    env = {"HOME": str(tmp_path / "home"), "CODEX_HOME": str(tmp_path / "cx")}
    (tmp_path / "home").mkdir()
    result = run_cli(["doctor"], cwd=tmp_path, extra_env=env)
    line = next(line for line in result.stdout.splitlines() if "pi extension" in line)
    assert line.startswith("info")


def test_doctor_pi_missing_packaged_extension_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing extension cannot pass enrollment on a machine with pi."""
    module = capture
    settings = tmp_path / ".pi" / "agent" / "settings.json"
    settings.parent.mkdir(parents=True)
    shim = tmp_path / "checkout" / "shims" / "pi"
    settings.write_text(json.dumps({"extensions": [str(shim)]}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))

    shim.mkdir(parents=True)
    (shim / "index.ts").touch()
    monkeypatch.setattr(module, "_PI_PATHS", (shim,))
    assert module._agents()[3].check()[0] == module.DOCTOR_OK

    (shim / "index.ts").unlink()
    status, check, detail = module._agents()[3].check()
    assert status == module.DOCTOR_FAIL
    assert check == "pi extension"
    assert "reinstall" in detail


def test_mark_accepts_pi_tool(tmp_path: Path) -> None:
    # The pi shim fires `mark --tool pi`; argparse must accept it —
    # the live-pi e2e caught exit 2 here, silently swallowing every mark.
    repo = make_repo(tmp_path / "r")
    mark(repo, tool="pi", session="sess-pi")
    [entry] = marker_file(repo).read_text().splitlines()
    assert json.loads(entry)["tool"] == "pi"


def test_script_invocation_prefers_installed_sediment(tmp_path, monkeypatch) -> None:
    mod = capture
    exe = tmp_path / "bin" / "sediment"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(mod.os, "get_exec_path", lambda: [str(exe.parent)])
    assert mod._script_invocation("mark --tool pi") == f'"{exe}" mark --tool pi || true'


def test_script_invocation_skips_venv_shims(tmp_path, monkeypatch) -> None:
    # A worktree venv is the deleted-checkout rot this feature ends — its
    # shim must never be embedded even when it is first on PATH.
    mod = capture
    venv_root = tmp_path / "custom-env"
    venv_exe = venv_root / "bin" / "sediment"
    venv_exe.parent.mkdir(parents=True)
    (venv_root / "pyvenv.cfg").write_text("home = /usr\n")
    venv_exe.write_text("#!/bin/sh\n")
    venv_exe.chmod(0o755)
    monkeypatch.setattr(mod.os, "get_exec_path", lambda: [str(venv_exe.parent)])
    invocation = mod._script_invocation("stamp")
    assert str(venv_exe) not in invocation  # never the foreign venv shim
    assert "sediment-hooks.pyz" in invocation


def test_script_invocation_skips_venv_nested_under_sys_prefix(
    tmp_path, monkeypatch
) -> None:
    mod = capture
    prefix = tmp_path / "usr"
    nested = prefix / "src" / "app" / ".venv"
    venv_exe = nested / "bin" / "sediment"
    venv_exe.parent.mkdir(parents=True)
    (nested / "pyvenv.cfg").write_text("home = /usr\n")
    venv_exe.write_text("#!/bin/sh\n")
    venv_exe.chmod(0o755)
    monkeypatch.setattr(mod.sys, "prefix", str(prefix))
    monkeypatch.setattr(mod.os, "get_exec_path", lambda: [str(venv_exe.parent)])
    invocation = mod._script_invocation("stamp")
    assert str(venv_exe) not in invocation
    assert "sediment-hooks.pyz" in invocation


def test_mark_tools_match_agent_harness_without_copilot() -> None:
    from sediment_core import AgentHarness

    expected = tuple(
        sorted(h.value for h in AgentHarness if h is not AgentHarness.COPILOT)
    )
    assert tuple(sorted(attribution._MARK_TOOLS)) == expected


def _login_config(home: Path, url: str = "http://127.0.0.1:8000") -> None:
    cfg_dir = home / ".sediment"
    client.CONFIG_PATH = cfg_dir / "config.json"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "current": url,
                "servers": {
                    url: {
                        "token": "operator-405",
                        "org_id": "acme",
                        "capture_token": "tok-405",
                        "capture_authority": "ingest:client",
                        "capture_client_id": "developer",
                    }
                },
            }
        )
    )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    "failure", ["encoding", "permissions", "sync", "replace", "interrupt"]
)
def test_private_write_failure_preserves_original(
    tmp_path, monkeypatch, existing, failure
):
    mod = capture
    path = tmp_path / "private.config.toml"
    original = b'# preserve bytes\r\nmodel="custom"\r\n'
    if existing:
        path.write_bytes(original)
        path.chmod(0o640)
    content = "replacement"
    error = OSError
    if failure == "encoding":
        content += "\ud800"
        error = UnicodeError
    else:
        if failure == "interrupt":
            error = KeyboardInterrupt

        def fail(*args):
            raise error("injected failure")

        operation = {
            "permissions": "fchmod",
            "sync": "fsync",
            "replace": "replace",
            "interrupt": "fsync",
        }[failure]
        monkeypatch.setattr(mod.os, operation, fail)

    with pytest.raises(error):
        mod.client.write_private_config(path, content)

    if existing:
        assert path.read_bytes() == original
        assert path.stat().st_mode & 0o777 == 0o640
    else:
        assert not path.exists()
    assert list(tmp_path.iterdir()) == ([path] if existing else [])


@pytest.mark.parametrize("managed", [False, True])
def test_codex_profile_symlink_cleanup_is_selective(
    tmp_path, monkeypatch, capsys, managed
):
    mod = capture
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    directory = tmp_path / ".codex"
    directory.mkdir()
    target = tmp_path / "original.toml"
    original = 'model="custom"\n'
    if managed:
        original += f'{mod._CODEX_OTEL_BEGIN}\n[otel]\nenvironment="sediment"\n{mod._CODEX_OTEL_END}\n'
    target.write_text(original)
    target.chmod(0o600)
    link = directory / "linked.config.toml"
    link.symlink_to(target)

    assert mod._uninstall_codex_profiles() is not managed

    assert link.is_symlink()
    assert target.read_text() == original
    assert target.stat().st_mode & 0o777 == 0o600
    output = capsys.readouterr()
    assert ("skipped" in output.err) is managed
    assert not output.out


@pytest.mark.parametrize("target_exists", [False, True])
def test_private_write_refuses_existing_symlink(tmp_path, target_exists):
    mod = capture
    target = tmp_path / "owned-elsewhere"
    original = b"# preserve the target bytes\n"
    if target_exists:
        target.write_bytes(original)
        target.chmod(0o640)
    path = tmp_path / "private-config"
    path.symlink_to(target)

    with pytest.raises(ValueError, match="symbolic link"):
        mod.client.write_private_config(path, "replacement")

    assert path.is_symlink()
    assert path.readlink() == target
    if target_exists:
        assert target.read_bytes() == original
        assert target.stat().st_mode & 0o777 == 0o640
    else:
        assert not target.exists()
    assert set(tmp_path.iterdir()) == ({path, target} if target_exists else {path})


@pytest.mark.parametrize(
    "relative_path", [".sediment/env.sh", ".config/fish/conf.d/sediment.fish"]
)
@pytest.mark.parametrize("target_exists", [False, True])
def test_install_refuses_environment_symlink_without_replacing_it(
    tmp_path, relative_path, target_exists
):
    home = tmp_path / "home"
    _login_config(home)
    target = home / "externally-managed-env"
    original = b"# preserve externally managed configuration\n"
    if target_exists:
        target.write_bytes(original)
        target.chmod(0o640)
    path = home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    repo = make_repo(tmp_path / "repo")

    result = run_cli(
        ["install", str(repo)],
        cwd=repo,
        extra_env={**doctor_env(home), "SEDIMENT_URL": "http://127.0.0.1:8000"},
    )

    assert result.returncode == 1
    assert "symbolic link" in result.stderr
    assert "Traceback" not in result.stderr
    assert "tok-405" not in result.stdout + result.stderr
    assert path.is_symlink()
    assert path.readlink() == target
    if target_exists:
        assert target.read_bytes() == original
        assert target.stat().st_mode & 0o777 == 0o640
    else:
        assert not target.exists()
    assert not list(path.parent.glob(f".{path.name}.*.tmp"))


@pytest.mark.parametrize("operation", ["install", "uninstall"])
def test_codex_profile_edit_failure_keeps_user_content(
    tmp_path, monkeypatch, operation
):
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    _login_config(tmp_path)
    path = tmp_path / ".codex" / "pilot.config.toml"
    path.parent.mkdir()
    path.write_text('model="custom"\n# keep this comment\n')
    if operation == "uninstall":
        mod._install_codex_profile("pilot")
    path.chmod(0o600)
    original = path.read_bytes()

    def fail(fd, mode):
        raise OSError("injected failure")

    monkeypatch.setattr(mod.os, "fchmod", fail)
    if operation == "install":
        with pytest.raises(OSError):
            mod._install_codex_profile("pilot")
    else:
        assert mod._uninstall_codex_profiles() is False

    assert path.read_bytes() == original
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(path.parent.iterdir()) == [path]


def test_env_wiring_writes_0600_files_with_the_runbook_block(
    tmp_path, monkeypatch, capsys
) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    _login_config(tmp_path)
    mod.cmd_install_env("developer")
    assert "restart running agent sessions" in capsys.readouterr().out
    sh = tmp_path / ".sediment" / "env.sh"
    fish = tmp_path / ".config" / "fish" / "conf.d" / "sediment.fish"
    for f in (sh, fish):
        assert os.stat(f).st_mode & 0o777 == 0o600
    body = sh.read_text()
    assert "export OTEL_LOGS_EXPORTER=otlp" in body
    assert "export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:8000" in body
    assert "'Authorization=Bearer tok-405'" in body
    assert "export SEDIMENT_INGEST_TOKEN=tok-405" in body
    assert "export OTEL_RESOURCE_ATTRIBUTES=user.id=developer" in body
    assert "ANTHROPIC" not in body  # gateway routing is operator-distributed
    assert "set -gx OTEL_LOGS_EXPORTER otlp" in fish.read_text()
    assert "set -gx SEDIMENT_INGEST_TOKEN tok-405" in fish.read_text()


def test_env_wiring_profile_block_is_idempotent(tmp_path, monkeypatch) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    _login_config(tmp_path)
    profile = tmp_path / ".zprofile"
    profile.write_text("# mine\n")
    mod.cmd_install_env(None)
    mod.cmd_install_env(None)
    content = profile.read_text()
    assert content.count(mod.ENV_BLOCK_BEGIN) == 1
    assert content.startswith("# mine\n")


def test_env_wiring_skips_when_not_logged_in(tmp_path, monkeypatch, capsys) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    mod.cmd_install_env(None)
    assert "capture credential is absent" in capsys.readouterr().out
    assert not (tmp_path / ".sediment" / "env.sh").exists()


def test_unwire_env_removes_files_and_blocks(tmp_path, monkeypatch, capsys) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    _login_config(tmp_path)
    profile = tmp_path / ".profile"
    profile.write_text("keep me\n")
    mod.cmd_install_env(None)
    repo = make_repo(tmp_path / "repo")
    assert mod.main(["uninstall", str(repo), "--agents"]) == 0
    output = capsys.readouterr().out
    assert "env.sh" in output and "sediment.fish" in output and ".profile" in output
    assert not (tmp_path / ".config/fish/conf.d/sediment.fish").exists()
    assert profile.read_text() == "keep me\n"
    assert not (tmp_path / ".sediment" / "env.sh").exists()


def _respond(monkeypatch, body):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, content=body)

    monkeypatch.setattr(client, "_transport", httpx.MockTransport(handle))
    return requests


def _session_dossier(repo: str, sha: str) -> bytes:
    return json.dumps(
        {
            "found": True,
            "session_id": "sess-doctor",
            "omitted_events": 0,
            "timeline": [],
            "attributed_commits": [
                {
                    "repo": repo,
                    "commit_sha": sha,
                    "session_commit_observation_ids": ["obs-1"],
                }
            ],
        }
    ).encode()


def _commit_observation_finding(findings: list) -> tuple[str, str, str]:
    return next(item for item in findings if item[1] == "commit Session observation")


def test_doctor_session_observation_requires_the_current_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = capture
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _login_config(home)
    repo = make_repo(tmp_path / "r", repo_slug="acme/widget")
    sha = git(repo, "rev-parse", "HEAD")

    def check(body: bytes) -> tuple[str, str, str]:
        _respond(monkeypatch, body)
        findings = list(
            mod._doctor_session_evidence(
                repo, "claude-code", "sess-doctor", False, False
            )
        )
        return _commit_observation_finding(findings)

    matched = check(_session_dossier("acme/widget", sha))
    assert matched[0] == mod.DOCTOR_OK
    assert matched[2] == "observed for HEAD"
    foreign = check(_session_dossier("other/fork", sha))
    assert foreign[0] == mod.DOCTOR_FAIL
    assert foreign[2] == "missing for HEAD in this Session"

    unresolved = make_repo(tmp_path / "bare", repo_slug="")
    bare_sha = git(unresolved, "rev-parse", "HEAD")
    _respond(monkeypatch, _session_dossier("other/fork", bare_sha))
    findings = list(
        mod._doctor_session_evidence(
            unresolved, "claude-code", "sess-doctor", False, False
        )
    )
    status, _check, detail = _commit_observation_finding(findings)
    assert status == mod.DOCTOR_OK
    assert detail == "observed for HEAD"


def test_doctor_server_ok_and_skew(tmp_path, monkeypatch) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    _login_config(tmp_path)
    requests = _respond(
        monkeypatch,
        b'{"org_id":"acme","version":"9.9.9","authority":"operator","client_id":"alice"}',
    )
    status, check, detail = mod._doctor_server()
    assert check == "server[http://127.0.0.1:8000]"
    # The loaded module imports sediment_api's real version, which differs
    # from 9.9.9 → skew is info, never FAIL.
    assert status in (mod.DOCTOR_OK, mod.DOCTOR_INFO)
    assert "token valid (org acme)" in detail
    assert requests[0].headers["User-Agent"] == "sediment-doctor/1"


@pytest.mark.parametrize(
    ("org_id", "display"),
    [
        ("ordinary-team", "ordinary-team"),
        ("Équipe 東京 — Δ 🚀", "Équipe 東京 — Δ 🚀"),
        ("team\x1b[31m\x1b]0;title\x07\r\nforged\x9b\u2028", "team[31m]0;titleforged"),
    ],
    ids=["ascii", "unicode", "controls"],
)
def test_doctor_prints_only_display_identity(
    tmp_path, monkeypatch, capsys, org_id, display
):
    mod = capture
    for key, value in doctor_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SEDIMENT_URL", raising=False)
    _login_config(tmp_path)
    response = {"org_id": org_id, "authority": "operator", "client_id": "operator"}
    _respond(monkeypatch, json.dumps(response).encode())
    mod.main(["doctor"])

    output = capsys.readouterr()
    assert f"reachable, operator token valid (org {display})\n" in output.out
    assert "\nforged" not in output.out + output.err
    assert not any(char in output.out + output.err for char in "\x1b\x07\r\x9b\u2028")


def test_doctor_server_unreachable_fails(tmp_path, monkeypatch) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    _login_config(tmp_path)

    def refuse(request):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(client, "_transport", httpx.MockTransport(refuse))
    status, _check, detail = mod._doctor_server()
    assert status == mod.DOCTOR_FAIL
    assert "unreachable" in detail


@pytest.mark.parametrize("authority", ["ingest:client", "operator"])
def test_doctor_checks_capture_only_enrollment(tmp_path, monkeypatch, authority):
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SEDIMENT_URL", raising=False)
    monkeypatch.delenv("SEDIMENT_INGEST_TOKEN", raising=False)
    url = "http://127.0.0.1:8000"
    (tmp_path / ".sediment").mkdir()
    monkeypatch.setattr(client, "CONFIG_PATH", tmp_path / ".sediment/config.json")
    (tmp_path / ".sediment/config.json").write_text(
        json.dumps(
            {
                "current": url,
                "servers": {
                    url: {
                        "capture_token": "private-capture-token",
                        "capture_authority": "ingest:client",
                        "capture_client_id": "alice",
                    }
                },
            }
        )
    )
    requests = _respond(
        monkeypatch,
        json.dumps(
            {"org_id": "pilot", "authority": authority, "client_id": "alice"}
        ).encode(),
    )
    status, check, detail = mod._doctor_server()
    assert check == f"server[{url}]"
    assert "private-capture-token" not in detail
    assert requests[0].headers["Authorization"] == "Bearer private-capture-token"
    if authority == "ingest:client":
        assert status == mod.DOCTOR_OK
        assert "ingest:client token valid" in detail
    else:
        assert status == mod.DOCTOR_FAIL
        assert "--capture" in detail


def test_doctor_verifies_sourced_capture_credentials_behind_a_user_agent_filter(
    tmp_path, monkeypatch
):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            agent = self.headers.get("User-Agent", "")
            received.append((self.path, self.headers.get("Authorization"), agent))
            # Match an ingress that rejects the default urllib signature.
            self.send_response(403 if agent.startswith("Python-urllib") else 200)
            self.end_headers()
            self.wfile.write(
                b'{"org_id":"acme","authority":"ingest:client","client_id":"developer"}'
            )

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        home = tmp_path / "home"
        monkeypatch.delenv("SEDIMENT_URL", raising=False)
        _login_config(home, url)
        config_path = home / ".sediment/config.json"
        config = json.loads(config_path.read_text())
        del config["servers"][url]["token"]
        config_path.write_text(json.dumps(config))
        repo = installed_repo(tmp_path, home, env=True)
        result = subprocess.run(
            [
                "/bin/sh",
                "-ec",
                '. "$HOME/.sediment/env.sh"; exec "$@"',
                "capture-doctor",
                *CAPTURE,
                "doctor",
                str(repo),
            ],
            cwd=repo,
            env={**os.environ, **doctor_env(home)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert findings(result)[f"server[{url}]"] == (
            "ok reachable, ingest:client token valid (org acme)"
        )
        assert received == [("/v1/me", "Bearer tok-405", "sediment-doctor/1")]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    "url",
    [
        "http://sediment.example.com",
        "http://127.0.0.1\t:8000",
        "\x01http://127.0.0.1:8000",
    ],
    ids=["remote-http", "embedded-control-character", "leading-c0-control"],
)
def test_doctor_rejects_an_unsafe_saved_url_before_urlopen(
    url, tmp_path, monkeypatch
) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    _login_config(tmp_path, url)
    monkeypatch.setattr(
        client,
        "_transport",
        httpx.MockTransport(lambda request: pytest.fail("opened an unsafe saved URL")),
    )
    status, _check, detail = mod._doctor_server()
    assert status == mod.DOCTOR_INFO
    assert "sediment login <url>" in detail


@pytest.mark.parametrize(
    "location",
    ["/redirect-target", "http://[bad"],
    ids=["relative", "malformed"],
)
def test_doctor_rejects_redirect_without_opening_the_target(
    location, tmp_path, monkeypatch
) -> None:
    mod = capture
    monkeypatch.setenv("HOME", str(tmp_path))
    requests: list[tuple[str, str | None]] = []

    class RedirectingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append((self.path, self.headers.get("Authorization")))
            if self.path == "/v1/me":
                self.send_response(302)
                self.send_header("Location", location)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"org_id": "redirected"}')

        def log_message(self, _format: str, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        _login_config(tmp_path, f"http://{host}:{port}")
        status, _check, detail = mod._doctor_server()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert [path for path, _authorization in requests] == ["/v1/me"]
    assert requests[0][1] is not None
    assert requests[0][1].startswith("Bearer ")
    assert status == mod.DOCTOR_FAIL
    assert "HTTP 302" in detail


def test_transcripts_flag_installs_snapshot_hook(tmp_path: Path) -> None:
    # The external-delta snapshots ride the same opt-in: they read the
    # files the agent edits, so a default install must never add them.
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    repo = make_repo(tmp_path / "r")
    env = {"HOME": str(home), "CODEX_HOME": str(tmp_path / "cx")}
    run_cli(["install", str(repo)], cwd=repo, extra_env=env)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert "PreToolUse" not in settings["hooks"]

    result = run_cli(["install", str(repo), "--transcripts"], cwd=repo, extra_env=env)
    assert result.returncode == 0
    assert "claude-code snapshot hook (PreToolUse): added" in result.stdout
    assert "post-edit snapshot hook (PostToolUse): added" in result.stdout
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    [block] = settings["hooks"]["PreToolUse"]
    [hook] = block["hooks"]
    # Only the write tools: the hook reads the file each call is about to
    # change, so Bash and the read-only tools have nothing for it to do.
    assert block["matcher"] == "Edit|Write|MultiEdit"
    assert "-m sediment_cli.transcript" in hook["command"]
    assert hook["command"].endswith("transcript snapshot --agent claude-code || true")
    # The marker and the snapshot share PostToolUse. A reinstall keeps both.
    for _ in range(2):
        marker, post = settings["hooks"]["PostToolUse"]
        assert "mark --tool claude-code" in marker["hooks"][0]["command"]
        assert marker["matcher"] == capture.CLAUDE_MATCHER
        assert post == block
        run_cli(["install", str(repo), "--transcripts"], cwd=repo, extra_env=env)
        settings = json.loads((home / ".claude" / "settings.json").read_text())
    checks = findings(run_cli(["doctor"], cwd=repo, extra_env=env))
    assert "present" in checks["claude-code hook"]
    assert "present" in checks["claude-code post-edit snapshot hook"]

    run_cli(["uninstall", str(repo), "--agents"], cwd=repo, extra_env=env)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert settings["hooks"]["PreToolUse"] == []
    assert settings["hooks"]["PostToolUse"] == []


def test_transcript_fallback_is_independent_of_agent_repository(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    repo = make_repo(tmp_path / "agent repo")
    result = run_cli(
        ["install", str(repo), "--transcripts", "--no-env"],
        cwd=repo,
        extra_env={"HOME": str(home)},
    )
    assert result.returncode == 0, result.stderr
    settings = home / ".claude/settings.json"
    config = json.loads(settings.read_text())
    hook = config["hooks"]["SessionEnd"][0]["hooks"][0]
    shadow = repo / "sediment_cli"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise RuntimeError('shadow package')\n")
    result = subprocess.run(
        ["/bin/sh", "-c", hook["command"].removesuffix(" || true")],
        cwd=repo,
        env={"HOME": str(home), "PYTHONPATH": str(repo)},
        input="{}",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr

    def check():
        return capture.Agent("claude-code", settings, "SessionEnd").check()[0]

    assert check() == capture.DOCTOR_OK
    hook["command"] = hook["command"].replace(
        str(Path(capture.__file__).resolve().parents[1]), str(tmp_path / "gone")
    )
    settings.write_text(json.dumps(config))
    assert check() == capture.DOCTOR_FAIL
    hook["command"] = "python3 -m sediment_cli.transcript --agent claude-code || true"
    settings.write_text(json.dumps(config))
    assert check() == capture.DOCTOR_FAIL


def test_snapshot_reuses_existing_marker_generations(tmp_path, monkeypatch):
    generation = "11111111-2222-3333-4444-555555555555"
    row = dict(tool="codex", session_id="current", generation=generation)
    path = tmp_path / attribution.MARKER_FILENAME
    path.write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(attribution, "uuid4", lambda: pytest.fail("unexpected UUID"))
    assert attribution._markers(tmp_path) == {("codex", "current"): generation}


def test_cursor_probes_duplicate_workspace_paths_once(tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    payload = _native_cursor_payload(repo)
    payload["workspace_roots"] = [str(repo)] * 10
    payload["tool_input"]["path"] = "cursor_native.py"
    original = attribution._git_dir
    probes = []

    def lookup(path):
        probes.append(path)
        return original(path)

    monkeypatch.setattr(attribution, "_git_dir", lookup)
    attribution.cmd_mark("cursor", payload)
    assert marker_file(repo).exists()
    assert probes == [repo.resolve()]


def test_cursor_stops_at_first_invalid_workspace(tmp_path):
    from unittest.mock import patch

    repo = make_repo(tmp_path / "a-repo")
    invalid = tmp_path / "z-not-a-repo"
    invalid.mkdir()
    payload = _native_cursor_payload(repo)
    payload["workspace_roots"] = [str(invalid), str(repo)]
    payload["tool_input"]["path"] = "cursor_native.py"
    with patch.object(attribution, "_git_dir", wraps=attribution._git_dir) as lookup:
        attribution.cmd_mark("cursor", payload)
    lookup.assert_called_once_with(invalid.resolve())
    assert not marker_file(repo).exists()


@pytest.mark.parametrize("bad", [b'{"session_id":"private', b"private\xff"])
def test_mark_diagnoses_unreadable_input_without_echoing_it(tmp_path, bad):
    result = subprocess.run(
        [SEDIMENT, "mark", "--tool", "codex"],
        input=bad,
        cwd=tmp_path,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert b"mark failed" in result.stderr
    assert b"private" not in result.stderr
