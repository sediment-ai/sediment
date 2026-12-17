# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opt-in PG17 backend termination and immediate restart on owned socket clusters."""

import argparse
import json
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sediment_core import FactStore
from sqlalchemy.exc import DBAPIError

from .capacity_storage import sizes
from .inference_storage import digest, fixture, install_writer
from .packing import CUTOFF, MAXIMUM, batch, drain, setup
from .storage_reads import server
from .storage_scope import adapt
from .trace_packing import audit


def check(value):
    if not value:
        raise ValueError("recovery invariant failed")


def backup(command, data, *args):
    subprocess.run(
        [command, "-h", data.parent, "-p", "5432", "-U", "postgres", *args],
        check=True,
        timeout=60,
    )


def recovery(root, *, recent=False):
    options = dict(recent=recent, minimum=CUTOFF if recent else 0)

    def raw_digest(conn):
        return audit(conn, "G", recent=True) if recent else digest(conn, "pglz")

    archive = root / "mixed.dump"
    report = {}
    calls = list(fixture("smoke"))
    with server(root) as (engine, data):
        setup(engine, recent=recent)
        store = FactStore(engine)
        for fact in calls:
            check(store.store_inference_call(fact))
        with engine.connect() as conn:
            expected = raw_digest(conn)
        for point in ("locked", "verified", "located", "disk"):
            try:
                with engine.begin() as conn:
                    pid = conn.exec_driver_sql("select pg_backend_pid()").scalar()

                    def interrupt(stage, point=point, pid=pid):
                        if point == "disk" and stage == "located":
                            conn.exec_driver_sql("set local work_mem='64kB'")
                            conn.exec_driver_sql("set local temp_file_limit=0")
                            conn.exec_driver_sql(
                                "select i from generate_series(1,100000) i order by i desc"
                            )
                        if stage == point:
                            with engine.connect() as control:
                                check(
                                    control.exec_driver_sql(
                                        "select pg_terminate_backend(%s,5000)", (pid,)
                                    ).scalar()
                                )
                            conn.exec_driver_sql("select 1")

                    batch(conn, "G", hook=interrupt, **options)
            except DBAPIError as exc:
                check(
                    exc.orig.sqlstate == "53400"
                    if point == "disk"
                    else exc.connection_invalidated
                )
                report[point] = exc.orig.sqlstate
            else:
                raise ValueError("missed injection")
            with engine.connect() as conn:
                check(conn.exec_driver_sql("select count(*) from bodies").scalar() == 0)
                check(raw_digest(conn) == expected)
        with engine.begin() as conn:
            check(batch(conn, "G", **options) == 10)
        with engine.begin() as conn:

            def dump(stage):
                if stage == "located":
                    backup("pg_dump", data, "-Fc", "-f", archive, "postgres")

            check(batch(conn, "G", hook=dump, **options) == 10)
        engine.dispose()
        subprocess.run(
            [
                "pg_ctl",
                "-D",
                data,
                "-l",
                data.parent / "log",
                "-s",
                "-w",
                "-m",
                "immediate",
                "restart",
            ],
            check=True,
        )
        with engine.connect() as conn:
            check(data.samefile(conn.exec_driver_sql("show data_directory").scalar()))
            check(audit(conn, "G", recent=recent) == expected)
        check(drain(engine, "G", **options) == 40)
        with engine.connect() as conn:
            check(audit(conn, "G", recent=recent) == expected)
        report.update(sha256=expected, restarted=60, resumed=40)
    other = root / "restore"
    other.mkdir()
    with server(other) as (engine, data):
        backup(
            "pg_restore",
            data,
            "-e",
            "--clean",
            "--if-exists",
            "-d",
            "postgres",
            archive,
        )
        with engine.connect() as conn:
            check(audit(conn, "G", recent=recent) == expected)
            check(
                conn.exec_driver_sql(
                    "select count(*) from inference_calls where bid is not null"
                ).scalar()
                == 10
            )
        store = FactStore(engine)
        if recent:
            install_writer(engine, "recent", recent_range=(CUTOFF, MAXIMUM))
        check(not store.store_inference_call(calls[0]))
        check(drain(engine, "G", **options) == 50)
        report["mixed_restore"] = 60
        adapt(engine, "G", Counter(), recent=recent, batched=recent)
        cycles = []
        for cycle in range(4):

            def write(group, cycle=cycle):
                for i in range(group, 60, 2):
                    tag = f"cycle-{cycle}-{i}"
                    fact = calls[i].model_copy(
                        update=dict(inference_call_id=tag, model_call_id=tag)
                    )
                    check(store.store_inference_call(fact))

            start = time.perf_counter()
            with ThreadPoolExecutor(2) as pool:
                jobs = [pool.submit(write, i) for i in range(2)]
                peak = packed = 0
                while not all(job.done() for job in jobs):
                    time.sleep(0.05)
                    with engine.begin() as conn:
                        peak = max(
                            peak,
                            conn.exec_driver_sql(
                                "select count(*) from inference_calls where bid is null"
                            ).scalar(),
                        )
                        packed += batch(conn, "G", **options)
                for job in jobs:
                    job.result()
            suffix = drain(engine, "G", **options)
            check(packed + suffix == 60)
            elapsed = time.perf_counter() - start
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                conn.exec_driver_sql("vacuum analyze inference_calls")
            check(len(store.read_inference_calls(calls[0].org_id)) == 60 * (cycle + 2))
            cycles.append(
                dict(
                    sampled_peak=peak,
                    suffix=suffix,
                    seconds=elapsed,
                    total=sizes(engine)["total"],
                )
            )
        report["cycles"] = cycles
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--recent", action="store_true")
    args = parser.parse_args()
    with (
        args.output.open("x") as out,
        tempfile.TemporaryDirectory(dir="/tmp") as tmp,
    ):
        json.dump(recovery(Path(tmp), recent=args.recent), out)
