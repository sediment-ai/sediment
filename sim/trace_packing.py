# SPDX-License-Identifier: AGPL-3.0-or-later
"""Measure relocation, snapshot retention and clean logical restore on scratch PG17."""

import argparse
import hashlib
import json
import os
import random
import resource
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from sediment_core import FactStore
from sediment_core.postgres_migrations import upgrade_database
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from scripts.release_rehearsal import scratch_database

from .capacity_storage import FIELDS, fingerprint, history, native, sizes
from .inference_storage import PROFILES, digest, fixture, inventory_engine, latency
from .packing import STREAMS, Reader, drain, expression, setup
from .storage_scope import adapt


def audit(conn, layout, *, recent=False):
    reader = Reader(conn.connection.driver_connection, layout, Counter())
    cols = ",".join(expression(layout, f, recent=recent) for f in FIELDS)
    sha = hashlib.sha256()
    for key, *items in conn.exec_driver_sql(
        f"select inference_call_id,{cols} from inference_calls order by inference_call_id"
    ):
        sha.update(key.encode())
        for f, item in zip(FIELDS, items, strict=True):
            v = reader.field(f, item)
            sha.update(len(v).to_bytes(8, "big") + v)
    return sha.hexdigest()


def state(engine, conn, base):
    sql = conn.exec_driver_sql
    sql("select pg_stat_clear_snapshot()")
    return dict(
        growth=sizes(engine)["total"] - base,
        inventory=inventory_engine(engine),
        database=sql("select pg_database_size(current_database())").scalar(),
        stats=[
            dict(r)
            for r in sql(
                "select relname,n_live_tup,n_dead_tup,autovacuum_count,vacuum_count from pg_stat_all_tables where relid in ('inference_calls'::regclass,(select reltoastrelid from pg_class where oid='inference_calls'::regclass))"
            ).mappings()
        ],
    )


def contention(engine, layout, writer):
    counts = Counter()
    adapt(engine, layout, counts)
    store = FactStore(engine)
    stop = Event()
    ready = Event()
    commits = []

    def write():
        for fact in history(100000):
            if stop.is_set():
                return
            if not writer.store_inference_call(fact):
                raise ValueError("writer conflict")
            commits.append(time.perf_counter())
            ready.set()
            stop.wait(0.02)

    with engine.connect() as conn:
        keys = conn.exec_driver_sql(
            "select org_id,session_id,inference_call_id from inference_calls order by inference_call_id"
        ).all()
    rng = random.Random(525)
    result = {}
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(write)
        try:
            if not ready.wait(10):
                raise ValueError("no writer")
            for path, n in (("random", 100), ("session", 12)):
                samples = []
                counts.clear()
                start = time.perf_counter()
                cpu = time.thread_time()
                sha = hashlib.sha256()
                for org, sid, key in rng.choices(keys, k=n):
                    clock = time.perf_counter()
                    calls = (
                        store.read_inference_calls(org, inference_call_ids={key})
                        if path == "random"
                        else store.read_session_inference_calls(org, sid)
                    )
                    samples.append(time.perf_counter() - clock)
                    if not calls:
                        raise ValueError("lost call")
                    for call in calls:
                        sha.update(call.model_dump_json().encode())
                end = time.perf_counter()
                result[path] = dict(
                    latency(samples),
                    samples=n,
                    counters=dict(counts),
                    cpu=time.thread_time() - cpu,
                    writes=sum(start <= t <= end for t in commits),
                    sha256=sha.hexdigest(),
                )
        finally:
            stop.set()
        future.result()
    return result


