# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run from repository root against disposable PostgreSQL 17."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import platform
import resource
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path

import psycopg
from sediment_core import FactStore
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.store import OperationalReportLimitExceeded
from sediment_derive.mirror import MirrorManager
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import (
    canonical_json_bytes,
    BundleCapacityError,
    DerivationScope,
    build_derived_bundle_context,
)
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import generate_operational_model_report
from sqlalchemy import event

from scripts.release_rehearsal import scratch_database

from .capacity_capture import ORG, expected, gateway, receipt_id, same_calls, send
from .capacity_metrics import DeliveryClock, Latency, phase, plan, staging
from .capacity_storage import (
    create_engine,
    backup,
    ci_history,
    history,
    measure_session,
    sizes,
    training_fixture,
)
from .capacity_workload import PROFILES, START, payloads

stats = threading.local()


class Stream(psycopg.ServerCursor):
    def fetchmany(self, *args, **kwargs):
        rows = super().fetchmany(*args, **kwargs)
        if hasattr(stats, "counts"):
            stats.counts["fetches"] += 1
            stats.counts["rows"] += len(rows)
        return rows


def instrument(engine, report):
    @event.listens_for(engine, "connect")
    def stream(conn, _):
        conn.server_cursor_factory = Stream

    @event.listens_for(engine, "checkout")
    def checkout(*args):
        report["peak_checkouts"] = max(
            report.get("peak_checkouts", 0), engine.pool.checkedout()
        )

    @event.listens_for(engine, "after_cursor_execute")
    def count(conn, cursor, *args):
        if hasattr(stats, "counts"):
            stats.counts["queries"] += 1
            if cursor.description and cursor.rowcount > 0:
                stats.counts["rows"] += cursor.rowcount


def operations(store, first, calls, root, barrier=None, clock=None):
    end = START + timedelta(days=1)
    mirrors = MirrorManager(str(root / "mirrors"))
    stage = root / "stage"
    stage.mkdir(exist_ok=True, mode=0o700)

    def export():
        with build_derived_bundle_context(
            store,
            mirrors,
            ORG,
            scope=DerivationScope(since=START, until=end),
            temporary_parent=stage,
        ) as bundle:
            project_start = time.perf_counter()
            with project_training_bundle(
                bundle, objective="dpo", temporary_parent=stage
            ) as projection:
                projection_s = time.perf_counter() - project_start
                digest = hashlib.sha256()
                for row in projection.rows:
                    digest.update(canonical_json_bytes([row.split, row.body]) + b"\n")
                return dict(
                    training_sha256=digest.hexdigest(),
                    projection_s=projection_s,
                    calls=len(bundle.inference_calls),
                    completions=len(bundle.attributed_completions),
                    skips=projection.skipped,
                    training_rows=len(projection.rows),
                    staging_bytes=sum(
                        p.stat().st_size for p in stage.rglob("*") if p.is_file()
                    ),
                )

    def report():
        generate_operational_model_report(
            store, mirrors, ORG, OperationalReportScope(START, end, end)
        )
        return {}

    def single():
        if not same_calls(
            store.read_inference_calls(
                ORG, inference_call_ids={first.inference_call_id}
            ),
            [first],
        ):
            raise ValueError("single read mismatch")
        return {"calls": 1}

    def session():
        result = store.read_session_inference_calls(ORG, first.session_id)
        if len(result) != calls:
            raise ValueError("Session count mismatch")
        return {"calls": len(result)}

    def probe(fn):
        stats.counts = Counter(queries=0, rows=0, fetches=0)
        metrics = {}
        with phase(metrics), staging(stage, metrics) if fn is export else nullcontext():
            if barrier:
                barrier.wait(timeout=30)
                start, prior = clock.sample()
            else:
                start = time.perf_counter()
            try:
                result = dict(status="ok", **fn())
            except (OperationalReportLimitExceeded, BundleCapacityError) as exc:
                result = dict(status="refused", reason=str(exc))
            if barrier:
                finish, busy = clock.sample()
                metrics.update(start_s=start, finish_s=finish, overlap_s=busy - prior)
            else:
                finish = time.perf_counter()
        return fn.__name__, dict(
            result, seconds=finish - start, **metrics, **stats.counts
        )

    probes = (single, session, report, export)
    if barrier:
        with ThreadPoolExecutor(max_workers=len(probes)) as pool:
            return dict(pool.map(probe, probes))
    return dict(map(probe, probes))


def classify_overlap(probes, start, end):
    for probe in probes.values():
        left = probe["start_s"] - start
        right = probe["finish_s"] - start
        overlap = probe["overlap_s"]
        probe.update(
            start_s=left,
            finish_s=right,
            timing="concurrent"
            if overlap > 0
            else "after"
            if left >= end - start
            else "before"
            if right <= 0
            else "idle",
        )


