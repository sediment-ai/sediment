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
    assert checks["concurrent-insert"]["stored"] == 1
    assert checks["concurrent-insert"]["duplicates"] == 3
    assert checks["sender-restart"]["crash_drain_s"] > 0
    assert checks["expiry"]["expired_unacknowledged"] == 1
    assert min(checks["load"]["overlap_s"].values()) > 0
    assert all(
        entry["status"] == "pass"
        for key, entry in checks.items()
        if key != "database-disk-full"
    )


def test_refuse_foreign_child_before_signalling(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from sim.reliability.cluster import Cluster

    cluster = object.__new__(Cluster)
    cluster.data = tmp_path / "pg"
    child = cluster.process = Mock(pid=42)
    child.poll.return_value = None
    foreign = Mock()
    foreign.ppid.return_value = os.getpid()
    foreign.cmdline.return_value = ["postgres", "-D", str(tmp_path / "other")]
    monkeypatch.setattr("sim.reliability.cluster.psutil.Process", lambda _: foreign)
    with pytest.raises(InvariantError, match="foreign process"):
        cluster.stop(crash=True)
    child.send_signal.assert_not_called()


def test_no_cleanup_with_live_postmaster_marker(tmp_path, monkeypatch):
    from sim.reliability.cluster import workspace

    root = tmp_path / "owned"
    root.mkdir()
    monkeypatch.setattr(
        "sim.reliability.cluster.tempfile.mkdtemp", lambda **kw: str(root)
    )
    with pytest.raises(InvariantError, match="unsafe cleanup"), workspace() as owned:
        (owned / "pg").mkdir()
        (owned / "pg/postmaster.pid").touch()
    assert (root / "pg/postmaster.pid").exists()


def test_duplicate_intent_cannot_overwrite_prior_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("SEDIMENT_INGEST_URL", "http://127.0.0.1:1")
    book = Ledger(None, tmp_path)
    item = next(payloads(0, 10))
    book.prepare(0, 0, item)
    with pytest.raises(InvariantError, match="reused intent"):
        book.prepare(0, 0, item)


def test_missing_injection_cannot_pass():
    from sqlalchemy import create_engine

    from sim.reliability.faults import interrupt_query

    engine = create_engine("postgresql+psycopg://127.0.0.1:1/unreachable")
    with (
        pytest.raises(InvariantError, match="fault missed"),
        interrupt_query(engine, "never", lambda conn: None),
    ):
        pass


def test_swallowed_response_error_does_not_count_as_refusal(monkeypatch):
    import http.client
    from unittest.mock import Mock

    from sim.reliability.faults import unavailable

    response = Mock(status=503)
    response.read.return_value = json.dumps(
        {"detail": {"code": "database_unavailable", "leak": CANARY}}
    ).encode()
    monkeypatch.setattr(
        http.client.HTTPConnection, "getresponse", lambda conn: response
    )
    monkeypatch.setenv("SEDIMENT_GATEWAY_INGEST_TOKEN", "test-only")
    with pytest.raises(InvariantError, match="unsafe"), unavailable({}, "probe"):
        try:
            http.client.HTTPConnection("127.0.0.1").getresponse()
        except ValueError:
            pass


def test_result_cannot_replace_existing_file_or_follow_link(tmp_path):
    target = tmp_path / "keep"
    target.write_text("original")
    link = tmp_path / "result"
    link.symlink_to(target)
    for output in (target, link):
        result = subprocess.run(
            [sys.executable, "-m", "sim.reliability", "--output", output],
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 2
    assert target.read_text() == "original"


def test_replaced_cluster_never_starts(tmp_path):
    from sim.reliability.cluster import Cluster

    cluster = object.__new__(Cluster)
    cluster.data = tmp_path / "pg"
    cluster.data.mkdir()
    cluster.identity = cluster.data.stat()
    cluster.data.rename(tmp_path / "old")
    cluster.data.mkdir()
    with pytest.raises(InvariantError, match="replaced cluster"):
        cluster.start()
