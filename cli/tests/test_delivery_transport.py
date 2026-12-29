# SPDX-License-Identifier: AGPL-3.0-or-later
"""Prepared HTTP bytes survive bounded private transport and process replay."""

from __future__ import annotations

import errno
import importlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

EVENTS_ACK = b'{"stored":1,"duplicates":0,"skipped":{}}'


def test_shared_owner_exists():
    assert importlib.util.find_spec("sediment_cli.delivery") is not None


@pytest.fixture
def delivery():
    assert importlib.util.find_spec("sediment_cli.delivery") is not None, (
        "the shared delivery owner is missing"
    )
    return importlib.import_module("sediment_cli.delivery")


@contextmanager
def server(replies):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path == "/v1/events":
                assert self.headers.get("Sediment-Events-Receipt") == "2"
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, body, self.headers.get("Authorization")))
            code, reply = replies[min(len(received) - 1, len(replies) - 1)]
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}", received
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=5)


def test_enqueue_publishes_private_exact_bytes_without_network(delivery, tmp_path):
    queue = tmp_path / "queue"
    body = b'{ "resourceLogs": [], "text":"private source" }\n'
    request = delivery.prepare_request("events", "http://127.0.0.1:9", body)
    receipt = delivery.enqueue(request, queue)
    assert receipt.as_dict() == {
        "format_version": 2,
        "delivery_id": request.delivery_id,
        "status": "queued",
        "reason": "buffered",
    }
    assert queue.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in queue.iterdir())
    assert delivery.status(queue)["pending"] == 1
    assert delivery.status(queue)["pending_bytes"] == len(body)
    assert delivery.status(queue)["worker_running"] is False
    assert sum(path.read_bytes().count(body) for path in queue.iterdir()) == 1


def test_status_never_enables_buffering(delivery, tmp_path):
    path = tmp_path / "missing"
    result = delivery.status(path)
    assert result["pending"] == result["blocked"] == result["pending_bytes"] == 0
    assert result["worker_running"] is False
    assert not path.exists()


