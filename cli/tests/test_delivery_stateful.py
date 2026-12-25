# SPDX-License-Identifier: AGPL-3.0-or-later
"""ADR 0017 replay histories. Only the gateway can say which Fact it retained."""

import hashlib
import importlib.util
import io
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

import pytest
from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from sediment_cli import delivery

URL = "http://127.0.0.1:9"
ENV = {"SEDIMENT_INGEST_URL": URL, "SEDIMENT_GATEWAY_INGEST_TOKEN": "synthetic"}
DAY = 86400
REPLIES = {
    "stored": (200, b'{"fact_id":"retained","stored":true}'),
    "duplicate": (200, b'{"fact_id":"retained","stored":false}'),
    "skip": (200, b'{"skipped":true,"reason":"no_session"}'),
    "invalid": (200, b"{}"),
    "retry": (503, b""),
    "auth": (401, b""),
}


@dataclass
class Entry:
    body: bytes
    published: int
    status: str = "pending"
    reason: str = "buffered"
    attempts: int = 0
    due: int = 0
    completed: int | None = None
    stored: bool | None = None

    def finish(self, now, status, reason):
        self.completed = now
        self.status, self.reason = status, reason

    def record(self, now, reply):
        if reply in ("stored", "duplicate"):
            self.stored = reply == "stored"
            self.finish(now, "acknowledged", f"gateway_{reply}")
        elif reply == "skip":
            self.finish(now, "skipped", "no_session")
        else:
            self.status, self.reason = {
                "auth": ("blocked", "authentication_rejected"),
                "retry": ("pending", "retryable_http"),
                "invalid": ("pending", "invalid_acknowledgment"),
            }[reply]
            # Lower edge of each jitter window.
            self.due = now + min(30, 2**self.attempts)
            self.attempts += 1


