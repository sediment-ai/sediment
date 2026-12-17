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


# Predate the positive weekly SFT control. Historical status stays PASS; revised
# screening rejects them until re-run with sft_control.
REVISED_SFT_SCREENING_FAIL = frozenset(
    {"weekly.json", "history.json", "review-retained.json"}
)


def test_published_screen_accounting():
    from pathlib import Path
    from sim.enterprise.projections import project

    results = Path(__file__).resolve().parents[1] / "enterprise" / "results"
    for path in results.glob("*.json"):
        r = json.loads(path.read_text())
        if r["manifest"]["mode"] in ("transport", "driver"):
            assert r["status"] == "INCONCLUSIVE"
        elif path.name in REVISED_SFT_SCREENING_FAIL:
            assert r["status"] == "PASS"
            assert validate({**r, "status": "PASS"}) is False, path.name
        else:
            assert validate({**r, "status": "PASS"}) == (r["status"] == "PASS"), (
                path.name
            )
    reference = json.loads((results / "archive.json").read_text())
    rows = list(project(reference))
    assert len(rows) == 18
    standard = next(
        x for x in rows if x["engineers"] == 5000 and x["usage"] == "standard"
    )
    assert standard["calls"] == 2500000
    assert standard["daily_bytes"]["total"] == 74316505747


def published(name):
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "enterprise"
        / "results"
        / (name + ".json")
    )
    return json.loads(path.read_text())


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "FAIL"),
        ("status", "INCONCLUSIVE"),
        ("error", "TimeoutError"),
        ("monitor_failed", True),
        ("limit_exceeded", True),
        ("reverified", 0),
        ("backup", {"verified": False, "bytes": 100}),
    ],
)
def test_aborted_recovery_cannot_be_projected(field, value):
    from sim.enterprise.projections import project

    r = published("archive")
    r[field] = value
    with pytest.raises(InvariantError):
        list(project(r))


def test_resource_corruption():
    from sim.enterprise.projections import project

    r = published("target")
    r["after"]["wal"] = r["before"]["wal"] - 1
    with pytest.raises(InvariantError):
        list(project(r))
    r = published("target")
    r["after"]["total"] = 0
    with pytest.raises(InvariantError):
        validate(r)
    r = published("target")
    r["peak_tree_bytes"] = r["limits"]["tree_bytes"] + 1
    with pytest.raises(InvariantError):
        validate(r)


def test_mixed_requires_training_visibility_and_overlap():
    r = published("target")
    r["training"]["sft"]["rows"] = 0
    with pytest.raises(InvariantError):
        validate(r)
    r = published("weekly")
    r["selected"] -= 1
    with pytest.raises(InvariantError):
        validate(r)
    r = published("target")
    r["release_cycles"] = 0
    with pytest.raises(InvariantError):
        validate(r)
    r = published("target")
    r["export"]["overlapping_ack_ms"]["n"] = 0
    assert not validate(r)
    r = published("weekly")
    assert validate({**r, "status": "PASS"}) is False
    r["sft_control"] = dict(rows=1, sha256="a" * 64)
    assert validate({**r, "status": "PASS"})


def test_drain_cannot_hide_rate_shortfall():
    # All latencies 150 ms, but at least 14 receipts arrive after the deadline.
    events = [
        (i / 100, i, False, i / 100, i / 100 + 0.15, "gateway_stored")
        for i in range(100)
    ]
    r = summarize(events, 1)
    r.update(manifest=dict(duration=1, rate=100, mode="capture"), verified=100)
    assert r["ack_ms"]["p99"] < 250 and r["drain_s"] < 1
    assert not validate(r)