def test_restart_replays_exact_bytes_using_active_credentials(delivery, tmp_path):
    queue = tmp_path / "queue"
    body = b'{"resourceLogs":[]}\n '
    with server([(503, b"private failure body"), (200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, body)
        assert delivery.enqueue(request, queue).status == "queued"
        first = delivery.replay(
            queue, env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "old"}
        )
        assert first["attempted"] == 1
        assert delivery.status(queue)["pending"] == 1
        env = {
            **os.environ,
            "SEDIMENT_DELIVERY_DIR": str(queue),
            "SEDIMENT_EVENTS_ENDPOINT": url,
            "SEDIMENT_INGEST_TOKEN": "rotated",
        }
        # Backoff is persisted, not reset by restarting a worker.
        early = subprocess.run(
            [sys.executable, "-m", "sediment_cli.delivery", "replay"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert early.returncode == 0
        assert json.loads(early.stdout)["attempted"] == 0
        # Advance the scheduling clock, keeping the original record immutable.
        original = delivery.time.time
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(delivery.time, "time", lambda: original() + 65)
            result = delivery.replay(queue, env=env)
        assert result["attempted"] == 1
        assert received == [
            ("/v1/events", body, "Bearer old"),
            ("/v1/events", body, "Bearer rotated"),
        ]
    summary = delivery.status(queue)
    assert summary["pending"] == 0
    assert summary["receipts"] == {"events_delivered": 1}
    persisted = b"".join(path.read_bytes() for path in queue.iterdir())
    assert (
        body not in persisted
        and b"rotated" not in persisted
        and b"private failure" not in persisted
    )


@pytest.mark.parametrize(
    "channel,reply,status,reason",
    [
        (
            "gateway",
            b'{"fact_id":"retained","stored":true}',
            "acknowledged",
            "gateway_stored",
        ),
        (
            "gateway",
            b'{"fact_id":"retained","stored":false}',
            "acknowledged",
            "gateway_duplicate",
        ),
        ("gateway", b'{"skipped":true,"reason":"no_session"}', "skipped", "no_session"),
        ("events", EVENTS_ACK, "acknowledged", "events_delivered"),
        ("gateway", b"{}", "pending", "invalid_acknowledgment"),
        ("gateway", b'{"fact_id":"x","stored":1}', "pending", "invalid_acknowledgment"),
        (
            "gateway",
            b'{"skipped":true,"reason":"unexpected"}',
            "pending",
            "invalid_acknowledgment",
        ),
        ("events", b'{"partialSuccess":{}}', "pending", "invalid_acknowledgment"),
        (
            "gateway",
            rb'{"stored":true,"fact_id":"\ud800"}',
            "pending",
            "invalid_acknowledgment",
        ),
        (
            "gateway",
            b'{"stored":true,"stored":false,"fact_id":"x"}',
            "pending",
            "invalid_acknowledgment",
        ),
    ],
)
def test_acknowledgments_do_not_overclaim_facts(
    delivery, channel, reply, status, reason
):
    with server([(200, reply)]) as (url, received):
        env = (
            {"SEDIMENT_INGEST_URL": url, "SEDIMENT_GATEWAY_INGEST_TOKEN": "token"}
            if channel == "gateway"
            else {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        )
        result = delivery.send_once(
            delivery.prepare_request(channel, url, b"{}"), env=env
        )
        assert (result.status, result.reason) == (status, reason)
        assert len(received) == 1
        if reason.startswith("gateway_"):
            assert result.fact_id == "retained"
        else:
            assert "fact_id" not in result.as_dict()


def test_blocked_auth_needs_deliberate_replay(delivery, tmp_path, capsys, monkeypatch):
    from sediment_cli import cli, capture

    queue = tmp_path / "queue"
    with server([(401, b"secret response"), (200, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        delivery.enqueue(delivery.prepare_request("events", url, b"{}"), queue)
        assert delivery.replay(queue, env=env)["attempted"] == 1
        state = delivery.status(queue)
        assert state["blocked"] == 1
        monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
        monkeypatch.delenv("CI", raising=False)
        assert cli.main(["delivery", "status", "--directory", str(queue)]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out) == state
        assert "--retry-blocked" in output.err and "secret" not in output.err
        assert "1 blocked" in capture._doctor_delivery(str(queue))[2]
        assert cli.main(["delivery", "replay", "--directory", str(queue)]) == 0
        output = capsys.readouterr()
        batch = json.loads(output.out)
        assert batch["attempted"] == batch["blocked"] == 0
        assert "sediment delivery status" in output.err
        assert delivery.status(queue)["blocked"] == 1
        assert delivery.replay(queue, env=env, retry_blocked=True)["attempted"] == 1
        assert len(received) == 2


def test_missing_or_changed_configuration_never_sends(delivery, tmp_path):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"{}")
        assert delivery.send_once(request, env={}).reason == "configuration_missing"
        delivery.enqueue(request, queue)
        result = delivery.replay(queue, env={"SEDIMENT_EVENTS_ENDPOINT": url + "evil"})
        assert result["attempted"] == 0
        assert delivery.status(queue)["blocked"] == 1
        assert received == []


@pytest.mark.parametrize(
    "channel,path", [("events", "/v1/events"), ("gateway", "/ingest/gateway")]
)
def test_replay_normalizes_supported_endpoint_formats(
    delivery, tmp_path, channel, path
):
    reply = (
        EVENTS_ACK if channel == "events" else b'{"fact_id":"retained","stored":true}'
    )
    with server([(200, reply)]) as (url, received):
        request = delivery.prepare_request(channel, url + path, b"{}")
        queue = tmp_path / "queue"
        delivery.enqueue(request, queue)
        configured = " \t" + url + path + "/ \n"
        env = (
            {"SEDIMENT_EVENTS_ENDPOINT": configured, "SEDIMENT_INGEST_TOKEN": "active"}
            if channel == "events"
            else {
                "SEDIMENT_INGEST_URL": configured,
                "SEDIMENT_GATEWAY_INGEST_TOKEN": "active",
            }
        )
        assert delivery.replay(queue, env=env)["acknowledged"] == 1
        assert received == [(path, b"{}", "Bearer active")]


def test_private_directory_and_entries_are_required(delivery, tmp_path):
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"{}")
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o755)
    assert delivery.enqueue(request, unsafe).reason == "unsafe_storage"
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(safe, target_is_directory=True)
    assert delivery.enqueue(request, link).reason == "unsafe_storage"
    (safe / "foreign").symlink_to(tmp_path / "unrelated")
    assert delivery.enqueue(request, safe).reason == "unsafe_storage"
    assert not (tmp_path / "unrelated").exists()
    assert not (safe / delivery.DB_FILENAME).exists()


def test_capacity_declines_without_evicting_entries(delivery, tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    monkeypatch.setattr(delivery, "MAX_ACTIVE_ENTRIES", 1)
    first = delivery.prepare_request("events", "http://127.0.0.1:9", b"one")
    second = delivery.prepare_request("events", "http://127.0.0.1:9", b"two")
    assert delivery.enqueue(first, queue).status == "queued"
    assert delivery.enqueue(second, queue).reason == "buffer_full"
    assert delivery.status(queue)["pending_bytes"] == 3
    assert any(b"one" in path.read_bytes() for path in queue.iterdir())


def test_same_transport_id_cannot_replace_prepared_payload(delivery, tmp_path):
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"one")
    assert delivery.enqueue(request, tmp_path / "queue").reason == "buffered"
    assert delivery.enqueue(request, tmp_path / "queue").reason == "already_buffered"
    changed = delivery.prepare_request(
        "events",
        "http://127.0.0.1:9",
        b"two",
        delivery_id=request.delivery_id,
        captured_at=request.captured_at,
    )
    assert delivery.enqueue(changed, tmp_path / "queue").reason == "identity_conflict"


def test_expiration_removes_body_and_bounds_receipts(delivery, tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    request = delivery.prepare_request(
        "events", "http://127.0.0.1:9", b"private expired body"
    )
    delivery.enqueue(request, queue)
    original = delivery.time.time
    monkeypatch.setattr(
        delivery.time, "time", lambda: original() + delivery.REPLAY_WINDOW_SECONDS + 1
    )
    assert delivery.replay(queue, env={})["attempted"] == 0
    assert delivery.status(queue)["receipts"] == {"expired": 1}
    assert b"private expired body" not in b"".join(
        p.read_bytes() for p in queue.iterdir()
    )
    monkeypatch.setattr(
        delivery.time,
        "time",
        lambda: (
            original()
            + delivery.REPLAY_WINDOW_SECONDS
            + delivery.RECEIPT_RETENTION_SECONDS
            + 2
        ),
    )
    delivery.replay(queue, env={})
    assert delivery.status(queue)["receipts"] == {}


def test_cli_request_roundtrip_and_bounded_stdin(delivery, tmp_path):
    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b' {"x":1}\n')
    env = {**os.environ, "SEDIMENT_DELIVERY_DIR": str(queue)}
    result = subprocess.run(
        [sys.executable, "-m", "sediment_cli.delivery", "enqueue"],
        input=json.dumps(request.as_dict()),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "queued"
    invalid = {**request.as_dict(), "authorization": "secret"}
    result = subprocess.run(
        [sys.executable, "-m", "sediment_cli.delivery", "enqueue"],
        input=json.dumps(invalid),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == 1
    assert "secret" not in result.stdout + result.stderr


def test_direct_mode_does_not_create_storage(delivery, tmp_path, caplog):
    with server([(200, EVENTS_ACK)]) as (url, _):
        request = delivery.prepare_request("events", url, b"{}")
        result = delivery.deliver(
            request,
            env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"},
        )
        assert result.reason == "events_delivered"
    assert "best_effort" in caplog.text
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "fault", ["unsafe_storage", "storage_unavailable", "storage_busy"]
)
@pytest.mark.parametrize("channel", ["events", "gateway"])
def test_storage_fault_falls_back_once_with_original_request(
    delivery, tmp_path, monkeypatch, caplog, fault, channel
):
    import errno

    queue = tmp_path / "queue"
    queue.mkdir(mode=0o755 if fault == "unsafe_storage" else 0o700)
    blocker = None
    if fault == "storage_unavailable":

        def disk_full(*args):
            raise OSError(errno.ENOSPC, "synthetic private filesystem detail")

        monkeypatch.setattr(delivery, "_insert_entry", disk_full)
    elif fault == "storage_busy":
        seed = delivery.prepare_request("events", "http://127.0.0.1:9", b"seed")
        assert delivery.enqueue(seed, queue).status == "queued"
        monkeypatch.setattr(delivery, "BUSY_TIMEOUT_MS", 100)
        blocker = sqlite3.connect(
            str(queue / delivery.DB_FILENAME), isolation_level=None
        )
        blocker.execute("BEGIN IMMEDIATE")
    body = b'{ "source": "synthetic private payload", "timeUnixNano":"123" }\n'
    reply = (
        EVENTS_ACK if channel == "events" else b'{"fact_id":"retained","stored":false}'
    )
    try:
        with server([(200, reply)]) as (url, received):
            request = delivery.prepare_request(channel, url, body)
            env = {
                "SEDIMENT_DELIVERY_DIR": str(queue),
                "SEDIMENT_EVENTS_ENDPOINT": url,
                "SEDIMENT_INGEST_URL": url,
                "SEDIMENT_INGEST_TOKEN": "synthetic-token",
                "SEDIMENT_GATEWAY_INGEST_TOKEN": "synthetic-token",
            }
            result = delivery.deliver(request, env=env)
            assert result.status == "acknowledged"
            assert result.delivery_id == request.delivery_id
            assert result.as_dict()["fallback_reason"] == fault
            assert received == [
                (request.destination.removeprefix(url), body, "Bearer synthetic-token")
            ]
            assert (
                "mode=best_effort" in caplog.text and f"reason={fault}" in caplog.text
            )
            assert "synthetic private" not in caplog.text
            assert "synthetic-token" not in caplog.text
            assert not list(queue.glob("*.entry"))
            if channel == "gateway":
                assert result.fact_id == "retained" and result.stored is False
    finally:
        if blocker is not None:
            blocker.execute("ROLLBACK")
            blocker.close()
    if fault == "storage_busy":
        assert delivery.status(queue)["pending"] == 1
    elif fault == "unsafe_storage":
        assert list(queue.iterdir()) == []
    else:
        assert delivery.status(queue)["pending"] == 0


@pytest.mark.parametrize(
    "fault", ["buffer_full", "entry_too_large", "identity_conflict"]
)
def test_terminal_enqueue_decline_never_falls_back(
    delivery, tmp_path, monkeypatch, fault
):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"original")
        if fault == "buffer_full":
            monkeypatch.setattr(delivery, "MAX_ACTIVE_ENTRIES", 0)
        elif fault == "entry_too_large":
            monkeypatch.setattr(delivery, "MAX_ENTRY_BYTES", 1)
        else:
            assert delivery.enqueue(request, queue).status == "queued"
            from dataclasses import replace

            request = replace(request, body=b"contradictory")
        result = delivery.deliver(
            request,
            env={
                "SEDIMENT_DELIVERY_DIR": str(queue),
                "SEDIMENT_EVENTS_ENDPOINT": url,
                "SEDIMENT_INGEST_TOKEN": "token",
            },
        )
        assert (result.status, result.reason) == ("declined", fault)
        assert "fallback_reason" not in result.as_dict()
        assert received == []


@pytest.mark.parametrize("reply", [(503, b"{}"), (401, b"{}"), (200, b"[]")])
def test_failed_fallback_is_not_queued_or_acknowledged(delivery, tmp_path, reply):
    queue = tmp_path / "unsafe"
    queue.mkdir(mode=0o755)
    with server([reply]) as (url, received):
        result = delivery.deliver(
            delivery.prepare_request("events", url, b"{}"),
            env={
                "SEDIMENT_DELIVERY_DIR": str(queue),
                "SEDIMENT_EVENTS_ENDPOINT": url,
                "SEDIMENT_INGEST_TOKEN": "token",
            },
        )
        assert result.status in {"pending", "blocked"}
        assert result.as_dict()["fallback_reason"] == "unsafe_storage"
        assert len(received) == 1
        assert list(queue.iterdir()) == []


def test_full_buffer_receipt_failure_preserves_terminal_decline(
    delivery, tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(delivery, "MAX_ACTIVE_ENTRIES", 0)

    def receipt_disk_full(*args):
        raise sqlite3.OperationalError("synthetic private filesystem detail")

    monkeypatch.setattr(delivery, "_record_receipt", receipt_disk_full)
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"original")
        result = delivery.deliver(
            request,
            env={
                "SEDIMENT_DELIVERY_DIR": str(tmp_path / "queue"),
                "SEDIMENT_EVENTS_ENDPOINT": url,
                "SEDIMENT_INGEST_TOKEN": "token",
            },
        )
        assert (result.status, result.reason) == ("declined", "buffer_full")
        assert "fallback_reason" not in result.as_dict()
        assert received == []
        assert "storage_unavailable" in caplog.text
        assert "synthetic private filesystem detail" not in caplog.text


def test_whitespace_buffer_setting_is_direct_without_files(
    delivery, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    with server([(200, EVENTS_ACK)]) as (url, received):
        result = delivery.deliver(
            delivery.prepare_request("events", url, b"{}"),
            env={
                "SEDIMENT_DELIVERY_DIR": " \t\n ",
                "SEDIMENT_EVENTS_ENDPOINT": url,
                "SEDIMENT_INGEST_TOKEN": "token",
            },
        )
        assert result.status == "acknowledged"
        assert len(received) == 1
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("allow_fallback", [False, True])
def test_cli_strict_enqueue_and_explicit_fallback(delivery, tmp_path, allow_fallback):
    queue = tmp_path / "unsafe"
    queue.mkdir(mode=0o755)
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"original bytes")
        result = subprocess.run(
            [sys.executable, delivery.__file__, "enqueue", "--directory", str(queue)]
            + (["--fallback-direct"] if allow_fallback else []),
            input=json.dumps(request.as_dict()),
            text=True,
            capture_output=True,
            timeout=10,
            env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"},
        )
        assert result.returncode == (0 if allow_fallback else 1)
        disposition = json.loads(result.stdout)
        assert disposition["delivery_id"] == request.delivery_id
        assert disposition["status"] == (
            "acknowledged" if allow_fallback else "declined"
        )
        assert len(received) == int(allow_fallback)
        if allow_fallback:
            assert disposition["fallback_reason"] == "unsafe_storage"
        assert list(queue.iterdir()) == []


def test_cli_whitespace_setting_is_disabled(delivery, tmp_path):
    result = subprocess.run(
        [sys.executable, delivery.__file__, "status"],
        cwd=tmp_path,
        env={"SEDIMENT_DELIVERY_DIR": " \t\n "},
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["reason"] == "buffer_disabled"
    assert list(tmp_path.iterdir()) == []


def test_status_existing_empty_directory_does_not_write(delivery, tmp_path):
    queue = tmp_path / "queue"
    queue.mkdir(mode=0o700)
    assert delivery.status(queue)["pending"] == 0
    assert list(queue.iterdir()) == []


def test_malformed_receipt_cannot_delete_pending_payload(delivery, tmp_path):
    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"preserve me")
    delivery.enqueue(request, queue)
    with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO deliveries (delivery_id, status, reason, completed_at) "
                "VALUES ('bad-id', 'acknowledged', 'events_delivered', 1.0)"
            )
        row = conn.execute(
            "SELECT body FROM deliveries WHERE delivery_id = ?", (request.delivery_id,)
        ).fetchone()
    assert row == (b"preserve me",)


@pytest.mark.parametrize("corruption", ["body", "captured_at"])
def test_corrupt_state_is_declined_without_starving_other_entries(
    delivery, tmp_path, corruption
):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        first = delivery.prepare_request("events", url, b"first")
        second = delivery.prepare_request("events", url, b"second")
        delivery.enqueue(first, queue)
        delivery.enqueue(second, queue)
        with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE deliveries SET status = 'corrupt' WHERE delivery_id = ?",
                    (first.delivery_id,),
                )
            conn.execute(
                "UPDATE deliveries SET body = ?, captured_at = ? WHERE delivery_id = ?",
                (
                    b"tampered" if corruption == "body" else first.body,
                    None if corruption == "captured_at" else first.captured_at,
                    first.delivery_id,
                ),
            )
        result = delivery.replay(
            queue, env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        )
        assert result["attempted"] == 1
        assert received[0][1] == b"second"
        assert delivery.status(queue)["receipts"] == {
            "invalid_record": 1,
            "events_delivered": 1,
        }


def test_watch_owns_worker_between_batches_and_stops(delivery, tmp_path):
    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"{}")
    delivery.enqueue(request, queue)
    stopped = threading.Event()
    ready = threading.Event()
    results = []
    with pytest.MonkeyPatch.context() as patch:
        original = delivery._configuration

        def configuration(*args):
            ready.set()
            return original(*args)

        patch.setattr(delivery, "_configuration", configuration)
        worker = threading.Thread(
            target=lambda: results.append(
                delivery.watch(queue, env={}, stop_event=stopped)
            )
        )
        worker.start()
        try:
            assert ready.wait(3)
            assert delivery.status(queue)["worker_running"] is True
            assert delivery.replay(queue, env={})["worker_busy"] is True
            # Enqueue remains available while the worker owns its independent lock.
            another = delivery.prepare_request(
                "events", "http://127.0.0.1:9", b"second"
            )
            assert delivery.enqueue(another, queue).status == "queued"
        finally:
            stopped.set()
            worker.join(timeout=3)
        assert not worker.is_alive()
    assert delivery.status(queue)["worker_running"] is False


def test_response_header_drip_cannot_extend_total_timeout(delivery, monkeypatch):
    import socket
    import time

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    stopped = threading.Event()

    def serve():
        with listener.accept()[0] as connection:
            connection.recv(65536)
            for byte in b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}":
                if stopped.wait(0.03):
                    return
                try:
                    connection.sendall(bytes([byte]))
                except OSError:
                    return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setattr(delivery, "HTTP_TIMEOUT_SECONDS", 0.15)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    started = time.monotonic()
    try:
        result = delivery.send_once(
            delivery.prepare_request("events", url, b"{}"),
            env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"},
        )
        assert result.reason == "transport_failure"
        assert time.monotonic() - started < 0.5
    finally:
        stopped.set()
        listener.close()
        thread.join(timeout=2)


