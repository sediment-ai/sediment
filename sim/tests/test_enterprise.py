# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from sim.enterprise import arrivals, backlog, schedule, summarize, validate
from sim.enterprise.__main__ import GIB, preflight
from sim.enterprise.reads import START, END, check, week_time
from sim.reliability.cluster import InvariantError, workspace
from sim.reliability.ledger import reconcile


def test_plan():
    cmd = [
        sys.executable,
        "-m",
        "sim.enterprise",
        "--weeks",
        "24",
        "--turns",
        "100",
        "--retry",
        "0.2",
    ]
    a, b = [json.loads(subprocess.check_output(cmd)) for _ in range(2)]
    assert a == b and a["status"] == "UNTESTED"
    args = SimpleNamespace(**a["manifest"])
    assert a["scheduled"] == len(list(arrivals(args)))
    with pytest.raises(InvariantError):
        preflight(args, a, 16 * GIB, 8 * GIB)
    args.disk_gib = 400
    preflight(args, a, 404 * GIB, 8 * GIB)
    with pytest.raises(InvariantError):
        preflight(args, a, 404 * GIB, GIB)


def test_overload():
    a = SimpleNamespace(
        duration=1, rate=100, writers=2, inflight=1, queue=2, retry=1, seed=0
    )

    def slow(i):
        time.sleep(0.01)
        return "gateway_stored"

    events, active, depth = schedule(a, slow, time.monotonic() - 2)
    r = summarize(events, 1)
    assert active == 1 and depth <= 2
    assert r["scheduled"] == 200 and r["retries"] == 100
    assert r["outcomes"]["drop"] and r["lag_ms"]["p50"] >= 1000
    assert r["per_s"]["completed"] == 0


def test_accounting():
    events = [
        (0, 0, False, 0.125, 0.1875, "gateway_stored"),
        (0, 0, True, 0.25, 0.3125, "gateway_duplicate"),
    ]
    r = summarize(events, 1)
    assert r["ack_ms"]["p50"] == 187.5 and r["response_ms"]["maximum"] == 62.5
    assert list(backlog(events, 1))[2]["waiting"] == 1
    r.update(manifest=dict(duration=1, rate=1, mode="capture"), verified=1)
    assert not validate(r)
    r["per_s"]["new"] = 2
    with pytest.raises(InvariantError):
        validate(r)
    r["per_s"]["new"] = 1
    r["outcomes"]["gateway_stored"] = 2
    with pytest.raises(InvariantError):
        validate(r)


def test_negative_controls():
    fact = SimpleNamespace(inference_call_id="key")
    for actual in ([], [fact, fact]):
        with pytest.raises(InvariantError):
            reconcile({"key": fact}, actual)
    for actual, control in [
        ({"calls": 9}, {"calls": 10}),
        ({"sha256": "a"}, {"sha256": "b"}),
    ]:
        with pytest.raises(InvariantError):
            check(actual, control)


def test_weeks_and_cleanup():
    assert (
        sum(START <= week_time(w, t) < END for w in range(24) for t in range(100)) * 100
        == 10000
    )
    with pytest.raises(RuntimeError), workspace() as root:
        (root / "spool").touch()
        raise RuntimeError
    assert not root.exists()


def test_bounded_fixture_spool(tmp_path, monkeypatch):
    from sim.enterprise.__main__ import prepare
    from sim.reliability.ledger import Ledger

    monkeypatch.setenv("SEDIMENT_INGEST_URL", "http://127.0.0.1:12345")
    a = SimpleNamespace(seed=539, sessions=3, turns=10, size=256, engineers=10, daily=2)

    def generate():
        r = {"calls": 30}
        ledger = Ledger(None, tmp_path)
        with (tmp_path / "requests").open("w+b") as file:
            records = prepare(a, ledger, file, r)
            assert file.tell() == r["bytes"]["http"]["total"]
            assert not ledger.calls
            assert len({key for _, _, key, _, _ in records}) == 30
            assert 3 < r["sessions_used"] < 30
        return r

    control = generate()
    assert generate() == control
    a.seed += 1
    assert generate()["sha256"] != control["sha256"]


def test_parallel_writers():
    from threading import Barrier

    gate = Barrier(2, timeout=5)

    def send(i):
        if i < 2:
            gate.wait()
        return "gateway_stored"

    args = SimpleNamespace(
        duration=1, rate=2, writers=2, inflight=2, queue=2, retry=0, seed=1
    )
    events, peak, _ = schedule(args, send, time.monotonic() - 1)
    assert peak == 2 and len(events) == 2


def test_published_screen_accounting():
    from pathlib import Path
    from sim.enterprise.projections import project

    results = Path(__file__).resolve().parents[1] / "enterprise" / "results"
    for path in results.glob("*.json"):
        r = json.loads(path.read_text())
        if r["manifest"]["mode"] in ("transport", "driver"):
            assert r["status"] == "INCONCLUSIVE"
        else:
            assert validate(r) == (r["status"] == "PASS"), path.name
    reference = json.loads((results / "archive.json").read_text())
    rows = list(project(reference))
    assert len(rows) == 18
    standard = next(
        x for x in rows if x["engineers"] == 5000 and x["usage"] == "standard"
    )
    assert standard["calls"] == 2500000
    assert standard["daily_bytes"]["total"] == 74316505747
