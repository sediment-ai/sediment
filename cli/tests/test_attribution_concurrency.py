# SPDX-License-Identifier: AGPL-3.0-or-later
"""Marker races across real processes, with explicit delivery-boundary barriers."""

from __future__ import annotations

import fcntl
import io
import json
import os
import select
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import test_attribution as h


class _EventSink(BaseHTTPRequestHandler):
    events: list[dict] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.events.extend(json.loads(body).get("events", []))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"stored":1,"duplicates":0,"skipped":{}}')

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    _EventSink.events.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EventSink)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SEDIMENT_ATTRIBUTION_LOG", str(tmp_path / "test.log"))
    monkeypatch.setenv(
        "SEDIMENT_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_port}"
    )
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "concurrency-token")
    monkeypatch.delenv("SEDIMENT_DELIVERY_DIR", raising=False)
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


_CLIENT = """
import json, os, sys
from sediment_cli import attribution as mod
mod._now_iso = lambda: '2020-01-01T00:00:00+00:00'
settings = json.loads(sys.argv[1])
if settings:
    original = mod.delivery.deliver
    def paused(*a, **kw):
        if settings['phase'] == 'before':
            os.write(settings['ready'], b'1')
            os.read(settings['resume'], 1)
        result = original(*a, **kw)
        if settings['phase'] == 'after':
            os.write(settings['ready'], b'1')
            os.read(settings['resume'], 1)
        return result
    mod.delivery.deliver = paused
raise SystemExit(mod.main(sys.argv[2:]))
"""


def client(repo, *args, stdin=""):
    return subprocess.run(
        [sys.executable, "-c", _CLIENT, "{}", *args],
        cwd=repo,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "SEDIMENT_ATTRIBUTION_LOG": str(h.attribution_log(repo))},
    )


def mark(repo, session="first"):
    result = client(
        repo,
        "mark",
        "--tool",
        "codex",
        stdin=json.dumps({"session_id": session, "cwd": str(repo)}),
    )
    assert result.returncode == 0, result.stderr


@contextmanager
def paused_client(repo, *args, phase="before"):
    ready_read, ready_write = os.pipe()
    resume_read, resume_write = os.pipe()
    settings = {
        "phase": phase,
        "ready": ready_write,
        "resume": resume_read,
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _CLIENT, json.dumps(settings), *args],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        pass_fds=(ready_write, resume_read),
        env={**os.environ, "SEDIMENT_ATTRIBUTION_LOG": str(h.attribution_log(repo))},
    )
    os.close(ready_write)
    os.close(resume_read)
    try:
        assert select.select([ready_read], [], [], 10)[0], (
            "Delivery barrier not reached"
        )
        assert os.read(ready_read, 1) == b"1", process.communicate(timeout=1)
        yield process, resume_write
    finally:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=5)
        os.close(ready_read)
        os.close(resume_write)


def finish(process, resume):
    os.write(resume, b"1")
    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 0, (stdout, stderr)


def markers(repo):
    path = h.marker_file(repo)
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


@pytest.mark.parametrize("refresh", [False, True], ids=["C1-added", "C2-refreshed"])
def test_stamp_retains_marks_after_snapshot(tmp_path: Path, refresh: bool):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    initial = markers(repo)[0]
    original_sha = h.git(repo, "rev-parse", "HEAD")
    with paused_client(repo, "stamp") as (process, resume):
        mark(repo, "first" if refresh else "later")
        concurrent = markers(repo)
        finish(process, resume)
    assert [(e["commit_sha"], e["session_id"]) for e in _EventSink.events] == [
        (original_sha, "first")
    ]
    remaining = markers(repo)
    assert [m["session_id"] for m in remaining] == ["first" if refresh else "later"]
    if refresh:
        assert remaining[0]["stamped_at"] == initial["stamped_at"]
        assert remaining[0]["generation"] != initial["generation"]
    assert remaining[0] == concurrent[-1]
    h.git(repo, "commit", "--allow-empty", "-qm", "next")
    next_sha = h.git(repo, "rev-parse", "HEAD")
    assert client(repo, "stamp").returncode == 0
    assert {(e["commit_sha"], e["session_id"]) for e in _EventSink.events} == {
        (original_sha, "first"),
        (next_sha, "first" if refresh else "later"),
    }
    assert not markers(repo)


