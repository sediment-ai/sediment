# SPDX-License-Identifier: AGPL-3.0-or-later
from contextlib import closing, nullcontext
from types import SimpleNamespace
import json
import sqlite3

import pytest

from sim.enterprise import backlog, summarize, distribution
from sim.enterprise.aws.guard import reserve, REGION, RATES
from sim.enterprise.aws.publication import SLOTS, forecast, review, sizing, fits_day
from sim.enterprise.aws.hosts import accept
from sim.enterprise.aws.report import public
from sim.enterprise.day import DAY, Cohort, Stream, proof, options
from sim.enterprise.worker_sample import aggregate
from sim.reliability.cluster import InvariantError
from sim.reliability.ledger import Ledger

NOW = 1797465600
PRICES = dict(as_of=NOW, region=REGION, rates=RATES)


def test_entire_schedule():
    assert proof(DAY) == dict(
        calls=2500000,
        retry_owners=50,
        sessions_used=50000,
        owners_generated=5000,
        planned_attempts=2502500,
        last_due_s=28799.98848,
        schedule_sha256="ba8dc16c1b4a62cd116802a106d84d1020d229f811bc9565bc26fef44ae27614",
    )
    assert options("day").rate * 28800 == 2500000
    with pytest.raises(InvariantError):
        proof(Cohort(5, 1, 2, 10))


def test_stream_equivalent(tmp_path, monkeypatch):
    monkeypatch.setenv("SEDIMENT_INGEST_URL", "http://127.0.0.1:1")
    book = Ledger(None, tmp_path)
    stream = Stream(tmp_path, book, Cohort(2, 2, 2, 1, 3))
    with closing(stream.db):
        for due, item, retry in stream.arrivals():
            item = (*item, 1.0)
            i = item[0]
            start = due + 0.06
            outcome = "gateway_duplicate" if retry else "gateway_stored"
            event = (due, item, retry, start, start + 0.07, outcome)
            if i == 2:
                event = (due, item, retry, None, None, "drop")
            stream.append(event)
        assert not book.calls
        result = stream.summarize()
        events = list(stream)
        for k, v in summarize(events, 1).items():
            assert result[k] == pytest.approx(v)
        assert result["backlog"] == list(backlog(events, 1))
        assert result["outcomes"]["drop"] == 1
        assert result["pending_at_end"] > 0
        assert result["retries"] == 1
        assert result["window_ack_ms"]["n"] == result["ack_ms"]["n"] - 1
        assert stream.distribution([]) == {"n": 0}
        with pytest.raises(sqlite3.IntegrityError):
            stream.append(event)
        book.store = SimpleNamespace(
            read_snapshot=lambda: nullcontext(SimpleNamespace(_connection=None))
        )
        with pytest.raises(InvariantError, match="missing receipt"):
            stream.verify()
        stream.db.execute("update event set reason='gateway_stored' where retry=1")
        with pytest.raises(InvariantError, match="retry mismatch"):
            stream.verify()


def test_worker_log_cap_and_offsets(tmp_path):
    log = tmp_path / "worker"
    log.write_bytes(b"123\nack\n1000\n2000\nack\n")
    row = aggregate(log, 4)
    assert row["responses"] == 2
    assert row["checkout_ms"] == distribution([0.001, 0.002])
    for offset in (2, 100):
        with pytest.raises(ValueError):
            aggregate(log, offset)
    log.write_bytes(b"5" * 25)
    with pytest.raises(ValueError):
        aggregate(log, 0)


def test_worksheet():
    r = forecast(PRICES, NOW, 100)
    assert r["fits"] and not r["authorized"]
    assert r["required"] == 8840 and r["cleanup"] == 1000
    assert r["totals"] == dict(
        smoke=1320, sustained=780, day=4180, retention=780, contingency=780
    )
    assert forecast(PRICES, NOW, 281)["blockers"] == ["smoke"]
    assert (
        "day"
        in forecast(dict(PRICES, rates=dict(RATES, transfer=40)), NOW, 100)["blockers"]
    )
    assert "quote horizon" in forecast(PRICES, NOW + 7 * 86400 - 3600, 100)["blockers"]
    assert (
        "campaign"
        in forecast(dict(PRICES, rates=dict(RATES, transfer=150)), NOW, 100)["blockers"]
    )


