# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opt-in sustained capture and checkpoint timing on isolated PostgreSQL 17."""

import argparse
import hashlib
import json
import os
import re
import resource
import random
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import islice
from pathlib import Path

from sediment_core import FactStore
from sqlalchemy import create_engine

from .capacity_capture import ORG
from .capacity_storage import history, sizes
from .inference_storage import fixture, latency, inventory_engine
from .packing import CUTOFF, drain, setup
from .packing_recovery import check
from .storage_reads import server, read
from .storage_scope import adapt

MODES = ("text", "inline", "separate", "early")
CYCLES = 8


def cohort(template, i):
    # Repeat the same changing-file history with fresh identities. Interleave
    # ten tiny rows that remain inline across all layouts.
    rows = []
    for j, f in enumerate(template):
        key = f"epoch-{i}-{j}"
        rows.append(
            f.model_copy(
                update=dict(
                    inference_call_id=key, model_call_id=key, session_id=f"heavy-{i}"
                )
            )
        )
    tiny = list(islice(history((i + 1) * 10), i * 10, None))
    return [v for j in range(10) for v in [*rows[j * 5 : j * 5 + 5], tiny[j]]]


def wal_stats(sql, data, start):
    end = sql("select pg_current_wal_flush_lsn()").scalar()
    delta = int(sql("select pg_wal_lsn_diff(%s,%s)", (end, start)).scalar())
    stats = subprocess.check_output(
        ["pg_waldump", "-p", data / "pg_wal", "-s", start, "-e", end, "--stats"],
        env={"LC_ALL": "C", "PATH": os.environ["PATH"]},
        text=True,
    )
    total = next(
        re.findall(r"\b[0-9]+\b", re.sub(r"\[[^]]*\]", "", line))
        for line in stats.splitlines()
        if line.startswith("Total ")
    )
    check(len(total) == 4 and int(total[1]) + int(total[2]) == int(total[3]))
    return end, dict(wal=delta, images=int(total[2]))


def verify(view, groups):
    sha = hashlib.sha256()
    for rows in groups:
        for offset in range(0, len(rows), 10):
            expected = {v.inference_call_id: v for v in rows[offset : offset + 10]}
            got = view.read_inference_calls(ORG, inference_call_ids=set(expected))
            check(
                {v.inference_call_id: v for v in got} == expected
                and len(got) == len(expected)
            )
            for v in got:
                sha.update(v.model_dump_json().encode() + b"\n")
    return sha.hexdigest()