def test_stamp_pins_head_and_diagnostic(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    original = h.git(repo, "rev-parse", "HEAD")
    with paused_client(repo, "stamp") as (process, resume):
        h.git(repo, "commit", "--allow-empty", "-qm", "head moves")
        finish(process, resume)
    assert [e["commit_sha"] for e in _EventSink.events] == [original]
    observed = [e for e in h.log_entries(repo) if e["event"] == "observation-delivered"]
    assert observed[-1]["sha"] == original


@pytest.mark.parametrize("phase", ["before", "after"])
def test_interrupted_stamp_releases_locks_without_partial_marker_file(tmp_path, phase):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    before = markers(repo)
    with paused_client(repo, "stamp", phase=phase) as (process, _):
        process.terminate()
        process.communicate(timeout=5)
    started = [e for e in h.log_entries(repo) if e["event"] == "stamp-started"]
    assert [e["sha"] for e in started] == [h.git(repo, "rev-parse", "HEAD")]
    assert markers(repo) == before
    assert bool(_EventSink.events) == (phase == "after")
    mark(repo, "later")
    assert client(repo, "stamp").returncode == 0
    assert {e["session_id"] for e in _EventSink.events} == {"first", "later"}
    assert not markers(repo)


def test_doctor_does_not_create_marker_state(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    before = set(h.git_dir(repo).iterdir())
    mod = h.capture
    finding = mod._doctor_markers("repo", h.git_dir(repo))
    assert finding == (mod.DOCTOR_OK, "markers[repo]", "no unconsumed markers")
    assert set(h.git_dir(repo).iterdir()) == before


def test_doctor_reports_refreshed_generation_as_pending(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    with paused_client(repo, "stamp") as (process, resume):
        mark(repo)
        finish(process, resume)
    before = h.marker_file(repo).read_bytes()
    mod = h.capture
    finding = mod._doctor_markers("repo", h.git_dir(repo))
    assert finding[0] == mod.DOCTOR_INFO
    assert "pending generation" in finding[2]
    assert h.marker_file(repo).read_bytes() == before


def test_parallel_marks_preserve_every_session(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    publishers = [
        subprocess.Popen(
            [sys.executable, "-c", _CLIENT, "{}", "mark", "--tool", "codex"],
            cwd=repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    for index, publisher in enumerate(publishers):
        assert publisher.stdin is not None
        publisher.stdin.write(
            json.dumps({"session_id": f"parallel-{index}", "cwd": str(repo)})
        )
        publisher.stdin.close()
        publisher.stdin = None
    for publisher in publishers:
        stdout, stderr = publisher.communicate(timeout=10)
        assert publisher.returncode == 0, (stdout, stderr)
        assert not stderr
    after = {m["session_id"]: m for m in markers(repo)}
    assert set(after) == {f"parallel-{i}" for i in range(8)}
    assert all(m["generation"] for m in after.values())


def test_delivery_failure_retains_markers(tmp_path, monkeypatch, capsys):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    mod = h.attribution
    monkeypatch.chdir(repo)
    monkeypatch.setenv("SEDIMENT_OTLP_ENDPOINT", "http://127.0.0.1:9")
    assert mod.cmd_stamp() == 0
    assert "stamp_delivery_failed" in capsys.readouterr().err
    assert [m["session_id"] for m in markers(repo)] == ["first"]


def test_marker_replace_failure_preserves_population(tmp_path, monkeypatch, capsys):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    before = h.marker_file(repo).read_bytes()
    mod = h.attribution

    def fail(*args, **kwargs):
        raise OSError("private payload")

    monkeypatch.setattr(mod.os, "replace", fail)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"session_id": "later", "cwd": str(repo)}))
    )
    assert mod.cmd_mark("codex") == 0
    assert h.marker_file(repo).read_bytes() == before
    assert "marker_write_failed" in capsys.readouterr().err
    assert not list(h.git_dir(repo).glob(".sediment-sessions.*.tmp"))


def test_cleanup_failure_retains_successful_snapshot(tmp_path, monkeypatch, capsys):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    mod = h.attribution
    monkeypatch.chdir(repo)
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path.name == "sediment-sessions":
            raise OSError("private payload")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    assert mod.cmd_stamp() == 0
    assert [m["session_id"] for m in markers(repo)] == ["first"]
    assert _EventSink.events[0]["session_id"] == "first"
    assert "stamp_cleanup_failed" in capsys.readouterr().err


@pytest.mark.parametrize("cleanup", [False, True])
def test_directory_sync_failure_reports_unconfirmed_complete_state(
    tmp_path, monkeypatch, capsys, cleanup
):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    mod = h.attribution

    fsync = os.fsync

    def fail(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("private payload")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail)
    monkeypatch.chdir(repo)
    if cleanup:
        assert mod.cmd_stamp() == 0
        assert not h.marker_file(repo).exists()
        assert len(_EventSink.events) == 1
        expected = "stamp_cleanup_unconfirmed"
    else:
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"session_id": "later", "cwd": str(repo)})),
        )
        assert mod.cmd_mark("codex") == 0
        assert {m["session_id"] for m in markers(repo)} == {"first", "later"}
        expected = "marker_durability_unconfirmed"
    assert expected in capsys.readouterr().err