async def capture(
    handler, store, fixture, sessions, calls, workers, report, root, groups
):
    times = defaultdict(Latency)
    parent_ready = asyncio.Event()
    clock = DeliveryClock()
    counts = Counter(accepted=0, duplicate=0, missing=0, refused=0, failed=0)

    report["warmup_calls"] = calls

    async def write(s):
        if s in (2, 3):
            await parent_ready.wait()
        for t, p in enumerate(fixture(s)):
            for _replay in range(1 + (t == 0)):
                kind, elapsed, ack, fid = await send(handler, p, s, t, clock)
                counts[kind] += 1
                if s == 1 and t == 0:
                    parent_ready.set()
                if fid and fid != receipt_id(p, s, t):
                    raise ValueError("receipt identity mismatch")
                if not s:
                    continue
                times[kind + "_callback"].add(elapsed)
                if ack is not None:
                    times[kind + "_ack"].add(ack)
                if kind == "accepted":
                    times[f"turn_{t}"].add(elapsed)

    report["warmup"] = {}
    with phase(report["warmup"]):
        await write(0)
    first = expected(next(fixture(0)), 0, 0)
    if counts["accepted"] != calls:
        report["receipts"] = counts
        return False
    if calls >= 2:
        report["synthetic_commit"] = training_fixture(store, first, root, groups)
    report["before"] = operations(store, first, calls, root)
    remaining = iter(range(1, sessions))

    async def worker():
        for s in remaining:
            await write(s)

    barrier = threading.Barrier(5)
    concurrent = asyncio.create_task(
        asyncio.to_thread(operations, store, first, calls, root, barrier, clock)
    )
    report["ingest"] = {}
    with phase(report["ingest"]):
        await asyncio.to_thread(barrier.wait, 30)
        start = time.perf_counter()
        cpu = time.process_time()
        await asyncio.gather(*(worker() for _ in range(workers)))
        end = time.perf_counter()
        report["ingest_cpu_s"] = time.process_time() - cpu
    report["ingest_s"] = end - start
    report["live_accepted_per_s"] = (counts["accepted"] - calls) / (end - start)
    report["probes"] = await concurrent
    classify_overlap(report["probes"], start, end)
    report["receipts"] = counts
    report["latency_s"] = {k: v.summary() for k, v in times.items()}
    return counts == Counter(accepted=sessions * calls, duplicate=sessions)


def verify(engine, store, fixture, sessions, report, calls):
    digest = hashlib.sha256()
    report.update(
        logical=Counter(),
        distribution=defaultdict(Counter),
        zstd=defaultdict(Counter),
        controls=defaultdict(lambda: defaultdict(Counter)),
    )
    report["verification"] = {}
    with phase(report["verification"]):
        for s in range(sessions):
            with store.read_snapshot() as snapshot:
                for t, p in enumerate(fixture(s)):
                    digest.update(json.dumps(p, sort_keys=True).encode() + b"\n")
                    fact = expected(p, s, t)
                    if not same_calls(
                        snapshot.read_inference_calls(
                            ORG, inference_call_ids={fact.inference_call_id}
                        ),
                        [fact],
                    ):
                        raise ValueError("redacted Fact mismatch")
    report["codec"] = {}
    with (
        phase(report["codec"]),
        engine.connect().execution_options(yield_per=1) as conn,
    ):
        for s in range(sessions):
            group = {4: "repeated", 5: "entropy"}.get(s % 6, "mixed")
            measure_session(conn, next(fixture(s))["trace_id"], report, group, calls)
    for control in report["controls"].values():
        for mode, values in control.items():
            if mode != "logical":
                report["zstd"][mode].update(values)
    report["fixture_sha256"] = digest.hexdigest()