def test_post_window_tail_cannot_hide_from_screening():
    # 99% finish in-window at 1 ms; 1% finish at duration+0.5 with 100.5 s ack.
    duration = 100
    rate = 100
    n = duration * rate
    late = 100
    events = [
        (i / rate, i, False, i / rate, i / rate + 0.001, "gateway_stored")
        for i in range(late, n)
    ]
    events.extend(
        (i / rate, i, False, duration - 0.01, duration + 0.5, "gateway_stored")
        for i in range(late)
    )
    r = summarize(events, duration)
    r.update(
        manifest=dict(duration=duration, rate=rate, mode="capture"),
        verified=n,
    )
    assert r["per_s"]["new"] >= 0.99 * rate
    assert r["window_ack_ms"]["p95"] < 250 and r["window_ack_ms"]["p99"] < 1000
    assert r["ack_ms"]["maximum"] == pytest.approx(100_500.0)
    assert r["drain_s"] < 1
    assert validate({**r, "status": "PASS"}) is False


def test_disk_budget_still_applies_with_free_host_space(tmp_path):
    from sim.enterprise.__main__ import check_spool

    (tmp_path / "requests").write_bytes(b"x" * 100)
    r = dict(
        limits={"tree_bytes": 500},
        manifest={"recovery": False},
        reserve=0,
        weekly_copy_bytes=50,
    )
    check_spool(tmp_path, 100, r)
    r["manifest"]["recovery"] = True
    with pytest.raises(InvariantError):
        check_spool(tmp_path, 100, r)


def test_cancel_discards_queued_work():
    from threading import Event

    cancel = Event()
    started = Event()

    def send(i):
        started.set()
        # Hold the only worker so later arrivals queue, then cancel them.
        time.sleep(0.05)
        cancel.set()
        return "gateway_stored"

    a = SimpleNamespace(
        duration=1, rate=30, writers=1, inflight=1, queue=30, retry=0, seed=1
    )
    events, peak, _ = schedule(a, send, time.monotonic() - 2, cancel)
    assert started.is_set()
    outcomes = [e[-1] for e in events]
    assert outcomes.count("gateway_stored") == 1
    assert outcomes.count("cancelled") >= 1
    assert peak == 1
    assert all(e[3] is None for e in events if e[-1] == "cancelled")


def test_review_digests_and_boundary_sample():
    r = published("review-mixed")
    r["reopened"]["sft"]["sha256"] = "0" * 64
    with pytest.raises(InvariantError):
        validate(r)
    r = published("review-retained")
    r["sft_control"] = dict(rows=1, sha256="a" * 64)
    r["visibility_checked"] = False
    with pytest.raises(InvariantError):
        validate(r)
    r = published("review-restart")
    r["window_end_s"] = 0
    with pytest.raises(InvariantError):
        validate(r)


def test_projection_files_are_reproducible():
    from pathlib import Path
    from sim.enterprise.projections import project

    base = Path(__file__).resolve().parents[1] / "enterprise"
    for name in ("projections.json", "target-projections.json"):
        stored = json.loads((base / name).read_text())
        reference = json.loads((base / "results" / stored["source"]).read_text())
        expected = list(
            project(
                reference,
                stored["hours"],
                stored["days"],
                stored["burst"],
                stored["wal_hours"],
            )
        )
        assert json.loads(json.dumps(expected)) == stored["rows"]


def test_worker_negative_controls():
    from sim.enterprise import check_workers

    row = dict(connections=2, responses=3, checkout_ms={"n": 3}, rss=100, cpu_s=1)
    r = dict(
        manifest=dict(
            workers=2, pool_size=1, overflow=1, mode="capture", kill_worker=False
        ),
        workers={"1": row, "2": row.copy()},
        killed=[],
        scheduled=6,
        dispatched=6,
        ack_ms={"n": 6},
        refused=0,
        outcomes={"gateway_stored": 6},
        # Combined dual-engine ceiling is 2 × workers × (pool + overflow) = 8.
        api_peak=4,
        checkout_peak=6,
        worker_share=dict(minimum=0.5, maximum=0.5, skew=0.0),
    )
    check_workers(r)
    # A peak above the old 1× capture budget but within 2× must still pass.
    check_workers(r | dict(api_peak=7, checkout_peak=7))
    for change in (
        dict(api_peak=9),
        dict(checkout_peak=9),
        dict(dispatched=5),
        dict(killed=["1"]),
        dict(workers={"1": row}),
        dict(worker_share=dict(minimum=0.2, maximum=0.9, skew=0.5)),
    ):
        with pytest.raises(InvariantError):
            check_workers(r | change)
    for change in (dict(responses=0), dict(responses=2), dict(connections=5)):
        r["workers"]["2"] = row | change
        with pytest.raises(InvariantError):
            check_workers(r)