def test_legacy_duplicate_snapshot_is_persisted_before_delivery(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    entry = {
        "tool": "codex",
        "session_id": "legacy",
        "stamped_at": "2019-01-01T00:00:00+00:00",
    }
    h.marker_file(repo).write_text((json.dumps(entry) + "\n") * 2)
    with paused_client(repo, "stamp") as (process, resume):
        [normalized] = markers(repo)
        assert normalized == {**entry, "generation": normalized["generation"]}
        mark(repo, "legacy")
        refreshed = markers(repo)
        assert refreshed[0]["generation"] != normalized["generation"]
        finish(process, resume)
    assert markers(repo) == refreshed
    assert _EventSink.events[0]["session_id"] == "legacy"


def test_marker_lock_deadline_and_stable_inode(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    before = markers(repo)
    lock_path = h.git_dir(repo) / "sediment-sessions.lock"
    inode = lock_path.stat().st_ino
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        start = time.monotonic()
        result = client(
            repo,
            "mark",
            "--tool",
            "codex",
            stdin=json.dumps({"session_id": "later", "cwd": str(repo)}),
        )
        assert time.monotonic() - start < 3
        assert result.returncode == 0
        assert "marker_busy" in result.stderr
        assert markers(repo) == before
    assert client(repo, "stamp").returncode == 0
    assert not h.marker_file(repo).exists()
    mark(repo, "later")
    assert lock_path.stat().st_ino == inode


def test_file_sync_failure_leaves_previous_complete_population(
    tmp_path, monkeypatch, capsys
):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    before = h.marker_file(repo).read_bytes()
    mod = h.attribution

    def fail(fd):
        raise OSError("private payload")

    monkeypatch.setattr(mod.os, "fsync", fail)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"session_id": "later", "cwd": str(repo)}))
    )
    assert mod.cmd_mark("codex") == 0
    assert h.marker_file(repo).read_bytes() == before
    assert "marker_write_failed" in capsys.readouterr().err
    assert not list(h.git_dir(repo).glob(".sediment-sessions.*.tmp"))


def test_unwritable_diagnostic_path_remains_fail_soft(tmp_path, monkeypatch, capsys):
    repo = h.make_repo(tmp_path / "repo")
    mark(repo)
    mod = h.attribution
    monkeypatch.chdir(repo)
    monkeypatch.setenv("SEDIMENT_ATTRIBUTION_LOG", str(tmp_path))
    assert mod.cmd_stamp() == 0
    assert [m["session_id"] for m in markers(repo)] == ["first"]
    assert "stamp_log_failed" in capsys.readouterr().err


def test_malformed_marker_row_is_skipped_and_healed(tmp_path):
    repo = h.make_repo(tmp_path / "repo")
    good = {
        "tool": "codex",
        "session_id": "good",
        "stamped_at": "2019-01-01T00:00:00+00:00",
    }
    h.marker_file(repo).write_text(
        json.dumps(good) + "\n" + '{"tool":"codex","session_id":"trunc'
    )
    mark(repo, "later")
    assert {m["session_id"] for m in markers(repo)} == {"good", "later"}
    assert all(m["generation"] for m in markers(repo))
    assert any(e["event"] == "marker_rows_skipped" for e in h.log_entries(repo))
    assert client(repo, "stamp").returncode == 0
    assert {e["session_id"] for e in _EventSink.events} == {"good", "later"}
    assert not markers(repo)


@pytest.mark.parametrize("mark_before_stamp", [False, True])
def test_invalid_utf8_marker_rows_never_reach_delivery(tmp_path, mark_before_stamp):
    repo = h.make_repo(tmp_path / "repo")
    healthy = {"tool": "codex", "session_id": "healthy-\ufffd-\u00e9"}
    h.marker_file(repo).write_bytes(
        b'{"tool":"codex","session_id":"damaged-\xff"}\r\n'
        + json.dumps(healthy, ensure_ascii=False).encode("utf-8")
        + b'\r\n{"tool":"damaged-\xc3","session_id":"other"}\r\n'
    )
    expected = {healthy["session_id"]}
    if mark_before_stamp:
        mark(repo, "later")
        expected.add("later")
    assert client(repo, "stamp").returncode == 0
    assert {e["session_id"] for e in _EventSink.events} == expected
    receipts = [
        event
        for event in h.log_entries(repo)
        if event["event"] == "marker_rows_skipped"
    ]
    assert receipts
    assert all(event["count"] == "2" for event in receipts)
    assert not markers(repo)