def run(args, report, admin, url, root):
    upgrade_database(url)
    engine = create_engine(url)
    instrument(engine, report)
    store = FactStore(engine)
    sessions = args.developers * args.sessions

    def fixture(s):
        return payloads(
            s,
            args.calls,
            args.seed,
            developers=args.developers,
            size=args.size,
            per_developer=args.sessions,
            groups=args.groups,
        )

    try:
        with engine.connect() as conn:
            report["postgres"] = conn.exec_driver_sql(
                "SHOW server_version"
            ).scalar_one()
            if not report["postgres"].startswith("17."):
                raise ValueError("requires PostgreSQL 17")
            lsn = conn.exec_driver_sql(
                "SELECT pg_current_wal_insert_lsn()"
            ).scalar_one()
        baseline = sizes(engine)
        with gateway(store, url) as handler:
            if not asyncio.run(
                capture(
                    handler,
                    store,
                    fixture,
                    sessions,
                    args.calls,
                    args.workers,
                    report,
                    root,
                    args.groups,
                )
            ):
                return False
        with engine.connect() as conn:
            report["wal_bytes"] = int(
                conn.exec_driver_sql(
                    "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),%s)", (lsn,)
                ).scalar_one()
            )
        report["growth"] = {k: v - baseline[k] for k, v in sizes(engine).items()}
        report["bytes_per_developer"] = report["growth"]["total"] / args.developers
        verify(engine, store, fixture, sessions, report, args.calls)
        report["wal_per_payload_byte"] = report["wal_bytes"] / sum(
            report["logical"].values()
        )
        report["backup"] = backup(admin, url, engine, root)
        start = time.perf_counter()
        for fact in history(args.history):
            if not store.store_inference_call(fact):
                raise ValueError("duplicate history")
        for outcome in ci_history(args.ci_history):
            if not store.store_ci_outcome(outcome):
                raise ValueError("duplicate outcome")
        report["history_setup_s"] = time.perf_counter() - start
        with engine.connect() as conn:
            total = conn.exec_driver_sql(
                "SELECT count(*) FROM inference_calls"
            ).scalar_one()
            if total != sessions * args.calls + args.history:
                raise ValueError("population mismatch")
        report["total_calls"] = total
        report["operations"] = operations(
            store, expected(next(fixture(0)), 0, 0), args.calls, root
        )
        return True
    finally:
        engine.dispose()


def check_outcomes(report):
    p = report["profile"]
    errors = []
    for phase_name in ("before", "probes", "operations"):
        for name, result in report[phase_name].items():
            valid = result["status"] == "ok"
            if name == "export" and valid:
                valid = (
                    result["calls"] == p["calls"]
                    and result["training_rows"]
                    == (p["groups"] if p["calls"] >= 2 else 0)
                    and result["training_sha256"]
                    == report["before"]["export"].get("training_sha256")
                )
            if not valid:
                errors.append(f"{phase_name}.{name}")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--output", required=True, type=Path)
    for name in ("developers", "sessions", "calls", "history"):
        parser.add_argument("--" + name, type=int)
    parser.add_argument("--ci-history", type=int, default=0)
    parser.add_argument("--groups", type=int)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--size", type=int, default=2048)
    parser.add_argument("--seed", type=int, default=520)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    for name, value in zip(
        ("developers", "sessions", "calls", "history"),
        PROFILES[args.profile],
        strict=True,
    ):
        if getattr(args, name) is None:
            setattr(args, name, value)
    if args.groups is None:
        args.groups = 16 if args.profile == "groups" else 1
    if args.groups < 1 or (args.groups > 1 and args.calls < 6 + 2 * args.groups):
        parser.error("need at least 6 + 2 * groups calls for multiple pairs")
    n = args.developers * args.sessions
    if (
        min(args.developers, args.sessions, args.calls, args.workers, args.size) < 1
        or n < 2
        or min(args.history, args.ci_history) < 0
        or args.calls > 1000
    ):
        parser.error(
            "need positive dimensions, >=2 Sessions, <=1000 turns and nonnegative history"
        )
    total = n * args.calls
    report = dict(
        ram_bytes=os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"),
        schema_version=2,
        profile={k: v for k, v in vars(args).items() if k != "output"},
        projection=plan(args),
        revision=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        platform=platform.platform(),
        dirty=bool(subprocess.check_output(["git", "status", "--porcelain"])),
        cpus=os.cpu_count(),
        machine=platform.machine(),
        python=platform.python_version(),
    )
    if (
        args.profile in ("enterprise", "pilot")
        or total > 10000
        or report["projection"]["disk_bytes"] > 2**32
        or args.size * args.calls**2 * n > 2**30
    ) and not args.execute:
        report["status"] = "plan_only"
    else:
        if args.execute:
            print(json.dumps(report["projection"]), file=sys.stderr, flush=True)
        logging.disable(logging.WARNING)
        admin = os.environ["SEDIMENT_TEST_DATABASE_URL"]
        start = time.perf_counter()
        cpu = time.process_time()
        with tempfile.TemporaryDirectory() as root, scratch_database(admin) as url:
            report["status"] = (
                "verified"
                if run(args, report, admin, url, Path(root))
                else "receipt_mismatch"
            )
        report["cpu_s"] = time.process_time() - cpu
        report["duration_s"] = time.perf_counter() - start
        report["peak_rss_bytes"] = resource.getrusage(
            resource.RUSAGE_SELF
        ).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    if report["status"] == "verified":
        report["unexpected"] = check_outcomes(report)
        if report["unexpected"]:
            report["status"] = "unexpected_outcome"
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    if report["status"] in ("receipt_mismatch", "unexpected_outcome"):
        sys.exit(1)


if __name__ == "__main__":
    main()