@pytest.mark.parametrize(
    "options",
    [
        ["--workers", "0"],
        ["--workers", "9"],
        ["--pool-size", "0"],
        ["--overflow", "-1"],
        ["--kill-worker"],
        ["--workers", "4", "--pool-size", "11"],
    ],
)
def test_refuse_invalid_worker_plan(options):
    result = subprocess.run(
        [sys.executable, "-m", "sim.enterprise", *options], capture_output=True
    )
    assert result.returncode == 2 and b"invalid workload" in result.stderr


def test_replay_requires_a_replacement_and_a_matching_duplicate():
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "enterprise"
        / "workers"
        / "mixedkill.json"
    )
    r = json.loads(path.read_text())
    assert not validate(r)
    assert r["verified"] == r["calls"] == 400 and r["training"] == r["reopened"]
    assert r["outage"]["committed_before_replay"] == 1
    r["outage"]["committed_before_replay"] = 0
    with pytest.raises(InvariantError, match="ambiguous commit"):
        validate(r)
    r = json.loads(path.read_text())
    r["after"]["clients"].pop(next(iter(set(r["workers"]) - set(r["killed"]))))
    with pytest.raises(InvariantError, match="unattributed API connections"):
        validate(r)


def test_isolated_scheduler_counts_dropped_attempts():
    a = SimpleNamespace(
        duration=1, rate=20, writers=1, inflight=1, queue=1, retry=1, seed=539
    )
    lag = []
    events, _, _ = schedule(
        a, lambda i: time.sleep(0.01), time.monotonic() - 2, wake_ms=lag
    )
    assert any(v == "drop" for *_, v in events)
    assert len(lag) == len(events) == 40
    assert min(lag) >= 1000


def test_isolated_trial_requires_complete_process_samples():
    trial = published("mixed-86-539")
    trial["scheduler_lag_ms"]["n"] -= 1
    with pytest.raises(InvariantError, match="missing arrivals"):
        validate(trial)
    trial = published("mixed-86-539")
    trial["window_end"]["driver"]["rss"] = 0
    with pytest.raises(InvariantError, match="missing process"):
        validate(trial)


def test_repeated_mixed_qualification():
    from sim.enterprise.repeats import check_series

    control = published("transport-86-539")
    trials = [published(f"mixed-86-{seed}") for seed in (539, 540, 541)]
    result = check_series(control, trials)
    assert result == dict(offered=86, trials=3, minimum_new_per_s=25796 / 300)
    capture = published("capture-86-539")
    assert validate(capture) and capture["sha256"] == control["sha256"]
    assert capture["manifest"] == dict(control["manifest"], mode="capture")
    with pytest.raises(InvariantError, match="three mixed"):
        check_series(control, trials[:2])
    with pytest.raises(InvariantError, match="duplicate trial"):
        check_series(control, [trials[0]] * 3)
    with pytest.raises(InvariantError, match="different control"):
        check_series(dict(control, sha256="0" * 64), trials)
    with pytest.raises(InvariantError, match="invalid transport"):
        check_series(dict(control, outcomes={"drop": 25800}), trials)
    with pytest.raises(InvariantError, match="failed mixed"):
        check_series(control, [*trials[:2], dict(trials[2], status="FAIL")])
    trials[2]["backlog"][-1]["waiting"] = 1
    with pytest.raises(InvariantError, match="persistent backlog"):
        check_series(control, trials)