def plan(name):
    phase, seconds = SLOTS[name]
    drill = name == "drill"
    return dict(
        workload=name,
        phase=phase,
        seconds=seconds,
        drill=drill,
        account="0" * 12,
        campaign="a" * 16,
        region=REGION,
        Run=f"{list(SLOTS).index(name):016x}",
        prices=PRICES,
        Profile="smoke" if drill else "campaign",
        Scratch=32 if drill else 512,
        strategy="publication",
        revision="f" * 40,
        pools=[2, 3, 2],
        capacity_reviewed=True,
    )


def model():
    return sizing(
        dict(
            verified=78300,
            verification_s=120,
            wire_bytes=5000000000,
            before=dict.fromkeys(("database", "total", "wal"), 0),
            after=dict(database=3000000000, total=2999000000, wal=3200000000),
        )
    )


def campaign():
    book = dict(
        strategy="publication",
        active=None,
        runs={},
        account="0" * 12,
        campaign="a" * 16,
        overhead=100,
    )
    now = NOW
    for name in ("drill", "smoke", "qualification"):
        p = plan(name)
        j = reserve(book, p, now)
        now += p["seconds"] + 900
        j.update(
            stack="pinned",
            settled=now,
            audits=[now - 60, now],
            actual=j["charge"],
            drill=p["drill"],
        )
        book["active"] = None
        if p["drill"]:
            j.update(reviewed=True, receipt={"request": "accepted"})
            book["drill_passed"] = True
        else:
            j["evidence"] = "d" * 64
            review(
                j,
                dict(
                    p,
                    independent_review=True,
                    evidence_sha256=j["evidence"],
                    compatibility=True,
                ),
            )
            if name == "qualification":
                j["model"] = model()
    return book, now


def test_day_admission():
    book, now = campaign()
    j = reserve(book, plan("day"), now)
    assert j["charge"] == 4180
    assert j["deadline"] == now + 42300 and j["prior"] == 2100
    assert fits_day(model())


@pytest.mark.parametrize(
    "field,value",
    [
        ("strategy", "standard"),
        ("revision", "a" * 40),
        ("pools", [1, 5, 5]),
        ("capacity_reviewed", False),
        ("Scratch", 128),
        ("seconds", 43200),
    ],
)
def test_wrong_day(field, value):
    book, now = campaign()
    with pytest.raises(ValueError):
        reserve(book, plan("day") | {field: value}, now)


@pytest.mark.parametrize(
    "case",
    [
        "drill",
        "compatibility",
        "unreviewed",
        "timing",
        "database",
        "wire",
        "evidence",
        "overrun",
        "audit",
        "missing",
    ],
)
def test_day_blocked(case):
    book, now = campaign()
    drill, smoke, q = book["runs"].values()
    if case == "drill":
        drill.pop("receipt")
    if case == "compatibility":
        smoke.pop("compatibility")
    if case == "unreviewed":
        q.pop("reviewed")
    if case == "timing":
        q["model"]["verification_s"] = 10501
    if case == "database":
        q["model"]["wal"] = 300 * 1024**3
    if case == "wire":
        q["model"]["wire_bytes"] = 201 * 1024**3
    if case == "evidence":
        q.pop("evidence")
    if case == "overrun":
        q["charge"] = 1001
    if case == "audit":
        q["audits"] = [1, 2]
    if case == "missing":
        del book["runs"][plan("qualification")["Run"]]
    with pytest.raises(ValueError):
        reserve(book, plan("day"), now)


def test_failed_attempt_charge_and_review():
    book, now = campaign()
    q = book["runs"][plan("qualification")["Run"]]
    q.pop("reviewed")
    with pytest.raises(ValueError):
        review(q, dict(independent_review=True, evidence_sha256="a" * 64))
    r = forecast(PRICES, now, 100, book["runs"].values())
    assert r["totals"]["sustained"] == 1560 and not r["fits"]
    with pytest.raises(ValueError):
        reserve(book, dict(plan("qualification"), Run="e" * 16), now)


def test_publication_denominators():
    r = dict(
        manifest=vars(options("qualification")),
        wire_bytes=42,
        verification_s=3,
        schedule_sha256="f" * 64,
        owners_generated=782,
        host="private",
        body="private",
    )
    with pytest.raises(ValueError):
        accept(r, plan("qualification"))
    out = public(r)
    assert "private" not in json.dumps(out)
    assert out["schedule_sha256"] == r["schedule_sha256"] and out["wire_bytes"] == 42


