# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded timing histograms, phase sampling and workload planning."""

import json
import math
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import psutil
from sediment_export._record_storage import RecordStore


class Latency:
    """One-percent geometric buckets with a nanosecond floor."""

    def __init__(self):
        self.bins = Counter()

    def add(self, seconds):
        self.bins[math.ceil(math.log(max(seconds, 1e-9), 1.01))] += 1

    def summary(self):
        result = {"count": self.bins.total()}
        cumulative = 0
        for bucket, count in sorted(self.bins.items()):
            cumulative += count
            for q in (50, 95, 99):
                if cumulative * 100 >= q * result["count"]:
                    result.setdefault(f"p{q}", 1.01**bucket)
        return result


@contextmanager
def phase(metrics):
    process = psutil.Process()
    stop = threading.Event()
    start = time.perf_counter()
    metrics["rss_start_bytes"] = process.memory_info().rss

    def sample():
        metrics["rss_peak_bytes"] = max(
            metrics.get("rss_peak_bytes", metrics["rss_start_bytes"]),
            process.memory_info().rss,
        )

    def poll():
        while not stop.wait(0.005):
            sample()

    worker = threading.Thread(target=poll, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
        sample()
        metrics["wall_s"] = time.perf_counter() - start


@contextmanager
def staging(stage, metrics):
    """Append-only stage files reach a local maximum just before cleanup."""
    close = RecordStore.close
    metrics["peak_staging_bytes"] = 0

    def observed(store):
        if store.directory.parent == stage:
            size = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file())
            metrics["peak_staging_bytes"] = max(metrics["peak_staging_bytes"], size)
        close(store)

    with patch.object(RecordStore, "close", observed):
        yield


def plan(args):
    """Scale measured six-Session controls by calls and growing content."""
    root = Path(__file__).parent / "baseline"

    def load(name):
        return json.loads((root / f"{name}.json").read_text())

    controls = [load("smoke"), load("large")]
    regression = load("regression")
    count = args.developers * args.sessions * args.calls
    metadata = args.history + args.ci_history
    estimates = []
    for data in controls:
        p = data["profile"]
        calls = count / (p["developers"] * p["sessions"] * p["calls"])
        # Fixed envelope plus approximately triangular repeated tool bytes.
        payload = (
            calls
            * (8192 + (args.calls - 1) * (args.size + 512))
            / (8192 + (p["calls"] - 1) * (p["size"] + 512))
        )
        factor = max(calls, payload)
        stage = max(
            data["operations"]["export"]["staging_bytes"],
            data["operations"]["export"].get("peak_staging_bytes", 0),
        )
        disk = dict(
            database_and_restore=2 * data["growth"]["total"] * factor,
            wal=data["wal_bytes"] * factor,
            dump=data["backup"]["bytes"] * factor,
            staging=stage * max(1, payload * 6 / (args.developers * args.sessions)),
            metadata=metadata * 4096,
        )
        estimates.append(
            dict(
                reference=data["revision"],
                disk={k: math.ceil(v) for k, v in disk.items()},
                disk_bytes=math.ceil(sum(disk.values())),
                seconds=math.ceil(
                    data["duration_s"] * factor
                    + metadata * regression["history_setup_s"] / 50001
                ),
            )
        )
    # RSS includes verification, projection, and client buffers. Scale by
    # the largest selected Session and concurrency, never by the whole corpus.
    reference = controls[-1]
    p = reference["profile"]
    scale = (args.calls / p["calls"]) ** 2 * (args.size + 512) / (p["size"] + 512)
    memory = (
        reference["peak_rss_bytes"]
        * max(1, scale)
        * max(1, args.workers / p["workers"])
    )
    # Current main reads organization summaries even when it later refuses.
    history_memory = (
        max(0, regression["peak_rss_bytes"] - controls[0]["peak_rss_bytes"])
        * (count + metadata)
        / 50001
    )
    return dict(
        history_memory_bytes=math.ceil(history_memory),
        scenarios=estimates,
        disk_bytes=max(e["disk_bytes"] for e in estimates),
        memory_bytes=math.ceil(memory + history_memory),
        seconds=max(e["seconds"] for e in estimates),
    )


class DeliveryClock:
    """Elapsed time with at least one in-flight delivery, without double counting."""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = 0.0
        self.active = 0
        self.last = 0.0

    def sample(self, change=0):
        with self.lock:
            now = time.perf_counter()
            if self.active:
                self.busy += now - self.last
            self.last = now
            self.active += change
            return now, self.busy

    @contextmanager
    def delivery(self):
        self.sample(1)
        try:
            yield
        finally:
            self.sample(-1)