def test_untrusted_nested_json_and_huge_numbers_are_declined(delivery, tmp_path):
    with server([(200, b"[" * 2000 + b"]" * 2000)]) as (url, _):
        result = delivery.send_once(
            delivery.prepare_request("events", url, b"{}"),
            env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"},
        )
        assert result.reason == "invalid_acknowledgment"
    for field in ({"channel": []}, {"destination": []}, {"body_base64": []}):
        with pytest.raises(delivery.DeliveryError):
            delivery.request_from_dict(
                {
                    "channel": "events",
                    "destination": "http://localhost:9",
                    "body_base64": "e30=",
                    **field,
                }
            )


def _process(code, env, *, stdin=None):
    return subprocess.run(
        [sys.executable, "-c", code],
        input=stdin,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_process_death_before_publication_never_sends_partial_body(delivery, tmp_path):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"complete prepared body")
        code = """
import json, os, sys
from sediment_cli import delivery as d
original = d._insert_entry
def interrupted(conn, req, now):
    original(conn, req, now)
    os._exit(73)
d._insert_entry = interrupted
d.enqueue(d.request_from_dict(json.load(sys.stdin)), os.environ['SEDIMENT_DELIVERY_DIR'])
"""
        env = {
            "SEDIMENT_DELIVERY_DIR": str(queue),
            "SEDIMENT_EVENTS_ENDPOINT": url,
            "SEDIMENT_INGEST_TOKEN": "t",
        }
        interrupted = _process(code, env, stdin=json.dumps(request.as_dict()))
        assert interrupted.returncode == 73
        assert delivery.status(queue)["pending"] == 0
        assert delivery.replay(queue, env=env)["attempted"] == 0
        assert received == []
        assert delivery.enqueue(request, queue).status == "queued"
        assert delivery.replay(queue, env=env)["attempted"] == 1
        assert received[0][1] == request.body