def measure(admin, url, engine, profile, layout, target, root, minimum=0):
    store = FactStore(engine)
    base = sizes(engine)["total"]
    report = dict(profile=profile, layout=layout, target=target, empty=base)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        sql = conn.exec_driver_sql

        def lsn():
            return sql("select pg_current_wal_insert_lsn()").scalar()

        def delta(start):
            return int(
                sql(
                    "select pg_wal_lsn_diff(pg_current_wal_insert_lsn(),%s)", (start,)
                ).scalar()
            )

        start = lsn()
        if layout != "pglz":
            setup(engine)
        report["setup_wal"] = delta(start)
        start = lsn()
        times = []
        for fact in fixture(profile):
            clock = time.perf_counter()
            if not store.store_inference_call(fact):
                raise ValueError("duplicate")
            times.append(time.perf_counter() - clock)
        report.update(
            calls=len(times),
            calls_s=len(times) / sum(times),
            insert=latency(times),
            wal=delta(start),
        )
        report["recent"] = state(engine, conn, base)
        if layout == "pglz":
            with engine.connect() as source:
                report["sha256"] = digest(source, "pglz")
            reader = create_engine(url, hide_parameters=True)
            try:
                report["busy"] = contention(reader, layout, store)
            finally:
                reader.dispose()
            return report
        with engine.connect().execution_options(
            isolation_level="REPEATABLE READ"
        ) as old:
            expected = digest(old, "pglz")
            eligible = sql(
                "select count(*) from inference_calls where input_messages_bytes::bigint + raw_bytes >= %s",
                (minimum,),
            ).scalar()
            report.update(minimum=minimum, eligible=eligible)
            start = lsn()
            clock = time.perf_counter()
            if drain(engine, layout, target, minimum=minimum) != eligible:
                raise ValueError("backlog")
            report.update(
                pack_s=time.perf_counter() - clock,
                pack_wal=delta(start),
                sha256=expected,
            )
            start = lsn()
            sql("vacuum analyze inference_calls")
            report["pinned_vacuum_wal"] = delta(start)
            report["pinned"] = state(engine, conn, base)
            if digest(old, "pglz") != expected:
                raise ValueError("old snapshot mismatch")
        start = lsn()
        sql("vacuum analyze inference_calls")
        report["vacuum_wal"] = delta(start)
        report["released"] = state(engine, conn, base)
        if audit(conn, layout) != expected or store.store_inference_call(fact):
            raise ValueError("publication mismatch")
        report["blocks"] = dict(
            sql(
                "select count(*) frames,sum(decoded)::bigint decoded,sum(stored)::bigint stored,max(decoded) largest from bodies"
            )
            .mappings()
            .one()
        )
        report["blast"] = sql(
            "select max(n) from (select count(*) n from inference_calls where bid is not null group by bid) q"
        ).scalar()
    archive = root / "db.dump"
    report["dump_s"] = native(url, "pg_dump", "-Fc", "-f", archive)
    report["backup"] = archive.stat().st_size
    with scratch_database(admin) as target_url:
        report["restore_s"] = native(
            target_url, "pg_restore", "-e", "-d", make_url(target_url).database, archive
        )
        other = create_engine(target_url, hide_parameters=True)
        try:
            with other.connect() as conn:
                report["fresh"] = state(other, conn, base)
                if audit(conn, layout) != expected or fingerprint(
                    engine
                ) != fingerprint(other):
                    raise ValueError("restore mismatch")
            restored = FactStore(other)
            if restored.store_inference_call(fact):
                raise ValueError("replay")
            if profile in ("large", "smoke"):
                reader = create_engine(target_url, hide_parameters=True)
                try:
                    report["busy"] = contention(reader, layout, restored)
                finally:
                    reader.dispose()
        finally:
            other.dispose()
    report["rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("layout", choices=(*STREAMS, "pglz"))
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--kib", type=int, choices=(256, 1024, 4096, 16384), default=4096
    )
    parser.add_argument("--minimum", type=int, default=0, help="G input + raw bytes")
    args = parser.parse_args()
    if args.minimum < 0 or (args.minimum and args.layout != "G"):
        parser.error("a nonzero minimum requires Layout G and a positive byte count")
    admin = os.environ["SEDIMENT_TEST_DATABASE_URL"]
    with (
        args.output.open("x") as out,
        scratch_database(admin) as url,
        tempfile.TemporaryDirectory() as root,
    ):
        upgrade_database(url)
        engine = create_engine(url, hide_parameters=True)
        try:
            result = measure(
                admin,
                url,
                engine,
                args.profile,
                args.layout,
                args.kib * 1024,
                Path(root),
                minimum=args.minimum,
            )
            result["revision"] = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip()
            json.dump(result, out)
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
