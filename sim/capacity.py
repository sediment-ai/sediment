# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run from repository root against disposable PostgreSQL 17."""

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import platform
import resource
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

import psycopg
from sediment_core import FactStore
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.store import OperationalReportLimitExceeded
from sediment_derive.mirror import MirrorManager
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import (
    BundleCapacityError,
    DerivationScope,
    build_derived_bundle_context,
)
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import generate_operational_model_report
from sqlalchemy import create_engine, event

from scripts.release_rehearsal import scratch_database

from .capacity_capture import ORG, expected, gateway, receipt_id, send
from .capacity_storage import (
    MIB,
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


def operations(store, first, calls, root):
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
            with project_training_bundle(
                bundle, objective="dpo", temporary_parent=stage
            ) as projection:
                return dict(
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
        if store.read_inference_calls(
            ORG, inference_call_ids={first.inference_call_id}
        ) != [first]:
            raise ValueError("single read mismatch")
        return {"calls": 1}

    def session():
        result = store.read_session_inference_calls(ORG, first.session_id)
        if len(result) != calls:
            raise ValueError("Session count mismatch")
        return {"calls": len(result)}

    results = {}
    for fn in (single, session, report, export):
        stats.counts = Counter(queries=0, rows=0, fetches=0)
        start = time.perf_counter()
        try:
            result = dict(status="ok", **fn())
        except (OperationalReportLimitExceeded, BundleCapacityError) as exc:
            result = dict(status="refused", reason=str(exc))
        results[fn.__name__] = dict(
            result, seconds=time.perf_counter() - start, **stats.counts
        )
        del stats.counts
    return results


def samples(values):
    ordered = sorted(values)
    return {
        f"p{q}": ordered[math.ceil(len(ordered) * q / 100) - 1] for q in (50, 95, 99)
    }


async def capture(handler, store, fixture, sessions, calls, workers, report, root):
    times = defaultdict(list)
    counts = Counter(accepted=0, duplicate=0, missing=0, refused=0, failed=0)

    report["warmup_calls"] = calls

    async def write(s):
        for t, p in enumerate(fixture(s)):
            for _replay in range(1 + (t == 0)):
                kind, elapsed, ack, fid = await send(handler, p, s, t)
                counts[kind] += 1
                if fid and fid != receipt_id(p, s, t):
                    raise ValueError("receipt identity mismatch")
                if not s:
                    continue
                times[kind + "_callback"].append(elapsed)
                if ack is not None:
                    times[kind + "_ack"].append(ack)
                if kind == "accepted":
                    times[f"turn_{t}"].append(elapsed)

    await write(0)
    first = expected(next(fixture(0)), 0, 0)
    if counts["accepted"] != calls:
        report["receipts"] = counts
        return False
    if calls >= 2:
        report["synthetic_commit"] = training_fixture(store, first, root)
    report["before"] = operations(store, first, calls, root)
    remaining = iter(range(1, sessions))

    async def worker():
        for s in remaining:
            await write(s)

    start = time.perf_counter()
    cpu = time.process_time()
    concurrent = asyncio.create_task(
        asyncio.to_thread(operations, store, first, calls, root)
    )
    await asyncio.gather(*(worker() for _ in range(workers)))
    report["ingest_s"] = time.perf_counter() - start
    report["ingest_cpu_s"] = time.process_time() - cpu
    report["live_accepted_per_s"] = (counts["accepted"] - calls) / report["ingest_s"]
    report["concurrent"] = await concurrent
    report["receipts"] = counts
    report["latency_s"] = {k: samples(v) for k, v in times.items()}
    return counts == Counter(accepted=sessions * calls, duplicate=sessions)


def verify(engine, store, fixture, sessions, report):
    digest = hashlib.sha256()
    report.update(
        logical=Counter(),
        distribution=defaultdict(Counter),
        zstd=defaultdict(Counter),
        controls=defaultdict(lambda: defaultdict(Counter)),
    )
    with engine.connect() as conn:
        for s in range(sessions):
            facts = []
            for t, p in enumerate(fixture(s)):
                digest.update(json.dumps(p, sort_keys=True).encode() + b"\n")
                facts.append(expected(p, s, t))
            if (
                store.read_inference_calls(
                    ORG, inference_call_ids={f.inference_call_id for f in facts}
                )
                != facts
            ):
                raise ValueError("redacted Fact mismatch")
            group = {4: "repeated", 5: "entropy"}.get(s % 6, "mixed")
            measure_session(conn, facts[0].session_id, report, group)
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
            s, args.calls, args.seed, developers=args.developers, size=args.size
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
        verify(engine, store, fixture, sessions, report)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--output", required=True, type=Path)
    for name in ("developers", "sessions", "calls", "history"):
        parser.add_argument("--" + name, type=int)
    parser.add_argument("--ci-history", type=int, default=0)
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
    session_bytes = args.calls * (8192 + 3 * (args.calls + 32) * (args.size + 512))
    plan = dict(
        disk_bytes=6 * session_bytes * n + (args.history + args.ci_history) * 4096,
        memory_bytes=12 * session_bytes
        + args.workers * session_bytes
        + total * 256
        + 256 * MIB,
        seconds_at_50_calls_s=(total + args.history + args.ci_history) / 50,
    )
    report = dict(
        ram_bytes=os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"),
        schema_version=1,
        profile={k: v for k, v in vars(args).items() if k != "output"},
        projection=plan,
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
        or plan["disk_bytes"] > 2**32
    ) and not args.execute:
        report["status"] = "plan_only"
    else:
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
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    if report["status"] == "receipt_mismatch":
        sys.exit(1)


if __name__ == "__main__":
    main()