class GatewaySocket:
    """Let http.client serialize and parse real HTTP without opening a port."""

    def __init__(self, machine):
        self.machine = machine
        self.request = bytearray()

    def sendall(self, data):
        self.request.extend(data)

    def makefile(self, mode):
        code, payload = REPLIES[next(self.machine.responses)]
        return io.BytesIO(
            f"HTTP/1.1 {code} Response\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )

    def settimeout(self, timeout):
        pass

    def close(self):
        # Count the POST even if the sender never reads the response.
        headers, body = bytes(self.request).split(b"\r\n\r\n", 1)
        assert headers.startswith(b"POST /ingest/gateway HTTP/1.1\r\n")
        self.machine.sent.append(body)
        self.machine.after_http()


class Interrupted(Exception):
    pass


class DeliveryMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.temp = TemporaryDirectory()
        self.queue = Path(self.temp.name).resolve()
        self.db = self.queue / "delivery.sqlite3"
        self.now = 1_700_000_000
        self.entries: dict[str, Entry] = {}
        self.expected = []
        self.sent = []
        self.writer = None
        self.fault = None
        self.restart()

    def teardown(self):
        self.temp.cleanup()

    @rule()
    def restart(self):
        # Fresh standalone sender globals, same private files. Register for dataclasses.
        spec = importlib.util.spec_from_file_location(
            "_delivery_worker", delivery.__file__
        )
        sender = importlib.util.module_from_spec(spec)
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(sys.modules, spec.name, sender)
            spec.loader.exec_module(sender)
        self.sender = sender
        sender.time = SimpleNamespace(
            time=lambda: self.now, monotonic=lambda: 0, sleep=self.release
        )
        sender.secrets = SimpleNamespace(randbelow=lambda limit: 0)
        sender._connect = lambda *args, **kwargs: GatewaySocket(self)
        sender.BUSY_TIMEOUT_MS = 1

    def maintain(self):
        for did, entry in list(self.entries.items()):
            if entry.completed is None:
                if self.now >= entry.published + DAY:
                    entry.finish(self.now, "declined", "expired")
            elif self.now >= entry.completed + 7 * DAY:
                del self.entries[did]

    @rule(seconds=st.sampled_from([1, 2, 30, DAY - 1, DAY, 7 * DAY]))
    def advance(self, seconds):
        self.now += seconds

    @rule(slot=st.integers(1, 3), variant=st.booleans())
    def enqueue(self, slot, variant):
        did = str(UUID(int=slot))
        body = f'{{ "slot": {slot}, "variant": {int(variant)} }}\n'.encode()
        self.maintain()
        entry = self.entries.get(did)
        if entry is None:
            self.entries[did] = Entry(body, self.now)
            expected = ("queued", "buffered")
        elif entry.completed is None and entry.body == body:
            expected = ("queued", "already_buffered")
        else:
            expected = ("declined", "identity_conflict")
        result = self.publish(did, body)
        assert (result.status, result.reason) == expected

    def publish(self, did, body):
        request = self.sender.prepare_request(
            "gateway", URL, body, delivery_id=did, captured_at="2025-01-01T00:00:00Z"
        )
        result = self.sender.enqueue(request, self.queue)
        assert result.delivery_id == did
        return result

    def due(self, explicit):
        eligible = [
            did
            for did, entry in self.entries.items()
            if entry.completed is None
            and self.now < entry.published + DAY
            and (explicit if entry.status == "blocked" else self.now >= entry.due)
        ]

        def priority(did):
            entry = self.entries[did]
            return entry.due or entry.published, entry.published, did

        return sorted(eligible, key=priority)

    def after_http(self):
        fault, self.fault = self.fault, None
        if fault == "busy":
            self.writer = sqlite3.connect(self.db, timeout=0)
            self.writer.execute("BEGIN IMMEDIATE")
        elif fault == "cross_deadline":
            # Only the clock moves. No competing enqueue runs maintenance.
            self.now += 2
        elif fault == "late":
            self.now += DAY
            self.maintain()
            result = self.publish(self.first, self.entries[self.first].body)
            assert result.reason == "identity_conflict"

    def release(self, seconds):
        assert self.writer is not None and self.writer.in_transaction
        self.writer.rollback()

    @precondition(lambda self: bool(self.due(True)))
    @rule(fault=st.sampled_from(["late", "busy", "interrupt"]))
    def race(self, fault):
        self.run_batch(["stored"] * 3, True, fault)

    @precondition(lambda self: not self.entries)
    @rule()
    def cross_deadline(self):
        # A starts in time. B expires during A's POST. C is still eligible.
        self.enqueue(1, False)
        self.enqueue(2, False)
        self.advance(DAY - 1)
        self.enqueue(3, False)
        self.check_buffer()
        self.run_batch(["stored", "retry", "auth"], False, "cross_deadline")

    @rule(
        replies=st.lists(st.sampled_from(tuple(REPLIES)), min_size=3, max_size=3),
        explicit=st.booleans(),
    )
    def replay(self, replies, explicit):
        self.run_batch(replies, explicit, None)

    def run_batch(self, replies, explicit, fault):
        self.maintain()
        self.responses, self.fault = iter(replies), fault
        due = self.due(explicit)
        if fault:
            self.first = due[0]
        counts = Counter()
        attempts = 0
        finished = self.now + (2 if fault == "cross_deadline" else 0)
        for did in due:
            entry = self.entries[did]
            if attempts and finished >= entry.published + DAY:
                entry.finish(finished, "declined", "expired")
                continue
            self.expected.append(entry.body)
            reply = replies[attempts]
            attempts += 1
            if fault in ("late", "interrupt"):
                break
            entry.record(finished, reply)
            counts[entry.status] += 1

        if fault == "interrupt":
            record = self.sender._record_receipt

            def interrupt(*args):
                assert record(*args)
                raise Interrupted

            self.sender._record_receipt = interrupt
            with pytest.raises(Interrupted):
                self.sender.replay(self.queue, env=ENV, retry_blocked=explicit)
            self.restart()
            return

        try:
            result = self.sender.replay(self.queue, env=ENV, retry_blocked=explicit)
            if fault == "busy":
                assert self.writer is not None and not self.writer.in_transaction
        finally:
            if self.writer is not None:
                self.writer.close()
                self.writer = None
        assert self.fault is None
        assert result["attempted"] == attempts
        for status in ("pending", "blocked", "acknowledged", "skipped"):
            assert result[status] == counts[status]

    @invariant()
    def check_buffer(self):
        assert self.sent == self.expected
        status = self.sender.status(self.queue)
        assert not status["worker_running"]
        active = [e for e in self.entries.values() if e.completed is None]
        for kind in ("pending", "blocked"):
            assert status[kind] == sum(e.status == kind for e in active)
        assert status["active_bytes"] == sum(len(e.body) for e in active)
        assert status["receipts"] == Counter(
            e.reason for e in self.entries.values() if e.completed is not None
        )
        if not self.db.exists():
            assert not self.entries
            return
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT delivery_id,status,reason,enqueued_at,completed_at,body,sha256,"
                "attempts,next_attempt,fact_id,stored FROM deliveries"
            ).fetchall()
        assert {row[0] for row in rows} == self.entries.keys()
        for row in rows:
            entry = self.entries[row["delivery_id"]]
            assert row["status"] == entry.status
            assert row["reason"] == entry.reason
            assert row["enqueued_at"] == entry.published
            assert row["completed_at"] == entry.completed
            assert row["stored"] == entry.stored
            assert row["fact_id"] == ("retained" if entry.stored is not None else None)
            if entry.completed is None:
                assert row["body"] == entry.body
                assert row["sha256"] == hashlib.sha256(entry.body).hexdigest()
                assert row["attempts"] == entry.attempts
                assert row["next_attempt"] == entry.due
            else:
                assert row["body"] is row["sha256"] is None


TestDelivery = DeliveryMachine.TestCase
TestDelivery.settings = settings(
    max_examples=40, stateful_step_count=20, deadline=None, derandomize=True
)


@pytest.fixture
def machine():
    instance = DeliveryMachine()
    try:
        yield instance
    finally:
        instance.teardown()


@pytest.mark.parametrize("fault", ["busy", "interrupt", "late"])
def test_receipt_recovery(machine, fault):
    machine.enqueue(1, False)
    machine.replay(["auth"], False)
    machine.check_buffer()
    machine.enqueue(1, False)
    machine.restart()
    machine.advance(1)
    machine.replay(["stored"], False)
    machine.check_buffer()
    machine.replay(["retry"], True)
    machine.check_buffer()
    machine.advance(1)
    machine.replay(["stored"], True)
    machine.check_buffer()
    machine.advance(1)
    machine.race(fault)
    machine.check_buffer()
    machine.restart()
    machine.replay(["duplicate"], False)
    machine.check_buffer()


def test_batch_crosses_deadline(machine):
    machine.cross_deadline()
    machine.check_buffer()


def test_mixed_batch_recovery(machine):
    for slot in (1, 2, 3):
        machine.enqueue(slot, False)
    machine.replay(["auth", "retry", "stored"], False)
    machine.check_buffer()
    machine.restart()
    machine.advance(1)
    machine.replay(["duplicate"], False)
    machine.check_buffer()
    machine.replay(["skip"], True)
    machine.check_buffer()