def test_day_requires_manifest_and_verification_time():
    from sim.enterprise.remote import target

    a = options("day")
    p = plan("day")
    m = dict(
        account=p["account"],
        campaign=p["campaign"],
        run=p["Run"],
        owner=[p["account"], p["campaign"], p["Run"]],
        region=REGION,
        target="disposable",
        host=f"sed543-{p['Run']}.fixture.eu-west-2.rds.amazonaws.com",
        start=NOW,
        deadline=NOW + 42300,
        api="10.78.1.10",
        generator="10.78.1.11",
        pools=[2, 3, 2],
        cohort="day",
    )
    target(a, m, NOW)
    for patch in (
        dict(cohort=None),
        dict(cohort="qualification"),
        dict(deadline=NOW + 39720),
    ):
        with pytest.raises(InvariantError):
            target(a, m | patch, NOW)
    with pytest.raises(InvariantError):
        target(options("qualification"), m, NOW)


def test_generic_limit(monkeypatch):
    from sim.enterprise.__main__ import main

    monkeypatch.setattr(
        "sys.argv", ["enterprise", "--rate", "500001", "--duration", "1"]
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


def test_preflight_uses_admission(capsys):
    import hashlib
    from sim.enterprise.aws.control import preflight, TEMPLATE

    p = dict(
        plan("drill"),
        scope="drill-only",
        provider_review=True,
        image_review=True,
        prior=0,
        overhead=100,
        Image="fixture",
        digest=hashlib.sha256(TEMPLATE.read_bytes()).hexdigest(),
        PrimaryZone="eu-west-2a",
        SecondaryZone="eu-west-2b",
        approval="launch-" + plan("drill")["Run"],
        approved_until=NOW + 300,
        target="disposable",
        prices=dict(PRICES, reviewed=True, sources=dict.fromkeys(RATES, "fixture")),
    )
    preflight(p, NOW)
    assert json.loads(capsys.readouterr().out)["required"] == 8840
    with pytest.raises(ValueError):
        preflight(dict(p, overhead=281), NOW)
    assert json.loads(capsys.readouterr().out)["blockers"] == ["smoke"]


def test_review_binds_sanitized_file():
    import hashlib
    from sim.enterprise.aws.publication import evidence

    raw = dict(status="PASS", environment="private-rds", body="private", verified=200)
    record = public(raw)
    encoded = json.dumps(record, sort_keys=True) + "\n"
    assert evidence(record) == hashlib.sha256(encoded.encode()).hexdigest()
    with pytest.raises(ValueError):
        evidence(dict(record, status="FAIL"))
    job = dict(
        stack="pinned", evidence=evidence(record), revision="f" * 40, workload="smoke"
    )
    with pytest.raises(ValueError, match="compatibility"):
        review(
            job,
            dict(
                independent_review=True,
                evidence_sha256=evidence(record),
                revision=job["revision"],
            ),
        )
    assert not job.get("reviewed")


def test_provision_requires_workload_reservation():
    from unittest.mock import Mock
    from sim.enterprise.aws.hosts import manifest

    session = Mock()
    for p in (plan("drill"), plan("qualification"), plan("day")):
        with pytest.raises(ValueError):
            manifest(session, p, {})
    session.client.assert_not_called()


def test_isolated_sender_rejects_false_receipt(monkeypatch):
    from sim.enterprise import sender

    monkeypatch.setattr(sender.delivery, "prepare_request", lambda *args: None)
    receipt = SimpleNamespace(
        status="failed", reason="gateway_stored", fact_id="expected", stored=True
    )
    monkeypatch.setattr(sender.delivery, "send_once", lambda *args, **kwargs: receipt)
    a = options("qualification")
    assert a.isolated
    with pytest.raises(InvariantError, match="invalid receipt"):
        sender.deliver(a, {"SEDIMENT_INGEST_URL": "fixture"}, b"", "expected", 1)


def test_qualification_validation():
    """Synthetic counters only. Exercise the remote acceptance boundary offline."""
    from sim.enterprise.day import COHORTS
    from sim.enterprise import distribution

    p = plan("qualification")
    r = proof(COHORTS["qualification"])
    n = r["planned_attempts"]
    worker = dict(connections=1, checkout_peak=1, cpu_s=1, rss=1, checkout_ms={"n": 1})
    sample = dict(
        heap_and_forks=1,
        indexes=1,
        toast_with_indexes=1,
        total=3,
        wal=1,
        clients={"1": 1, "2": 1},
        api_connections=2,
        driver=dict(cpu_s=1, rss=1),
        coordinator=dict(cpu_s=1, rss=1),
        api=dict(cpu_s=1, rss=1),
    )
    training = dict(dpo={"rows": 1}, sft={"rows": 1, "sha256": "a" * 64})
    ms = dict(distribution([1]), n=n, total=n)
    r.update(
        manifest=vars(options("qualification")),
        environment="private-rds",
        version=2,
        status="PASS",
        revision=p["revision"],
        sha256="c" * 64,
        wire_bytes=100,
        verification_s=100,
        measurement_s=900,
        window_end_s=900,
        scheduled=n,
        dispatched=n,
        verified=r["calls"],
        retries=79,
        refused=0,
        killed=[],
        pending_at_end=0,
        drain_s=0,
        outcomes=dict(gateway_stored=r["calls"], gateway_duplicate=79),
        peak_active=2,
        peak_queue=1,
        before=sample,
        after=sample,
        idle=sample,
        vacuum=sample,
        window_end=sample,
        samples=[(i, sample) for i in range(1, 20)],
        backlog=[dict(pending=0, waiting=0)] * 20,
        peak_tree_rss=1,
        peak_tree_bytes=1,
        limits=dict(tree_bytes=2, rss_bytes=2),
        workers={
            "1": dict(worker, responses=n // 2),
            "2": dict(worker, responses=n - n // 2),
        },
        checkout_peak=2,
        api_peak=2,
        api_peak_sampled=2,
        per_s=dict(
            new=87,
            started=n / 900,
            completed=n / 900,
            scheduled=n / 900,
            acknowledged=n / 900,
        ),
        selected=10,
        release_cycles=1,
        visibility_checked=True,
        training=training,
        reopened=training,
        sft_control=training["sft"],
        ack_ms=ms,
        lag_ms=ms,
        response_ms=ms,
        window_ack_ms=ms,
        scheduler_lag_ms=ms,
    )
    for key in (
        "point",
        "session",
        "report",
        "summary",
        "context",
        "dossier",
        "inventory",
        "export",
    ):
        r[key] = dict(ms=distribution([1]), overlapping_ack_ms=distribution([1]))
    r["background"] = {}
    for k, count in (("reads", 180), ("exports", 30)):
        r["background"][k] = dict(
            scheduled=count, attempted=count, completed=count, missed=0
        )
    for key in (
        "point",
        "session",
        "report",
        "summary",
        "context",
        "dossier",
        "inventory",
        "export",
    ):
        r[key]["ms"] = distribution([1] * (30 if key == "export" else 180))
    accept(r, p)
    for patch in (
        dict(manifest=dict(r["manifest"], isolated=False)),
        dict(checkout_peak=1),
        dict(sft_control={"rows": 1}),
        dict(scheduler_lag_ms=dict(ms, n=n - 1)),
        dict(retry_owners=0),
        dict(window_end=dict(sample, coordinator=dict(cpu_s=1, rss=0))),
    ):
        with pytest.raises((ValueError, InvariantError)):
            accept(r | patch, p)


@pytest.mark.parametrize("slow", [False, True])
def test_absolute_background_cycles(monkeypatch, slow):
    from sim.enterprise import reads, validate_background

    now = [0.0]
    starts = []
    a = options("qualification")
    r = dict(manifest=vars(a))
    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def wait(delay):
        now[0] += delay

    def batch():
        starts.append(now[0])
        now[0] += 6 if slow else 0.2

    stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    reads.background(a, stop, 0, r, batch, lambda: wait(0.1))
    for k in (
        "point",
        "summary",
        "session",
        "inventory",
        "dossier",
        "context",
        "report",
        "export",
    ):
        r[k] = dict(
            ms=dict(
                n=r["background"]["exports" if k == "export" else "reads"]["attempted"]
            )
        )
    assert r["background"]["reads"]["scheduled"] == 180
    assert r["background"]["exports"]["scheduled"] == 30
    assert validate_background(r) is not slow
    if not slow:
        assert starts[1:3] == [5, 10]
        r["background"]["exports"]["completed"] -= 1
        with pytest.raises(InvariantError):
            validate_background(r)
