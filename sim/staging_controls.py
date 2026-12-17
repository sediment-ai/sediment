# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repeat selected-only export probes without recapturing unrelated Sessions."""

import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from sediment_export import derived_bundle as db
from sediment_export._record_storage import StagedRecords
from sim import capacity
from sim.capacity_metrics import phase, staging


def sample(store, root):
    report = {}
    counts = Counter()
    original = StagedRecords.__getitem__

    def read(records, *args):
        counts[records.name] += 1
        return original(records, *args)

    fetch = capacity.Stream.fetchmany

    def timed_fetch(cursor, *args, **kwargs):
        start = time.perf_counter()
        result = fetch(cursor, *args, **kwargs)
        capacity.stats.counts["fetch_s"] += time.perf_counter() - start
        return result

    stage = root / "stage"
    stage.mkdir(exist_ok=True)
    capacity.stats.counts = Counter()
    start = time.process_time()
    with (
        phase(report),
        patch.object(capacity.Stream, "fetchmany", timed_fetch),
        staging(stage, report),
        patch.object(StagedRecords, "__getitem__", read),
    ):
        with db.build_derived_bundle_context(
            store,
            capacity.MirrorManager(str(root / "mirrors")),
            capacity.ORG,
            scope=db.DerivationScope(
                since=capacity.START - timedelta(days=1),
                until=capacity.START + timedelta(days=1),
            ),
            temporary_parent=stage,
        ) as bundle:
            counts.clear()
            report["sessions"] = len(bundle.rollouts)
            projected = time.perf_counter()
            with capacity.project_training_bundle(
                bundle, objective="dpo", temporary_parent=stage
            ) as result:
                report["projection_s"] = time.perf_counter() - projected
                report["random_reads"] = counts
                report["skips"] = result.skipped
                report["rows"] = len(result.rows)
                digest = hashlib.sha256()
                for row in result.rows:
                    digest.update(
                        db.canonical_json_bytes([row.split, row.body]) + b"\n"
                    )
                report["sha256"] = digest.hexdigest()
    report["cpu_s"] = time.process_time() - start
    report["sql"] = capacity.stats.counts
    return report


def control(sessions, calls, size, groups):
    with (
        tempfile.TemporaryDirectory() as directory,
        capacity.scratch_database(os.environ["SEDIMENT_TEST_DATABASE_URL"]) as url,
    ):
        root = Path(directory)
        capacity.upgrade_database(url)
        engine = capacity.create_engine(url)
        capacity.instrument(engine, {})

        @capacity.event.listens_for(engine, "before_cursor_execute")
        def before(conn, *args):
            conn.info["start"] = time.perf_counter()

        @capacity.event.listens_for(engine, "after_cursor_execute")
        def after(conn, *args):
            if hasattr(capacity.stats, "counts"):
                capacity.stats.counts["execute_s"] += (
                    time.perf_counter() - conn.info["start"]
                )

        store = capacity.FactStore(engine)
        digest = hashlib.sha256()
        try:
            for session in range(sessions):
                for turn, payload in enumerate(
                    capacity.payloads(
                        session, calls, seed=520, size=size, groups=groups
                    )
                ):
                    digest.update(json.dumps(payload, sort_keys=True).encode() + b"\n")
                    call = capacity.expected(payload, session, turn)
                    if session == turn == 0:
                        first = call
                    if not store.store_inference_call(call):
                        raise ValueError("duplicate control call")
            capacity.training_fixture(store, first, root, groups)
            samples = [sample(store, root) for _ in range(3)]
            if any(
                s["sessions"] != sessions
                or s["rows"] != groups
                or s["sha256"] != samples[0]["sha256"]
                for s in samples
            ):
                raise ValueError("inconsistent control projection")
            return dict(
                sessions=sessions,
                calls=calls,
                size=size,
                groups=groups,
                fixture_sha256=digest.hexdigest(),
                samples=samples,
            )
        finally:
            engine.dispose()


if __name__ == "__main__":
    for dimensions in [
        (1, 10, 2048, 1),
        (1, 38, 2048, 16),
        (24, 10, 2048, 1),
        (1, 50, 20480, 1),
    ]:
        print(json.dumps(control(*dimensions)), flush=True)
