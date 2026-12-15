# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fast independent contract checks. Never restart a database in normal CI."""

import json
import os
import subprocess
import sys

import pytest

from sim.capacity_capture import expected
from sim.capacity_workload import CANARY, payloads
from sim.reliability.cluster import InvariantError
from sim.reliability.ledger import Ledger, reconcile


def test_missing_acknowledged_call_negative_control():
    call = expected(next(payloads(0, 1)), 0, 0)
    wanted = {call.inference_call_id: call}
    reconcile(wanted, [call])
    with pytest.raises(InvariantError, match="missing"):
        reconcile(wanted, [])
    with pytest.raises(InvariantError, match="duplicate"):
        reconcile(wanted, [call, call])
    for field, value in [("session_id", "other"), ("raw", {"text": CANARY})]:
        with pytest.raises(InvariantError, match="content"):
            reconcile(wanted, [call.model_copy(update={field: value})])


def test_intent_precedes_http_and_keyless_multiplicity(tmp_path, monkeypatch):
    monkeypatch.setenv("SEDIMENT_INGEST_URL", "http://127.0.0.1:1")
    book = Ledger(None, tmp_path)
    f, request = book.prepare(0, 0, next(payloads(0, 10)))
    assert CANARY.encode() in request.body
    assert CANARY not in f.model_dump_json()
    assert book.calls == {f.inference_call_id: f} and not book.receipts
    pair = [
        f.model_copy(update=dict(model_call_id=None, inference_call_id=str(i)))
        for i in range(2)
    ]
    wanted = {call.inference_call_id: call for call in pair}
    reconcile(wanted, pair)
    with pytest.raises(InvariantError):
        reconcile(wanted, pair[:1])


@pytest.mark.parametrize(
    "flags",
    [
        ["--database-url", "postgresql://localhost/shared"],
        ["--duration", "3600"],
        ["--duration", "0"],
        ["--profile", "extended", "--duration", "999999"],
    ],
)
def test_reject_unsafe_options(flags):
    result = subprocess.run(
        [sys.executable, "-m", "sim.reliability", *flags],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 2


@pytest.mark.skipif(
    os.environ.get("SEDIMENT_RELIABILITY") != "1",
    reason="opt-in owned PostgreSQL 17 cluster",
)
def test_qualification_smoke(tmp_path):
    output = tmp_path / "result.json"
    result = subprocess.run(
        [sys.executable, "-m", "sim.reliability", "--output", output],
        env=dict(
            os.environ,
            SEDIMENT_DATABASE_URL="invalid",
            SEDIMENT_TEST_DATABASE_URL="invalid",
        ),
        timeout=210,
        capture_output=True,
    )
    raw = output.read_text()
    assert not any(
        value in raw
        for value in [CANARY, "postgresql", "Bearer ", "messages", "trace_id"]
    )
    report = json.loads(raw)
    assert result.returncode == 0 and report["status"] == "pass", report
    checks = report["scenarios"]
    assert checks["database-disk-full"]["status"] == "untested"
    assert checks["backup-restore"]["missing_acknowledged"] == 2
    assert checks["database-restart"]["offline_http"] == 503
    assert checks["lost-ack"]["replays"] == ["gateway_duplicate"] * 4
    assert checks["lost-ack"]["new_capture_same_provider"] == "gateway_duplicate"
    assert checks["expiry"]["expired_unacknowledged"] == 1
    assert min(checks["load"]["overlap_s"].values()) > 0
    assert all(
        entry["status"] == "pass"
        for key, entry in checks.items()
        if key != "database-disk-full"
    )