def trial(engine, data, groups, mode, period):
    packed = mode != "text"
    recent = mode in ("separate", "early")
    base = sizes(engine)["total"]
    if packed:
        setup(engine, recent=recent)
    writer = FactStore(engine)
    reader = create_engine(engine.url, hide_parameters=True)
    maintenance = create_engine(engine.url, hide_parameters=True)
    counts = Counter()
    adapt(reader, "G" if packed else "pglz", counts, recent=recent, batched=packed)
    view = FactStore(reader)
    clock = time.perf_counter
    result = dict(cycles=[], mode=mode, period=period)
    inserts = []
    sessions = []
    points = []
    outputs = []
    commits = []
    with ExitStack() as stack:
        stack.callback(reader.dispose)
        stack.callback(maintenance.dispose)
        control = stack.enter_context(
            maintenance.connect().execution_options(isolation_level="AUTOCOMMIT")
        )
        sql = control.exec_driver_sql
        pool = stack.enter_context(ThreadPoolExecutor(2))
        pin = stack.enter_context(ExitStack())

        def vacuum():
            sql("vacuum analyze inference_calls")
            if recent:
                sql("vacuum analyze recent")

        def state():
            pending = (
                sql(
                    "select count(*) from inference_calls where bid is null and input_messages_bytes::bigint+raw_bytes >= 2048"
                ).scalar()
                if packed
                else None
            )
            if recent:
                check(sql("select count(*) from recent").scalar() == pending)
            return dict(
                growth=sizes(maintenance)["total"] - base,
                pending=pending,
                toast=sql(
                    "select pg_relation_size(reltoastrelid) from pg_class where oid=%s::regclass",
                    ("recent" if recent else "inference_calls",),
                ).scalar(),
            )

        late = []

        def capture(rows, lane, when):
            samples = []
            for j in range(lane, len(rows), 2):
                time.sleep(max(0, when + period * j / len(rows) - clock()))
                t = clock()
                late.append(t - when - period * j / len(rows))
                check(writer.store_inference_call(rows[j]))
                commits.append(clock())
                samples.append(clock() - t)
            return samples

        def pack(i):
            if packed:
                check(
                    drain(
                        maintenance,
                        "G",
                        session=f"heavy-{i}",
                        minimum=CUTOFF,
                        recent=recent,
                    )
                    == 50
                )

        def checkpoint():
            t = clock()
            sql("checkpoint")
            return clock() - t

        def measure_reads(i):
            rows = groups[i]
            sid = rows[0].session_id
            counts.clear()
            t = clock()
            got = view.read_session_inference_calls(ORG, sid)
            sessions.append(clock() - t)
            check(
                got
                == [
                    v.model_copy(update={"raw": {}})
                    for j, v in enumerate(rows)
                    if j % 6 != 5
                ]
            )
            counters = dict(counts)
            if packed:
                check(0 < counts["frames_fetched"] == counts["blocks"])
            for j in range(0, 60, 6):
                v = rows[j]
                t = clock()
                check(
                    view.read_inference_calls(
                        ORG, inference_call_ids={v.inference_call_id}
                    )
                    == [v]
                )
                points.append(clock() - t)
                counts.clear()
                t = clock()
                read(view, data.parent, v, sid, "output")
                outputs.append(clock() - t)
                check(not counts["blocks"])
            return counters

        sql("checkpoint")
        lsn = sql("select pg_current_wal_insert_lsn()").scalar()
        start = clock()
        for i, rows in enumerate(groups):
            when = start + i * period
            jobs = [pool.submit(capture, rows, lane, when) for lane in range(2)]
            time.sleep(max(0, when + 1 - clock()))
            row = {}
            if i:
                if i == 1:
                    old = pin.enter_context(view.read_snapshot())
                    original = old.read_session_inference_calls(ORG, "heavy-0")
                    check(len(original) == 50)
                if mode != "early":
                    row["checkpoint_s"] = checkpoint()
                begin = clock()
                pack(i - 1)
                row["pack_s"] = clock() - begin
                if mode == "early":
                    row["checkpoint_s"] = checkpoint()
                row["pack_commits"] = sum(
                    begin <= t <= begin + row["pack_s"] for t in commits
                )
                vacuum()
                row["read"] = measure_reads(i - 1)
                if i <= 3:
                    check(old.read_session_inference_calls(ORG, "heavy-0") == original)
                    if i == 3:
                        pin.close()
                if i == 4:
                    vacuum()
                row["overlapping_commits"] = sum(begin <= t <= clock() for t in commits)
            for job in jobs:
                inserts.extend(job.result())
            row.update(state())
            row["elapsed_s"] = clock() - start
            lsn, stats = wal_stats(sql, data, lsn)
            row.update(stats)
            result["cycles"].append(row)
            print(mode, i + 1, row["growth"], row["pending"], flush=True)
        result.update(
            seconds=clock() - start,
            insert=latency(inserts),
            schedule_lag=latency(late),
            session=latency(sessions),
            point=latency(points),
            output=latency(outputs),
        )
        check(len(commits) == len(groups) * 60)
        if mode != "early":
            checkpoint()
        pack(len(groups) - 1)
        if mode == "early":
            checkpoint()
        vacuum()
        result["final"] = dict(state(), **wal_stats(sql, data, lsn)[1])
        result["inventory"] = inventory_engine(maintenance)
        check(not writer.store_inference_call(groups[0][0]))
        check(sql("select count(*) from inference_calls").scalar() == len(commits))
        result["sha256"] = verify(view, groups)
        # Remove timing differences caused by the maintenance thread running
        # its probes at different positions in the writer cycle.
        result["idle"] = {}
        for path in ("metadata", "output", "full"):
            times = []
            counts.clear()
            for fact in random.Random(525).choices(
                [
                    v
                    for j, v in enumerate(groups[0])
                    if j % 6 != 5 and (path != "output" or v.output_messages)
                ],
                k=100,
            ):
                t = clock()
                read(view, data.parent, fact, fact.session_id, path)
                times.append(clock() - t)
            if path != "full":
                check(not counts["blocks"])
            result["idle"][path] = dict(latency(times), counts=dict(counts))
        result["rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("output", type=Path)
    parser.add_argument("period", type=int, choices=(8, 12), nargs="?", default=8)
    args = parser.parse_args()
    if shutil.disk_usage("/tmp").free < 6 * 1024**3:
        parser.error("need at least 6 GiB free on /tmp")
    template = list(islice(fixture("large"), 50))
    groups = [cohort(template, i) for i in range(CYCLES)]
    with (
        args.output.open("x") as out,
        tempfile.TemporaryDirectory(dir="/tmp") as tmp,
        server(Path(tmp), keep_wal=True) as (engine, data),
    ):
        report = trial(engine, data, groups, args.mode, args.period)
        json.dump(report, out, sort_keys=True)


if __name__ == "__main__":
    main()