@pytest.mark.parametrize("crash_after_receipt", [False, True])
def test_process_death_at_ack_boundary_preserves_transport_truth(
    delivery, tmp_path, crash_after_receipt
):
    queue = tmp_path / "queue"
    body = b'{ "capture_id":"unchanged", "time":123 }\n'
    with server(
        [
            (200, b'{"fact_id":"retained","stored":true}'),
            (200, b'{"fact_id":"retained","stored":false}'),
        ]
    ) as (url, received):
        request = delivery.prepare_request("gateway", url, body)
        delivery.enqueue(request, queue)
        setup = (
            """
def stop(*args):
    os._exit(73)
d._checkpoint = stop
"""
            if crash_after_receipt
            else """
def stop(*args):
    os._exit(73)
d._record_receipt = stop
"""
        )
        code = (
            "import os\nfrom sediment_cli import delivery as d\n"
            + setup
            + "d.replay(os.environ['SEDIMENT_DELIVERY_DIR'])\n"
        )
        env = {
            "SEDIMENT_DELIVERY_DIR": str(queue),
            "SEDIMENT_INGEST_URL": url,
            "SEDIMENT_GATEWAY_INGEST_TOKEN": "t",
        }
        assert _process(code, env).returncode == 73
        # Dead worker lease recovers immediately without blocking replay.
        assert delivery.status(queue)["worker_running"] is False
        assert delivery.status(queue)["pending"] == (0 if crash_after_receipt else 1)
        resumed = subprocess.run(
            [sys.executable, "-m", "sediment_cli.delivery", "replay"],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert resumed.returncode == 0
        assert len(received) == (1 if crash_after_receipt else 2)
        assert all(row[1] == body for row in received)
        assert delivery.status(queue)["pending"] == 0
        with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
            row = conn.execute(
                "SELECT delivery_id, fact_id, stored, body FROM deliveries WHERE delivery_id = ?",
                (request.delivery_id,),
            ).fetchone()
        assert row == (request.delivery_id, "retained", int(crash_after_receipt), None)


def test_real_watch_process_owns_lock_and_sigterm_is_graceful(delivery, tmp_path):
    import time

    queue = tmp_path / "queue"
    env = {
        **os.environ,
        "SEDIMENT_DELIVERY_DIR": str(queue),
        "SEDIMENT_EVENTS_ENDPOINT": "http://127.0.0.1:9",
        "SEDIMENT_INGEST_TOKEN": "t",
    }
    worker = subprocess.Popen(
        [sys.executable, "-m", "sediment_cli.delivery", "replay", "--watch"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 3
        while (
            not delivery.status(queue)["worker_running"] and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert delivery.status(queue)["worker_running"]
        assert delivery.replay(queue, env=env)["worker_busy"]
        worker.terminate()
        output, errors = worker.communicate(timeout=3)
        assert worker.returncode == 0, errors
        assert "attempted" in json.loads(output)
        assert not delivery.status(queue)["worker_running"]
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.communicate(timeout=3)


def test_batch_limit_and_retryable_failure_do_not_starve_siblings(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    monkeypatch.setattr(delivery.secrets, "randbelow", lambda _bound: 0)
    with server([(503, b"fail")] + [(200, EVENTS_ACK)] * 33) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        requests = [
            delivery.prepare_request("events", url, str(i).encode()) for i in range(34)
        ]
        for request in requests:
            assert delivery.enqueue(request, queue).status == "queued"
            clock[0] += 0.001
        result = delivery.replay(queue, env=env)
        assert result["attempted"] == 32
        assert result["pending"] == 1
        assert result["acknowledged"] == 31
        assert received[0][1] == b"0"
        assert delivery.status(queue)["pending"] == 3
        before_deadline = delivery.replay(queue, env=env)
        assert before_deadline["attempted"] == before_deadline["acknowledged"] == 2
        assert delivery.status(queue)["pending"] == 1
        clock[0] += 1.1
        after_deadline = delivery.replay(queue, env=env)
        assert after_deadline["attempted"] == after_deadline["acknowledged"] == 1
        assert received[-1][1] == b"0"
        assert delivery.status(queue)["pending"] == 0


def test_byte_capacity_receipt_cap_and_fixed_defaults(delivery, tmp_path, monkeypatch):
    assert (
        delivery.MAX_ACTIVE_BYTES,
        delivery.MAX_ACTIVE_ENTRIES,
        delivery.MAX_ENTRY_BYTES,
    ) == (256 * 1024 * 1024, 2048, 8 * 1024 * 1024)
    assert (delivery.MAX_BATCH_ATTEMPTS, delivery.MAX_BACKOFF_SECONDS) == (32, 60)
    queue = tmp_path / "queue"
    monkeypatch.setattr(delivery, "MAX_ACTIVE_BYTES", 5)
    monkeypatch.setattr(delivery, "MAX_RECEIPTS", 2)
    assert (
        delivery.enqueue(
            delivery.prepare_request("events", "http://localhost:9", b"12345"), queue
        ).status
        == "queued"
    )
    for _ in range(4):
        assert (
            delivery.enqueue(
                delivery.prepare_request("events", "http://localhost:9", b"x"), queue
            ).reason
            == "buffer_full"
        )
    assert delivery.status(queue)["active_bytes"] == 5
    assert delivery.status(queue)["receipts"] == {"buffer_full": 2}


def test_standalone_file_and_public_cli_dispatch(delivery, tmp_path):
    standalone = tmp_path / "delivery.py"
    standalone.write_bytes(Path(delivery.__file__).read_bytes())
    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://localhost:9", b"{}")
    run = subprocess.run(
        [sys.executable, "-I", str(standalone), "enqueue", "--directory", str(queue)],
        input=json.dumps(request.as_dict()),
        capture_output=True,
        text=True,
        timeout=10,
        cwd=tmp_path,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["delivery_id"] == request.delivery_id
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "sediment_cli.cli",
            "delivery",
            "status",
            "--directory",
            str(queue),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["pending"] == 1


def test_ancestor_symlink_and_nonterminal_receipt_are_rejected(delivery, tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    request = delivery.prepare_request("events", "http://localhost:9", b"preserve")
    assert delivery.enqueue(request, link / "queue").reason == "unsafe_storage"
    assert not (target / "queue").exists()
    queue = tmp_path / "queue"
    delivery.enqueue(request, queue)
    other_id = "00000000-0000-4000-8000-000000000001"
    with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO deliveries (delivery_id, status, reason, completed_at) "
                "VALUES (?, 'declined', 'buffered', ?)",
                (other_id, delivery.time.time()),
            )
        row = conn.execute(
            "SELECT body FROM deliveries WHERE delivery_id = ?", (request.delivery_id,)
        ).fetchone()
    assert row == (b"preserve",)


def test_slow_failing_full_batch_cannot_starve_fresh_entry(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    original = delivery._send_prepared

    def slow_failure(request, token):
        result = original(request, token)
        if result.status == "pending":
            clock[0] += 5
        return result

    monkeypatch.setattr(delivery, "_send_prepared", slow_failure)
    # Model elapsed time for the actual HTTP failures; don't spend160s sleeping.
    with server([(503, b"{}")] * 32 + [(200, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        for index in range(33):
            delivery.enqueue(
                delivery.prepare_request("events", url, str(index).encode()), queue
            )
            clock[0] += 1
        first = delivery.replay(queue, env=env)
        assert first["attempted"] == first["pending"] == 32
        assert received[-1][1] == b"31"
        delivery.replay(queue, env=env)
        assert received[32][1] == b"32"


def test_already_expired_row_is_not_sent(delivery, tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    real_expire = delivery._expire_overdue

    def hide_completed_expire(conn, now, delivery_id=None):
        if delivery_id is None:
            return False
        real_expire(conn, now, delivery_id)
        return False

    monkeypatch.setattr(delivery, "_expire_overdue", hide_completed_expire)
    with server([(200, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        request = delivery.prepare_request("events", url, b"do-not-send")
        assert delivery.enqueue(request, queue).status == "queued"
        clock[0] += delivery.REPLAY_WINDOW_SECONDS + 1
        assert delivery.replay(queue, env=env)["attempted"] == 0
        assert received == []
        assert delivery.status(queue)["receipts"] == {"expired": 1}


def test_weakened_buffer_is_refused_without_rewriting_rows(delivery, tmp_path):
    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"preserve")
    assert delivery.enqueue(request, queue).status == "queued"
    database = queue / delivery.DB_FILENAME
    with sqlite3.connect(database) as conn:
        create_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'deliveries'"
        ).fetchone()[0]
        weakened = create_sql.replace(
            delivery._UUID_GLOB, "????????-????-????-????-????????????"
        )
        conn.execute("ALTER TABLE deliveries RENAME TO deliveries_old")
        conn.execute(weakened)
        conn.execute("INSERT INTO deliveries SELECT * FROM deliveries_old")
        conn.execute("DROP TABLE deliveries_old")
    assert (
        delivery.enqueue(
            delivery.prepare_request("events", "http://127.0.0.1:9", b"more"), queue
        ).status
        == "declined"
    )
    with sqlite3.connect(database) as conn:
        assert conn.execute(
            "SELECT body FROM deliveries WHERE delivery_id = ?",
            (request.delivery_id,),
        ).fetchone() == (b"preserve",)


def test_expiration_is_rechecked_before_each_http_attempt(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    original = delivery._send_prepared

    def cross_expiration(request, token):
        result = original(request, token)
        clock[0] += 5
        return result

    monkeypatch.setattr(delivery, "_send_prepared", cross_expiration)
    with server([(200, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        for body in (b"first", b"second"):
            delivery.enqueue(delivery.prepare_request("events", url, body), queue)
            clock[0] += 0.01
        clock[0] += delivery.REPLAY_WINDOW_SECONDS - 2
        assert delivery.replay(queue, env=env)["attempted"] == 1
        assert len(received) == 1
        assert delivery.status(queue)["receipts"] == {
            "events_delivered": 1,
            "expired": 1,
        }


def test_dns_timeout_has_no_late_payload_and_bounded_resolver(delivery, monkeypatch):
    import time

    release = threading.Event()
    entered = threading.Event()
    original = delivery.socket.getaddrinfo
    calls = []

    def blocked(*args, **kwargs):
        calls.append(args)
        entered.set()
        release.wait(3)
        return original(*args, **kwargs)

    with server([(200, EVENTS_ACK)]) as (url, received):
        monkeypatch.setattr(delivery.socket, "getaddrinfo", blocked)
        monkeypatch.setattr(delivery, "HTTP_TIMEOUT_SECONDS", 0.1)
        request = delivery.prepare_request("events", url, b"{}")
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        try:
            started = time.monotonic()
            assert delivery.send_once(request, env=env).reason == "transport_failure"
            assert entered.is_set()
            assert delivery.send_once(request, env=env).reason == "transport_failure"
            assert time.monotonic() - started < 0.5
            assert len(calls) == 1
        finally:
            release.set()
            assert delivery._DNS_LOCK.acquire(timeout=3)
            delivery._DNS_LOCK.release()
        assert received == []


def test_maximum_body_fits_bounded_cli_request(delivery, tmp_path):
    queue = tmp_path / "queue"
    body = b"x" * delivery.MAX_ENTRY_BYTES
    request = delivery.prepare_request("events", "http://localhost:9", body)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sediment_cli.delivery",
            "enqueue",
            "--directory",
            str(queue),
        ],
        input=json.dumps(request.as_dict()),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert delivery.status(queue)["pending_bytes"] == delivery.MAX_ENTRY_BYTES
    with pytest.raises(delivery.DeliveryError, match="entry_too_large"):
        delivery.prepare_request("events", "http://localhost:9", body + b"x")


def test_corrupt_payload_is_declined_and_private_files_required(delivery, tmp_path):
    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://localhost:9", b"preserve")
    delivery.enqueue(request, queue)
    buffer_file = queue / delivery.DB_FILENAME
    with sqlite3.connect(str(buffer_file)) as conn:
        conn.execute(
            "UPDATE deliveries SET body = ? WHERE delivery_id = ?",
            (b"preservX", request.delivery_id),
        )
    assert delivery.replay(queue, env={})["attempted"] == 0
    assert delivery.status(queue)["receipts"] == {"invalid_record": 1}
    buffer_file.chmod(0o640)
    assert (
        delivery.enqueue(
            delivery.prepare_request("events", "http://localhost:9", b"another"), queue
        ).reason
        == "unsafe_storage"
    )
    buffer_file.chmod(0o600)
    os.link(buffer_file, tmp_path / "linked-db")
    assert (
        delivery.enqueue(
            delivery.prepare_request("events", "http://localhost:9", b"another"), queue
        ).reason
        == "unsafe_storage"
    )


def test_fsync_failure_has_no_success_or_sensitive_diagnostic(
    delivery, tmp_path, monkeypatch, caplog
):
    queue = tmp_path / "queue"
    queue.mkdir(mode=0o700)

    def unavailable(fd):
        raise OSError("sensitive filesystem exception")

    monkeypatch.setattr(delivery.os, "fsync", unavailable)
    request = delivery.prepare_request(
        "events", "http://localhost:9", b"secret payload"
    )
    result = delivery.enqueue(request, queue)
    assert (result.status, result.reason) == ("declined", "storage_unavailable")
    assert request.delivery_id in caplog.text
    assert "sensitive" not in caplog.text and "secret payload" not in caplog.text
    assert delivery.status(queue)["pending"] == 0


@pytest.mark.parametrize(
    "code,expected",
    [
        (408, "pending"),
        (429, "pending"),
        (500, "pending"),
        (403, "blocked"),
        (422, "blocked"),
        (302, "blocked"),
    ],
)
def test_http_failure_statuses_are_classified(delivery, code, expected):
    with server([(code, b"private body")]) as (url, received):
        result = delivery.send_once(
            delivery.prepare_request("events", url, b"{}"),
            env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"},
        )
        assert result.status == expected
        assert len(received) == 1


def test_concurrent_publishers_preserve_every_complete_record(delivery, tmp_path):
    queue = tmp_path / "queue"
    children = []
    try:
        for index in range(8):
            request = delivery.prepare_request(
                "events", "http://localhost:9", str(index).encode()
            )
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "sediment_cli.delivery",
                    "enqueue",
                    "--directory",
                    str(queue),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            process.stdin.write(json.dumps(request.as_dict()))
            process.stdin.close()
            process.stdin = None
            children.append(process)
        for process in children:
            output, errors = process.communicate(timeout=10)
            assert process.returncode == 0, errors
            assert json.loads(output)["status"] == "queued"
        assert delivery.status(queue)["pending"] == 8
        assert not list(queue.glob("*.entry"))
        assert not list(queue.glob("*.lock"))
        buffer_file = queue / delivery.DB_FILENAME
        assert buffer_file.stat().st_mode & 0o777 == 0o600
        with sqlite3.connect(str(buffer_file)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM deliveries WHERE completed_at IS NULL"
                ).fetchone()[0]
                == 8
            )
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=3)


def test_racing_publishers_all_open_a_fresh_enqueue_lock(delivery, tmp_path):
    # Publishers block on stdin, so each round releases all of them at once
    # into a fresh directory to race on creating the database.
    code = """
import json, sys
from sediment_cli import delivery as d
for line in sys.stdin:
    directory, request = json.loads(line)
    result = d.enqueue(d.request_from_dict(request), directory)
    print(result.status, result.reason, flush=True)
"""
    publishers = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    try:
        for round_ in range(25):
            queue = tmp_path / str(round_)
            lines = [
                json.dumps(
                    [
                        str(queue),
                        delivery.prepare_request(
                            "events", "http://localhost:9", b"x"
                        ).as_dict(),
                    ]
                )
                + "\n"
                for _ in publishers
            ]
            for process, line in zip(publishers, lines):
                process.stdin.write(line)
                process.stdin.flush()
            results = [process.stdout.readline() for process in publishers]
            assert results == ["queued buffered\n"] * len(publishers), f"round {round_}"
            assert delivery.status(queue)["pending"] == len(publishers)
    finally:
        for process in publishers:
            process.kill()
            process.communicate(timeout=3)


@pytest.mark.parametrize(
    "url", ["http://api:8000", "http://remote.example", "http://10.0.0.1:8000"]
)
def test_gateway_http_requires_explicit_origin_before_credentials(
    delivery, url, monkeypatch
):
    request = delivery.prepare_request("gateway", url, b"{}")
    monkeypatch.setattr(
        delivery, "_credential", lambda *args: pytest.fail("read credentials")
    )
    result = delivery.send_once(request, env={"SEDIMENT_INGEST_URL": url})
    assert (result.status, result.reason) == ("blocked", "configuration_invalid")


@pytest.mark.parametrize(
    "origin",
    [
        "http://api",
        "http://api:8001",
        "http://other:8000",
        "https://api:8000",
        "http://api:8000/path",
        "http://user@api:8000",
        "http://api:8000?",
        "http://api:8000#",
        "http://api:8000\n",
    ],
)
def test_gateway_exception_does_not_widen_destination(delivery, origin):
    with pytest.raises(delivery.DeliveryError, match="configuration_invalid"):
        delivery.configured_destination(
            "gateway",
            {
                "SEDIMENT_INGEST_URL": "http://api:8000",
                "SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN": origin,
            },
        )


def test_exact_gateway_origin_exception_does_not_apply_to_events(delivery):
    env = {
        "SEDIMENT_INGEST_URL": "http://api:8000",
        "SEDIMENT_EVENTS_ENDPOINT": "http://api:8000",
        "SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN": "http://api:8000",
    }
    assert (
        delivery.configured_destination("gateway", env)
        == "http://api:8000/ingest/gateway"
    )
    with pytest.raises(delivery.DeliveryError, match="configuration_invalid"):
        delivery.configured_destination("events", env)


def test_gateway_replay_policy_removal_preserves_prepared_bytes(
    delivery, tmp_path, monkeypatch
):
    request = delivery.prepare_request(
        "gateway", "http://api:8000", b'{"private":"prepared"}'
    )
    queue = tmp_path / "queue"
    delivery.enqueue(request, queue)
    monkeypatch.setattr(
        delivery, "_credential", lambda *args: pytest.fail("read credentials")
    )
    result = delivery.replay(queue, env={"SEDIMENT_INGEST_URL": "http://api:8000"})
    assert result["attempted"] == 0
    assert delivery.status(queue)["blocked"] == 1
    assert any(request.body in p.read_bytes() for p in queue.iterdir())


def test_gateway_local_origin_direct_and_replay_use_live_policy(
    delivery, tmp_path, monkeypatch
):
    import socket

    resolve = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *args, **kwargs: resolve(
            "127.0.0.1" if host == "api" else host, *args, **kwargs
        ),
    )
    with server([(200, b'{"fact_id":"retained","stored":true}')]) as (
        loopback,
        received,
    ):
        origin = loopback.replace("127.0.0.1", "api")
        env = {
            "SEDIMENT_INGEST_URL": origin,
            "SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN": origin,
            "SEDIMENT_GATEWAY_INGEST_TOKEN": "synthetic",
        }
        request = delivery.prepare_request("gateway", origin, b'{"private":"prepared"}')
        assert delivery.send_once(request, env=env).status == "acknowledged"
        queue = tmp_path / "queue"
        delivery.enqueue(request, queue)
        removed = {
            k: v for k, v in env.items() if k != "SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN"
        }
        assert delivery.replay(queue, env=removed)["attempted"] == 0
        assert len(received) == 1
        assert delivery.status(queue)["blocked"] == 1
        assert any(request.body in p.read_bytes() for p in queue.iterdir())
        assert delivery.replay(queue, env=env, retry_blocked=True)["acknowledged"] == 1
        assert len(received) == 2
        assert received[0] == received[1]


def test_concurrent_multiprocess_enqueue_and_drain_loses_zero_envelopes(
    delivery, tmp_path
):
    import time

    queue = tmp_path / "queue"
    expected = {f'{{"seq":{i}}}'.encode() for i in range(16)}
    with server([(200, EVENTS_ACK)]) as (url, received):
        env = {
            **os.environ,
            "SEDIMENT_DELIVERY_DIR": str(queue),
            "SEDIMENT_EVENTS_ENDPOINT": url,
            "SEDIMENT_INGEST_TOKEN": "token",
        }
        worker = subprocess.Popen(
            [sys.executable, "-m", "sediment_cli.delivery", "replay", "--watch"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        publishers = []
        try:
            for body in expected:
                req = delivery.prepare_request("events", url, body)
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "sediment_cli.delivery",
                        "enqueue",
                        "--directory",
                        str(queue),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(req.as_dict()))
                proc.stdin.close()
                proc.stdin = None
                publishers.append(proc)
            for proc in publishers:
                out, err = proc.communicate(timeout=10)
                assert proc.returncode == 0, err
                assert json.loads(out)["status"] == "queued"
            deadline = time.monotonic() + 10
            while len(received) < len(expected) and time.monotonic() < deadline:
                time.sleep(0.05)
            worker.terminate()
            _, worker_err = worker.communicate(timeout=5)
            assert worker.returncode == 0, worker_err
        finally:
            for proc in publishers:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=3)
            if worker.poll() is None:
                worker.kill()
                worker.communicate(timeout=3)
        assert {body for _, body, _ in received} == expected
        assert len(received) == len(expected)
        assert delivery.status(queue)["pending"] == 0
        assert delivery.status(queue)["receipts"] == {"events_delivered": len(expected)}


def test_legacy_private_entry_file_is_ignored_without_blocking_sqlite(
    delivery, tmp_path
):
    queue = tmp_path / "queue"
    queue.mkdir(mode=0o700)
    legacy = queue / "00000000-0000-4000-8000-000000000099.entry"
    legacy.write_bytes(b"legacy-spool-bytes")
    legacy.chmod(0o600)
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b'{"sqlite":true}')
        assert delivery.enqueue(request, queue).status == "queued"
        assert delivery.status(queue)["pending"] == 1
        result = delivery.replay(
            queue, env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        )
        assert result["acknowledged"] == 1
        assert received == [("/v1/events", b'{"sqlite":true}', "Bearer t")]
        assert legacy.read_bytes() == b"legacy-spool-bytes"


def test_inprocess_status_does_not_drop_worker_lock(delivery, tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    original = delivery._send_prepared
    seen: dict[str, object] = {}

    def during_send(request, token):
        seen["running"] = delivery.status(queue)["worker_running"]
        seen["busy"] = delivery.replay(queue, env=env)["worker_busy"]
        return original(request, token)

    monkeypatch.setattr(delivery, "_send_prepared", during_send)
    with server([(200, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        request = delivery.prepare_request("events", url, b"held")
        assert delivery.enqueue(request, queue).status == "queued"
        assert delivery.replay(queue, env=env)["acknowledged"] == 1
        assert received == [("/v1/events", b"held", "Bearer t")]
    assert seen == {"running": True, "busy": True}


def test_corrupt_destination_is_scrubbed_as_invalid_record(delivery, tmp_path):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"keep-shape")
        assert delivery.enqueue(request, queue).status == "queued"
        with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
            conn.execute(
                "UPDATE deliveries SET destination = ? WHERE delivery_id = ?",
                ("not a url", request.delivery_id),
            )
        result = delivery.replay(
            queue, env={"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        )
        assert result["attempted"] == 0
        assert received == []
        assert delivery.status(queue)["pending"] == 0
        assert delivery.status(queue)["receipts"] == {"invalid_record": 1}


def test_worker_lock_blocks_second_worker_across_long_batch(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    original = delivery._send_prepared
    busy_observations: list[bool] = []

    def slow_send(request, token):
        clock[0] += 20
        if len(busy_observations) == 0 and clock[0] > start + 60:
            busy_observations.append(
                bool(delivery.replay(queue, env=env)["worker_busy"])
            )
        return original(request, token)

    monkeypatch.setattr(delivery, "_send_prepared", slow_send)
    with server([(200, EVENTS_ACK)] * 5) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        for i in range(5):
            req = delivery.prepare_request("events", url, f"msg-{i}".encode())
            assert delivery.enqueue(req, queue).status == "queued"
        start = clock[0]
        summary = delivery.replay(queue, env=env)
        assert summary["acknowledged"] == 5
        assert busy_observations == [True]
        assert len(received) == 5


def test_enqueue_early_return_still_checkpoints_expired_payloads(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    secret = b"expired-secret-body-must-vanish-from-wal"
    old_req = delivery.prepare_request("events", "http://127.0.0.1:9", secret)
    assert delivery.enqueue(old_req, queue).status == "queued"
    clock[0] += delivery.REPLAY_WINDOW_SECONDS + 1
    dup = delivery.enqueue(old_req, queue)
    assert dup.status == "declined"
    assert dup.reason == "identity_conflict"
    on_disk = b"".join(p.read_bytes() for p in queue.iterdir() if p.is_file())
    assert secret not in on_disk


def test_non_hex_delivery_id_is_rejected(delivery, tmp_path):
    import hashlib

    queue = tmp_path / "queue"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"preserve")
    assert delivery.enqueue(request, queue).status == "queued"
    body = b"x"
    with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO deliveries (delivery_id, channel, destination, body, "
                "sha256, captured_at, enqueued_at, status, reason) "
                "VALUES (?, 'events', 'http://127.0.0.1:9/v1/events', ?, ?, ?, ?, "
                "'pending', 'buffered')",
                (
                    "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz",
                    body,
                    hashlib.sha256(body).hexdigest(),
                    request.captured_at,
                    delivery.time.time(),
                ),
            )


@pytest.mark.parametrize("version", [0, 1, 99])
def test_unknown_buffer_version_is_declined(delivery, tmp_path, version):
    queue = tmp_path / "queue"
    kept = delivery.prepare_request("events", "http://127.0.0.1:9", b"keep-me")
    assert delivery.enqueue(kept, queue).status == "queued"
    with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
        conn.execute(f"PRAGMA user_version = {version}")
    declined = delivery.enqueue(
        delivery.prepare_request("events", "http://127.0.0.1:9", b"next"), queue
    )
    assert (declined.status, declined.reason) == ("declined", "invalid_record")
    with pytest.raises(delivery.DeliveryError, match="invalid_record"):
        delivery.status(queue)
    with sqlite3.connect(str(queue / delivery.DB_FILENAME)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (version,)
        assert conn.execute("SELECT body FROM deliveries").fetchall() == [(b"keep-me",)]


def test_checkpoint_retries_until_the_reader_releases(delivery, tmp_path, monkeypatch):
    import time

    queue = tmp_path / "queue"
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    secret = b"reader-blocked-secret-must-leave-wal"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", secret)
    assert delivery.enqueue(request, queue).status == "queued"
    reader = sqlite3.connect(str(queue / delivery.DB_FILENAME), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM deliveries").fetchone()
    clock[0] += delivery.REPLAY_WINDOW_SECONDS + 1
    released = False
    wait = time.sleep

    def release_on_wait(seconds: float) -> None:
        nonlocal released
        if not released:
            released = True
            reader.execute("ROLLBACK")
            reader.close()
        wait(seconds)

    monkeypatch.setattr(time, "sleep", release_on_wait)
    dup = delivery.enqueue(request, queue)
    assert (dup.status, dup.reason) == ("declined", "identity_conflict")
    on_disk = b"".join(p.read_bytes() for p in queue.iterdir() if p.is_file())
    assert secret not in on_disk
    assert released


def test_checkpoint_timeout_preserves_terminal_disposition(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    monkeypatch.setattr(delivery, "BUSY_TIMEOUT_MS", 40)
    secret = b"checkpoint-timeout-secret-stays-until-retry"
    request = delivery.prepare_request("events", "http://127.0.0.1:9", secret)
    assert delivery.enqueue(request, queue).status == "queued"
    reader = sqlite3.connect(str(queue / delivery.DB_FILENAME), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM deliveries").fetchone()
    clock[0] += delivery.REPLAY_WINDOW_SECONDS + 1
    dup = delivery.enqueue(request, queue)
    assert (dup.status, dup.reason) == ("declined", "identity_conflict")
    blocked = b"".join(p.read_bytes() for p in queue.iterdir() if p.is_file())
    assert secret in blocked
    reader.execute("ROLLBACK")
    reader.close()
    with delivery._open_db(queue, create=False) as (conn, _dir_fd):
        assert conn is not None
        delivery._checkpoint(conn)
    scrubbed = b"".join(p.read_bytes() for p in queue.iterdir() if p.is_file())
    assert secret not in scrubbed


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("https://ingest.example.com", "https://ingest.example.com/v1/events"),
        (
            "https://ingest.example.com/v1/events",
            "https://ingest.example.com/v1/events",
        ),
        ("http://127.0.0.1:8000/v1/events/", "http://127.0.0.1:8000/v1/events"),
        ("http://[::1]:8000", "http://[::1]:8000/v1/events"),
    ],
)
def test_events_channel_normalizes_origin_and_events_path(
    delivery, configured: str, expected: str
) -> None:
    assert (
        delivery.configured_destination(
            "events", {"SEDIMENT_EVENTS_ENDPOINT": configured}
        )
        == expected
    )


@pytest.mark.parametrize(
    ("body", "expected_status", "expected_reason"),
    [
        (
            b'{"stored":1,"duplicates":0,"skipped":{}}',
            "acknowledged",
            "events_delivered",
        ),
        (
            b'{"stored":0,"duplicates":2,"skipped":{"invalid_event":1}}',
            "acknowledged",
            "events_delivered",
        ),
        (
            b'{"stored":0,"duplicates":0,"skipped":1}',
            "pending",
            "events_skipped",
        ),
        (
            b'{"stored":0,"duplicates":0,"skipped":{"invalid_event":1}}',
            "pending",
            "events_skipped",
        ),
        (
            b'{"stored":0,"duplicates":0,"skipped":{"invalid_event":1},"retryable_skips":0}',
            "declined",
            "events_rejected",
        ),
        (
            b'{"stored":0,"duplicates":0,"skipped":1,"retryable_skips":0}',
            "pending",
            "invalid_acknowledgment",
        ),
        (
            b'{"stored":0,"duplicates":0,"skipped":{"unsupported_kind":1,"invalid_event":1},"retryable_skips":1}',
            "pending",
            "events_skipped",
        ),
        (
            b'{"stored":1,"duplicates":0,"skipped":{"invalid_event":1},"retryable_skips":0}',
            "acknowledged",
            "events_delivered",
        ),
        (
            b'{"stored":0,"duplicates":0,"skipped":{"invalid_event":1},"retryable_skips":false}',
            "pending",
            "invalid_acknowledgment",
        ),
        (b"{}", "pending", "invalid_acknowledgment"),
        (
            b'{"stored":true,"duplicates":0,"skipped":{}}',
            "pending",
            "invalid_acknowledgment",
        ),
        (
            b'{"stored":-1,"duplicates":0,"skipped":{}}',
            "pending",
            "invalid_acknowledgment",
        ),
        (
            b'{"stored":1,"duplicates":0,"skipped":{"a":true}}',
            "pending",
            "invalid_acknowledgment",
        ),
        (
            b'{"stored":1,"duplicates":0,"skipped":{},"extra":1}',
            "pending",
            "invalid_acknowledgment",
        ),
    ],
)
def test_events_channel_acknowledgment_validation(
    delivery, body: bytes, expected_status: str, expected_reason: str
) -> None:
    with server([(200, body)]) as (url, _received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        req = delivery.prepare_request(
            "events", url, b'{"schema_version":1,"events":[]}'
        )
        disp = delivery.send_once(req, env=env)
        assert (disp.status, disp.reason) == (expected_status, expected_reason)


def test_events_channel_sqlite_enqueue_and_replay(delivery, tmp_path) -> None:
    queue = tmp_path / "queue"
    payload = b'{"schema_version":1,"events":[]}'

    with server([(200, b'{"stored":0,"duplicates":0,"skipped":{}}')]) as (
        url,
        received,
    ):
        env = {
            "SEDIMENT_EVENTS_ENDPOINT": f"{url}/v1/events",
            "SEDIMENT_INGEST_TOKEN": "token",
        }
        req = delivery.prepare_request("events", f"{url}/v1/events", payload)
        assert req.destination == f"{url}/v1/events"
        assert delivery.enqueue(req, queue).status == "queued"
        summary = delivery.replay(queue, env=env)
        assert summary["acknowledged"] == 1
        assert received == [("/v1/events", payload, "Bearer token")]
        assert delivery.status(queue)["receipts"] == {"events_delivered": 1}


def test_retired_otlp_channel_is_rejected(delivery):
    with pytest.raises(delivery.DeliveryError, match="invalid_request"):
        delivery.prepare_request("otlp", "http://localhost:9", b"{}")


def test_old_channel_bytes_are_never_retargeted_or_consumed(delivery, tmp_path):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"old body")
        assert delivery.enqueue(request, queue).status == "queued"
        with sqlite3.connect(queue / delivery.DB_FILENAME) as conn:
            # Simulate a row allowed by a previous version-2 CHECK constraint.
            conn.execute("PRAGMA ignore_check_constraints=ON")
            conn.execute("UPDATE deliveries SET channel='otlp'")
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        result = delivery.replay(queue, env=env)
        assert result["blocked"] == 1 and result["attempted"] == 0
        assert not received
        with sqlite3.connect(queue / delivery.DB_FILENAME) as conn:
            assert conn.execute("SELECT body FROM deliveries").fetchone() == (
                request.body,
            )


def test_watch_retries_each_initially_blocked_entry_once(
    delivery, tmp_path, monkeypatch
):
    queue = tmp_path / "queue"
    monkeypatch.setattr(delivery, "MAX_BATCH_ATTEMPTS", 1)
    stopped = threading.Event()
    polls = 0

    def poll(_seconds):
        nonlocal polls
        polls += 1
        if polls == 3:
            stopped.set()

    monkeypatch.setattr(stopped, "wait", poll)
    with server([(403, b"{}"), (200, EVENTS_ACK)]) as (url, received):
        for body in (b"a", b"b"):
            assert (
                delivery.enqueue(
                    delivery.prepare_request("events", url, body), queue
                ).status
                == "queued"
            )
        assert delivery.replay(queue, env={})["blocked"] == 2
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "new"}
        delivery.watch(queue, env=env, retry_blocked=True, stop_event=stopped)
        assert sorted(row[1] for row in received) == [b"a", b"b"]
        assert delivery.status(queue)["blocked"] == 1


def test_failed_commit_leaves_worker_connection_reusable(delivery):
    with sqlite3.connect(":memory:", isolation_level=None) as conn:
        conn.execute("CREATE TABLE entries (id INTEGER)")

        def deny_commit(action, arg, *_):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_commit)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            with delivery._tx(conn):
                conn.execute("INSERT INTO entries VALUES (1)")
        conn.set_authorizer(None)
        with delivery._tx(conn):
            assert not conn.execute("SELECT * FROM entries").fetchall()


@pytest.mark.parametrize("code", [200, 503])
def test_busy_after_http_retries_only_the_state_write(
    delivery, tmp_path, monkeypatch, code
):
    queue = tmp_path / "queue"
    monkeypatch.setattr(delivery, "BUSY_TIMEOUT_MS", 40)
    send = delivery._send_prepared
    with server([(code, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        request = delivery.prepare_request("events", url, b"exact bytes")
        assert delivery.enqueue(request, queue).status == "queued"
        with sqlite3.connect(
            queue / delivery.DB_FILENAME, isolation_level=None
        ) as writer:

            def send_then_lock(req, token):
                result = send(req, token)
                writer.execute("BEGIN IMMEDIATE")
                return result

            def release(_seconds):
                writer.rollback()

            monkeypatch.setattr(delivery, "_send_prepared", send_then_lock)
            monkeypatch.setattr(delivery.time, "sleep", release)
            assert delivery.replay(queue, env=env)["attempted"] == 1
            assert delivery.replay(queue, env=env)["attempted"] == 0
            assert received == [("/v1/events", request.body, "Bearer token")]
            if code == 503:
                attempts, due, body = writer.execute(
                    "SELECT attempts,next_attempt,body FROM deliveries"
                ).fetchone()
                assert (
                    attempts == 1
                    and due > delivery.time.time()
                    and body == request.body
                )
            else:
                assert delivery.status(queue)["receipts"] == {"events_delivered": 1}


def test_late_ack_does_not_replace_expiration(delivery, tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    clock = [delivery.time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    send = delivery._send_prepared
    with server([(200, EVENTS_ACK)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        request = delivery.prepare_request("events", url, b"original")
        assert delivery.enqueue(request, queue).status == "queued"

        def expire_during_send(req, token):
            result = send(req, token)
            clock[0] += delivery.REPLAY_WINDOW_SECONDS
            other = delivery.prepare_request("events", url, b"new")
            assert delivery.enqueue(other, queue).status == "queued"
            return result

        monkeypatch.setattr(delivery, "_send_prepared", expire_during_send)
        assert delivery.replay(queue, env=env)["acknowledged"] == 0
        assert delivery.status(queue)["receipts"] == {"expired": 1}
        assert [row[1] for row in received] == [b"original"]


def test_checkpoint_fault_after_commit_never_triggers_direct_send(
    delivery, tmp_path, monkeypatch, caplog
):
    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        env = {
            "SEDIMENT_EVENTS_ENDPOINT": url,
            "SEDIMENT_INGEST_TOKEN": "t",
            "SEDIMENT_DELIVERY_DIR": str(queue),
        }
        assert (
            delivery.enqueue(
                delivery.prepare_request("events", url, b"old"), queue
            ).status
            == "queued"
        )
        now = delivery.time.time() + delivery.REPLAY_WINDOW_SECONDS
        monkeypatch.setattr(delivery.time, "time", lambda: now)

        def fail_checkpoint(conn):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(delivery, "_checkpoint", fail_checkpoint)
        request = delivery.prepare_request("events", url, b"new")
        assert delivery.deliver(request, env=env).status == "queued"
        assert delivery.status(queue)["pending"] == 1
        assert "delivery_checkpoint reason=storage_unavailable" in caplog.text
        assert not received


def test_incomplete_tls_handshake_never_sends_credentials(delivery, monkeypatch):
    import ssl
    from http.client import HTTPConnection

    handshakes = []

    def fail_handshake(context, sock, *, server_hostname):
        handshakes.append(server_hostname)
        raise ssl.SSLError("handshake failed")

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", fail_handshake)
    monkeypatch.setattr(
        HTTPConnection, "request", lambda *args: pytest.fail("sent before TLS")
    )
    with server([(200, EVENTS_ACK)]) as (url, received):
        endpoint = url.replace("http:", "https:")
        request = delivery.prepare_request("events", endpoint, b"private")
        env = {"SEDIMENT_EVENTS_ENDPOINT": endpoint, "SEDIMENT_INGEST_TOKEN": "token"}
        assert delivery.send_once(request, env=env).reason == "transport_failure"
        assert handshakes == ["127.0.0.1"]
        assert not received


def test_independent_connections_can_progress_together(delivery, monkeypatch):
    import socket
    from concurrent.futures import ThreadPoolExecutor

    rendezvous = threading.Barrier(2, timeout=3)
    connect = socket.socket.connect

    def simultaneous(sock, address):
        rendezvous.wait()
        return connect(sock, address)

    with server([(200, EVENTS_ACK)]) as (url, received):
        monkeypatch.setattr(socket.socket, "connect", simultaneous)
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [
                pool.submit(
                    delivery.send_once,
                    delivery.prepare_request("events", url, body),
                    env=env,
                )
                for body in (b"first", b"second")
            ]
            assert all(job.result().status == "acknowledged" for job in pending)
        assert sorted(body for _, body, _ in received) == [b"first", b"second"]


def test_status_readers_do_not_claim_worker_lock(delivery, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    queue = tmp_path / "queue"
    req = delivery.prepare_request("events", "http://127.0.0.1:9", b"payload")
    assert delivery.enqueue(req, queue).status == "queued"
    reading, resume = threading.Event(), threading.Event()
    connect = sqlite3.connect

    def pause(sql):
        if "SELECT reason" in sql and not reading.is_set():
            reading.set()
            resume.wait(5)

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(pause)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(delivery.status, queue)
        try:
            assert reading.wait(3)
            assert not delivery.status(queue)["worker_running"]
            assert not delivery.replay(queue, env={})["worker_busy"]
        finally:
            resume.set()
        assert not first.result()["worker_running"]


@pytest.mark.parametrize("once", [True, False])
def test_worker_starts_during_shared_status_probe(
    delivery, tmp_path, monkeypatch, once
):
    import fcntl
    from concurrent.futures import ThreadPoolExecutor

    queue = tmp_path / "queue"
    req = delivery.prepare_request("events", "http://127.0.0.1:9", b"payload")
    assert delivery.enqueue(req, queue).status == "queued"
    reading, collided, stop = threading.Event(), threading.Event(), threading.Event()
    flock = fcntl.flock
    configure = delivery._configuration

    def overlap(fd, op):
        try:
            flock(fd, op)
        except BlockingIOError:
            if op & fcntl.LOCK_EX:
                collided.set()
            raise
        if op & fcntl.LOCK_SH and not reading.is_set():
            reading.set()
            assert collided.wait(3)

    def stop_after_attempt(*args):
        stop.set()
        return configure(*args)

    monkeypatch.setattr(fcntl, "flock", overlap)
    monkeypatch.setattr(delivery, "_configuration", stop_after_attempt)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(delivery.status, queue)
        assert reading.wait(3)
        result = delivery.watch(queue, env={}, stop_event=stop, once=once)
        assert not reader.result()["worker_running"]
    assert collided.is_set()
    assert not result["worker_busy"]
    assert result["blocked"] == 1


def test_stalled_status_probe_reports_storage_busy(delivery, tmp_path, monkeypatch):
    import fcntl

    queue = tmp_path / "queue"
    with delivery._private_dir(queue, True) as (_, fd):
        fcntl.flock(fd, fcntl.LOCK_SH)
        monkeypatch.setattr(delivery, "BUSY_TIMEOUT_MS", 0)
        with pytest.raises(delivery.DeliveryError, match="storage_busy"):
            delivery.replay(queue, env={})


def test_deep_buffer_path_keeps_descriptor_usage_bounded(tmp_path):
    queue = tmp_path.joinpath(*(["p"] * 36))
    code = """
import os, resource
from sediment_cli import delivery
_, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (32, hard))
req = delivery.prepare_request("events", "http://localhost:9", b"body")
path = os.environ["SEDIMENT_DELIVERY_DIR"]
assert delivery.enqueue(req, path).status == "queued"
assert delivery.status(path)["pending"] == 1
"""
    result = _process(code, {"SEDIMENT_DELIVERY_DIR": str(queue)})
    assert result.returncode == 0, result.stderr


def test_watch_reports_storage_disappearing_at_startup(delivery, tmp_path, monkeypatch):
    def vanished(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(delivery.os, "mkdir", vanished)
    result = delivery.watch(tmp_path / "queue")
    assert result["error"] == "storage_unavailable"


def test_replay_distinguishes_missing_directory_from_empty_buffer(delivery, tmp_path):
    path = tmp_path / "missing"
    with pytest.raises(FileNotFoundError):
        delivery.replay(path)
    path.mkdir(mode=0o700)
    assert delivery.replay(path)["attempted"] == 0
    assert not list(path.iterdir())


@pytest.mark.parametrize("operation", [("status",), ("replay", False, False)])
def test_database_stat_failure_is_not_an_empty_queue(
    delivery, tmp_path, monkeypatch, capsys, operation
):
    queue = tmp_path / "queue"
    req = delivery.prepare_request("events", "http://127.0.0.1:9", b"payload")
    assert delivery.enqueue(req, queue).status == "queued"
    target = queue.resolve() / delivery.DB_FILENAME
    stat = os.stat

    def fail(path, *args, **kwargs):
        if path == target:
            # Path.exists() hides EBADF even on Python versions before 3.14.
            raise OSError(errno.EBADF, "stat failed")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", fail)
        assert delivery.run(str(queue), operation) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "storage_unavailable"
    assert delivery.status(queue)["pending"] == 1


def test_enqueue_capacity_does_not_load_other_payloads(delivery, tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    endpoint = "http://localhost:9"
    large = delivery.prepare_request("events", endpoint, bytes(1024 * 1024))
    assert delivery.enqueue(large, queue).status == "queued"
    connect = sqlite3.connect

    def bounded(*args, **kwargs):
        db = connect(*args, **kwargs)
        # A metadata-only count can read the length without materializing the BLOB.
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        return db

    monkeypatch.setattr(sqlite3, "connect", bounded)
    small = delivery.prepare_request("events", endpoint, b"{}")
    assert delivery.enqueue(small, queue).status == "queued"
    assert delivery.status(queue)["active_bytes"] == len(large.body) + len(small.body)


def test_replay_reports_failed_checkpoint_without_resending(
    delivery, tmp_path, monkeypatch, capsys
):
    def io_failure(db):
        raise sqlite3.OperationalError("disk I/O error")

    queue = tmp_path / "queue"
    with server([(200, EVENTS_ACK)]) as (url, received):
        req = delivery.prepare_request("events", url, b"private")
        assert delivery.enqueue(req, queue).status == "queued"
        monkeypatch.setenv("SEDIMENT_EVENTS_ENDPOINT", url)
        monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "token")
        monkeypatch.setattr(delivery, "_checkpoint", io_failure)
        assert delivery.run(str(queue), ("replay", False, False)) == 1
        summary = json.loads(capsys.readouterr().out)
        assert summary["error"] == "storage_unavailable"
        assert summary["acknowledged"] == 1
        assert delivery.status(queue)["receipts"] == {"events_delivered": 1}
        assert delivery.replay(queue)["attempted"] == 0
        assert len(received) == 1


@pytest.mark.parametrize("failure", [RuntimeError, PermissionError])
def test_dns_recovers_after_resolver_start_failure(delivery, monkeypatch, failure):
    def unavailable(thread):
        raise failure("thread creation failed")

    monkeypatch.setattr(delivery, "_DNS_LOCK", threading.Lock())
    with server([(200, EVENTS_ACK)]) as (url, received):
        request = delivery.prepare_request("events", url, b"{}")
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "t"}
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", unavailable)
            assert delivery.send_once(request, env=env).reason == "transport_failure"
        assert not delivery._DNS_LOCK.locked()
        assert delivery.send_once(request, env=env).status == "acknowledged"
        assert len(received) == 1


def test_busy_dns_does_not_start_another_resolver(delivery, monkeypatch):
    request = delivery.prepare_request("events", "http://localhost:9", b"{}")
    env = {
        "SEDIMENT_EVENTS_ENDPOINT": request.destination,
        "SEDIMENT_INGEST_TOKEN": "t",
    }
    monkeypatch.setattr(delivery, "HTTP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        threading.Thread, "start", lambda _: pytest.fail("resolver already active")
    )
    with delivery._DNS_LOCK:
        assert delivery.send_once(request, env=env).reason == "transport_failure"


def test_rejected_batch_leaves_the_buffer_after_one_attempt(delivery, tmp_path, caplog):
    queue = tmp_path / "queue"
    body = (
        b'{"stored":0,"duplicates":0,"skipped":{"invalid_event":1,"Bad key":1},'
        b'"retryable_skips":0}'
    )
    with server([(200, body)]) as (url, received):
        env = {"SEDIMENT_EVENTS_ENDPOINT": url, "SEDIMENT_INGEST_TOKEN": "token"}
        secret = b'{"schema_version":1,"events":["rejected-content"]}'
        request = delivery.prepare_request("events", url, secret)
        assert delivery.enqueue(request, queue).status == "queued"
        first = delivery.replay(queue, env=env)
        second = delivery.replay(queue, env=env)
    assert (first["attempted"], first["declined"], first["pending"]) == (1, 1, 0)
    assert second["attempted"] == 0
    assert len(received) == 1
    status = delivery.status(queue)
    assert (status["pending"], status["receipts"]) == (0, {"invalid_record": 1})
    assert "skipped=invalid_event" in caplog.text
    assert "Bad key" not in caplog.text
    assert secret not in b"".join(p.read_bytes() for p in queue.iterdir())


_FAKE_KEY = "sk-" + "a1b2c3d4" * 3
_REDACTION_CASES = [
    f"Authorization: Bearer {_FAKE_KEY}",
    "authorization = bearer abcdefghijklmnop1234==",
    "Bearer abcdefghijklmnop1234 tail",
    "Bearer short",
    f"key {_FAKE_KEY}, next",
    f"x{_FAKE_KEY}",
    'OPENAI_API_KEY="hunter2hunter2"',
    "api-key: abcdefghijklmnop",
    "my_api_key='abc",
    "--api-key=abcdefghijklmnop1234",
    '{"api_key": "a\\"b\\\\", "other": "kept"}',
    '{"X-Api-Key": "unterminated',
    "{'proxy-authorization': 'anything at all'}\nnext",
    '{"apikey": "", "keyboard": "kept"}',
    "[REDACTED_CREDENTIAL]",
    "api_key='[REDACTED_CREDENTIAL]'",
    "caf\u00e9 \u2028 plain",
]


def test_client_redaction_matches_core(delivery):
    # The hook archive can't import core, so it restates these rules.
    from collections import Counter

    from sediment_core import redaction

    assert delivery._MARKER == redaction.REDACTION_MARKER
    assert delivery._PLACEHOLDERS == redaction._PLACEHOLDER_CREDENTIALS
    names = "authorization Proxy-Authorization x_api_key api-key apikey MY_API_KEY key"
    for name in [*names.split(), "api_key_id", "my\n_api_key", "authorization_x"]:
        matched = bool(delivery._CREDENTIAL_KEY.fullmatch(name))
        assert matched == redaction._credential_key(name), name
    changed = 0
    for text in _REDACTION_CASES:
        clean = delivery._redact_text(text, set())
        assert clean == redaction._redact_text(text, Counter()), text
        assert delivery._redact_text(clean, set()) == clean
        changed += clean != text
    assert changed > 8


def test_client_redaction_cleans_the_stored_body_and_keeps_identities(
    delivery, tmp_path, monkeypatch
):
    secret, identity = "correct-horse-battery", f"session-{_FAKE_KEY}"
    payload = {
        "provider": "litellm",
        "session_id": identity,
        "payload": {
            "metadata": {"user_api_key": secret, "end_user": _FAKE_KEY},
            "messages": [
                {"role": "user", "content": f"line\n{secret}\n\u00e9 {_FAKE_KEY}"},
                {"arguments": json.dumps({"api_key": "tool-call-credential"})},
                {"role": "tool", "content": "tool-call-credential"},
            ],
            "score": 1.5,
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode()
    request = delivery.prepare_request("gateway", "http://127.0.0.1:9", body)
    for setting, redacted in (("", False), ("0", False), ("1", True)):
        monkeypatch.setenv("SEDIMENT_DELIVERY_REDACT", setting)
        queue = tmp_path / f"queue-{setting}"
        assert delivery.enqueue(request, queue).reason == "buffered"
        assert delivery.enqueue(request, queue).reason == "already_buffered"
        with sqlite3.connect(queue / delivery.DB_FILENAME) as db:
            [(stored,)] = db.execute("SELECT body FROM deliveries")
        if not redacted:
            assert stored == body
            continue
        on_disk = b"".join(p.read_bytes() for p in queue.iterdir())
        assert secret.encode() not in on_disk
        assert b"tool-call-credential" not in on_disk
        result = json.loads(stored)
        assert result["session_id"] == identity
        assert result["payload"]["metadata"]["end_user"] == _FAKE_KEY
        marker = delivery._MARKER
        content = result["payload"]["messages"][0]["content"]
        assert content == f"line\n{marker}\n\u00e9 {marker}"
        assert result["payload"]["score"] == 1.5


def test_client_redaction_never_stores_a_body_it_cannot_read(
    delivery, tmp_path, monkeypatch
):
    monkeypatch.setenv("SEDIMENT_DELIVERY_REDACT", "1")
    request = delivery.prepare_request("events", "http://127.0.0.1:9", b"{not json")
    result = delivery.deliver(
        request,
        env={"SEDIMENT_DELIVERY_DIR": str(tmp_path / "q"), **os.environ},
    )
    assert (result.status, result.reason) == ("declined", "redaction_failed")
    assert not (tmp_path / "q").exists()
    clean = b'{"schema_version": 1,  "events": []}'
    request = delivery.prepare_request("events", "http://127.0.0.1:9", clean)
    assert delivery._redact_body(request.body) is request.body


def test_buffer_redacts_nested_data_named_like_identities(delivery, tmp_path):
    secret = "synthetic-tool-value"
    identity = "call-" + _FAKE_KEY
    args = dict.fromkeys(("id", "model", "session_id", "file_path"), "Bearer " + secret)
    encoded = json.dumps({"api_key": secret}).replace("api_key", r"api\u005fkey")
    calls = [
        {
            "id": identity,
            "type": "function",
            "function": {"name": "example", "arguments": value},
        }
        for value in (args, encoded)
    ]
    body = json.dumps(
        {
            "provider": "litellm",
            "payload": {"messages": [{"role": "assistant", "tool_calls": calls}]},
        }
    ).encode()
    request = delivery.prepare_request("gateway", "http://127.0.0.1:9", body)
    queue = tmp_path / "queue"
    assert (
        delivery.enqueue(request, queue, env={"SEDIMENT_DELIVERY_REDACT": "1"}).status
        == "queued"
    )
    with sqlite3.connect(queue / delivery.DB_FILENAME) as db:
        [(stored,)] = db.execute("SELECT body FROM deliveries")
        assert secret.encode() not in b"".join(
            path.read_bytes() for path in queue.iterdir()
        )
    first, second = json.loads(stored)["payload"]["messages"][0]["tool_calls"]
    assert first["id"] == second["id"] == identity
    assert set(first["function"]["arguments"].values()) == {
        "Bearer " + delivery._MARKER
    }
    assert json.loads(second["function"]["arguments"]) == {"api_key": delivery._MARKER}


@pytest.mark.parametrize(
    "field",
    [
        "context_before",
        "context_after",
        "removed_text",
        "proposed",
    ],
)
def test_redaction_expansion_preserves_bounded_evidence(delivery, field):
    from sediment_capture import validate_native_events

    event = dict(
        kind="edit_observation",
        session_id="s",
        agent_harness="claude-code",
        file_path="file.py",
        tool_name="Edit",
        operation="replace",
        call_ref_kind="tool_call",
        call_ref_id="c",
        occurred_at="2026-07-24T01:00:00Z",
        context_before="a",
        context_after="b",
        context_coverage="complete",
        removed_text="old",
    )
    if field == "proposed":
        event["kind"] = "rejected_edit"
    else:
        event.update(applied_text="new", observed_file_text="new")
    limit = 4096 if field.startswith("context") else 256 * 1024
    suffix = "\napi_key=abcdefgh12345678"
    event[field] = "x" * (limit - len(suffix)) + suffix
    assert not validate_native_events([event], org_id="acme").skips
    body = json.dumps({"schema_version": 1, "events": [event]}).encode()
    clean = delivery._redact_body(body)
    assert suffix.encode() not in clean
    [bounded] = json.loads(clean)["events"]
    assert not validate_native_events([bounded], org_id="acme").skips
    from sediment_core import redact_fact

    assert bounded[field] == delivery._MARKER
    if field.startswith("context"):
        assert bounded["context_coverage"] == "partial"
    parsed = validate_native_events([bounded], org_id="acme")
    [item] = parsed.edit_observations or parsed.rejected_edits
    stored, _ = redact_fact(item)
    assert [entry.location for entry in stored.ingest_transformations] == [f"/{field}"]


def test_gateway_result_content_is_data_even_when_it_has_an_id(delivery):
    identity = "call-" + _FAKE_KEY
    content = {"type": "tool_call", "id": "Bearer " + "synthetic-tool-value"}
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": identity, "input": content}],
        },
        {"role": "tool", "tool_call_id": identity, "content": content},
        {"role": "tool", "tool_call_id": identity, "content": json.dumps(content)},
    ]
    body = json.dumps(
        {"provider": "litellm", "payload": {"messages": messages}}
    ).encode()
    result = delivery._redact_body(body)
    assert b"synthetic-tool-value" not in result
    call, structured, encoded = json.loads(result)["payload"]["messages"]
    assert (
        call["content"][0]["id"]
        == structured["tool_call_id"]
        == encoded["tool_call_id"]
        == identity
    )
    assert (
        structured["content"]
        == json.loads(encoded["content"])
        == {"type": "tool_call", "id": "Bearer " + delivery._MARKER}
    )


@pytest.mark.parametrize("encoded", [False, True])
def test_tool_result_credentials_propagate_before_buffering(
    delivery, tmp_path, encoded
):
    from sediment_capture.gateway import LiteLLMAdapter
    from sediment_core import redact_fact

    secret = "synthetic-tool-value"
    result = [{"api_key": secret}]
    content = json.dumps(result) if encoded else result
    payload = {
        "model": "test",
        "messages": [{"role": "tool", "tool_call_id": "t", "content": content}],
        "response": {
            "choices": [{"message": {"role": "assistant", "content": secret}}]
        },
    }
    body = json.dumps({"provider": "litellm", "payload": payload}).encode()
    request = delivery.prepare_request("gateway", "http://127.0.0.1:9", body)
    queue = tmp_path / "queue"
    assert (
        delivery.enqueue(request, queue, env={"SEDIMENT_DELIVERY_REDACT": "1"}).status
        == "queued"
    )
    with sqlite3.connect(queue / delivery.DB_FILENAME) as db:
        [(stored,)] = db.execute("SELECT body FROM deliveries")
        assert all(secret.encode() not in path.read_bytes() for path in queue.iterdir())
    for raw in (body, stored):
        call = LiteLLMAdapter().normalize(
            json.loads(raw)["payload"], session_id="s", user_id=None, org_id="acme"
        )
        fact, _ = redact_fact(call)
        assert secret not in fact.model_dump_json()
        assert fact.output_messages[0].parts[0].content == delivery._MARKER


def test_buffered_tool_name_cannot_supply_a_trainer_target(delivery):
    from sediment_capture.gateway import LiteLLMAdapter
    from sediment_core import redact_fact
    from sediment_export.trainer import TrainerMappingError, map_inference_call

    tool = {
        "id": "t",
        "type": "function",
        "function": {"name": _FAKE_KEY, "arguments": "{}"},
    }
    message = {"role": "assistant", "tool_calls": [tool]}
    payload = {
        "model": "test",
        "messages": [{"role": "user", "content": "hello"}],
        "response": {"choices": [{"message": message}]},
    }
    body = delivery._redact_body(json.dumps({"payload": payload}).encode())
    call = LiteLLMAdapter().normalize(
        json.loads(body)["payload"], session_id="s", user_id=None, org_id="acme"
    )
    fact, _ = redact_fact(call)
    assert fact.output_messages[0].parts[0].name == delivery._MARKER
    assert [t.location for t in fact.ingest_transformations] == [
        "/output_messages/0/parts/0/name"
    ]
    assert redact_fact(fact)[0] == fact
    with pytest.raises(TrainerMappingError, match="transformed_content"):
        map_inference_call(fact)


@pytest.mark.parametrize(
    ("template", "redacted"),
    [
        ('{"a": 1, "a": %s}', None),
        ('{"loss": NaN, "a": %s}', None),
        ("[1e999, %s]", None),
        ('{"loss": NaN, "api_key": %s}', '{"loss": NaN, "api_key": "MARK"}'),
        (
            '{"api_key": %s, "api_key": "x"}',
            '{"api_key": "MARK", "api_key": "MARK"}',
        ),
        # Only decoding shows this name, and the text can't be encoded again.
        (r'{"loss": NaN, "api\u005fkey": %s}', "MARK"),
        ("[" * 100_000 + "%s", "MARK"),
        ('{"n": ' + "9" * 5000 + ', "a": %s}', "MARK"),
        ('{"api_key": %s', '{"api_key": "MARK"'),
    ],
)
def test_unusual_json_in_tool_output_never_costs_the_payload(
    delivery, tmp_path, template, redacted
):
    secret = "synthetic-tool-value"
    content = template % json.dumps(secret)
    messages = [{"role": "tool", "tool_call_id": "t", "content": content}]
    body = json.dumps(
        {"provider": "litellm", "payload": {"messages": messages}}
    ).encode()
    request = delivery.prepare_request("gateway", "http://127.0.0.1:9", body)
    queue = tmp_path / "queue"
    result = delivery.enqueue(request, queue, env={"SEDIMENT_DELIVERY_REDACT": "1"})
    assert (result.status, result.reason) == ("queued", "buffered")
    with sqlite3.connect(queue / delivery.DB_FILENAME) as db:
        [(stored,)] = db.execute("SELECT body FROM deliveries")
    if redacted is None:
        assert stored == body
        return
    assert secret.encode() not in stored
    [message] = json.loads(stored)["payload"]["messages"]
    assert message["content"] == redacted.replace("MARK", delivery._MARKER)
