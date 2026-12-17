# SPDX-License-Identifier: AGPL-3.0-or-later
"""One minute of periodic G maintenance with a pinned reader on a private PG17."""

import hashlib
import json
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sediment_core import FactStore
from sediment_export.derived_bundle import canonical_json_bytes
from sqlalchemy import create_engine

from .capacity_capture import ORG
from .capacity_storage import sizes
from .inference_storage import fixture, latency
from .packing import batch, setup
from .packing_recovery import check
from .report_capacity import reports
from .storage_reads import server
from .storage_scope import adapt


def run(engine, root):
    setup(engine)
    calls = list(fixture("smoke"))
    store = FactStore(engine)
    for call in calls:
        check(store.store_inference_call(call))
    reader = create_engine(engine.url, hide_parameters=True)
    try:
        counts = Counter()
        adapt(reader, "G", counts)
        view = FactStore(reader)

        def historical():
            counts.clear()
            data = canonical_json_bytes(reports(view, root, historical=True)["model"]())
            check(not counts["blocks"])
            return hashlib.sha256(data).hexdigest()

        def fact(i):
            tag = f"paced-{i}"
            return calls[i % 60].model_copy(
                update=dict(
                    inference_call_id=tag,
                    model_call_id=tag,
                    session_id=f"paced-{i // 10}",
                )
            )

        def wait(deadline):
            time.sleep(max(0, deadline - time.perf_counter()))

        def writer(index):
            times = []
            for i in range(index, 1200, 2):
                wait(start + i * 0.05)
                clock = time.perf_counter()
                check(store.store_inference_call(fact(i)))
                times.append(time.perf_counter() - clock)
            return times

        def backlog():
            with reader.connect() as conn:
                return conn.exec_driver_sql(
                    "select count(*) from inference_calls where bid is null"
                ).scalar()

        def tick():
            with engine.begin() as conn:
                return batch(conn, "G")

        ordered = sorted(calls, key=lambda c: (c.observed_at, c.inference_call_id))
        history = historical()
        backlog_samples = []
        ticks = []
        with view.read_snapshot() as old, ThreadPoolExecutor(2) as pool:
            check(old.read_inference_calls(ORG) == ordered)
            start = time.perf_counter()
            writers = [pool.submit(writer, index) for index in range(2)]
            for step in range(1, 121):
                wait(start + step * 0.5)
                backlog_samples.append(backlog())
                clock = time.perf_counter()
                for _ in range(2):
                    if not tick():
                        break
                ticks.append(time.perf_counter() - clock)
                if step % 10 == 0:
                    check(old.read_inference_calls(ORG) == ordered)
                    historical()
            times = writers[0].result() + writers[1].result()
            suffix = backlog()
            while tick():
                pass
            check(backlog() == 0)
            check(old.read_inference_calls(ORG) == ordered)
            pinned = sizes(engine)["total"]
        elapsed = time.perf_counter() - start
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql("vacuum analyze inference_calls")
        actual = view.read_inference_calls(ORG)
        check(len(actual) == 1260)
        expected = {c.inference_call_id: c for c in calls}
        expected.update({f"paced-{i}": fact(i) for i in range(1200)})
        check(
            all(expected.pop(c.inference_call_id) == c for c in actual) and not expected
        )
        return dict(
            calls=len(actual),
            elapsed=elapsed,
            backlog=backlog_samples,
            suffix=suffix,
            insert=latency(times),
            maintenance=latency(ticks),
            pinned=pinned,
            released=sizes(engine)["total"],
            initial_report=history,
            final_report=historical(),
        )
    finally:
        reader.dispose()


if __name__ == "__main__":
    with (
        Path(sys.argv[1]).open("x") as out,
        tempfile.TemporaryDirectory(dir="/tmp") as tmp,
        server(Path(tmp)) as (engine, _),
    ):
        json.dump(run(engine, Path(tmp)), out)
