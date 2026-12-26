# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public workload contract for scoped reads and storage experiments."""

import json
import os
import subprocess
import sys
from collections import Counter

import pytest
from sediment_capture import resolve_identity

from sim.capacity import check_outcomes, classify_overlap
from sim.capacity_metrics import DeliveryClock, Latency, staging
from sim.capacity_storage import Codec
from sim.capacity_workload import payloads


def test_agent_histories():
    sessions = [list(payloads(i, 10)) for i in range(6)]
    assert [resolve_identity(s[0]).source for s in sessions[:3]] == [
        "metadata",
        "codex_header",
        "sediment_header",
    ]
    for s in sessions:
        assert s[2]["status"] == "failure"
        assert s[2]["messages"] == s[3]["messages"]
        assert s[2]["litellm_call_id"] != s[3]["litellm_call_id"]
    assert sessions[1][4]["messages"] == sessions[1][3]["messages"]
    assert len(sessions[2][7]["messages"]) == 2
    assert sessions[2][0]["messages"][:-1] == sessions[3][0]["messages"][:-1]
    for branch in sessions[2:4]:
        assert branch[0]["end_user"] == sessions[1][0]["end_user"]
        assert branch[0]["startTime"] > sessions[1][0]["endTime"]
        assert branch[0]["messages"][:-1] == sessions[1][1]["messages"]
        assert branch[0]["messages"][2]["tool_calls"][0]["function"]["name"] == "read"
    assert sessions[5] == list(payloads(5, 10))
    assert sessions[5] != list(payloads(5, 10, 521))


def test_frame_boundaries():
    metrics = Counter()
    codec = Codec(metrics, 1)
    codec.append(b"a" * 150000, False)
    codec.append(b"b" * 150000, True)
    assert metrics["frames"] == 2


def benchmark(tmp_path, profile):
    output = tmp_path / "result.json"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "sim.capacity",
            "--profile",
            profile,
            "--output",
            str(output),
        ],
        check=True,
        timeout=300,
    )
    return json.loads(output.read_text())


@pytest.mark.parametrize(
    ("profile", "total"), [("pilot", 240000), ("enterprise", 2500000)]
)
def test_capacity_needs_opt_in(tmp_path, profile, total):
    result = benchmark(tmp_path, profile)
    assert result["status"] == "plan_only"
    options = result["profile"]
    assert len(result["projection"]["scenarios"]) == 2
    assert all(
        result["projection"][k] > 0 for k in ("disk_bytes", "memory_bytes", "seconds")
    )
    assert options["developers"] * options["sessions"] * options["calls"] == total


def test_smoke(tmp_path):
    data = benchmark(tmp_path, "smoke")
    assert (
        data["fixture_sha256"]
        == "b0c5ce609f892b0cfce1fcd1d2b67ac5e5df4a3280dd05bac1dbe85f7944a1b0"
    )
    assert data["status"] == "verified" and data["backup"]["verified"]
    assert data["receipts"] == dict(
        accepted=60, duplicate=6, refused=0, failed=0, missing=0
    )
    for phase in ("before", "probes", "operations"):
        assert all(result["status"] == "ok" for result in data[phase].values())
        assert data[phase]["export"]["training_rows"] == 1
        assert data[phase]["session"]["calls"] == 10
    for key, histogram in data["distribution"].items():
        assert sum(histogram.values()) == 60
        assert (
            sum(int(size) * n for size, n in histogram.items()) == data["logical"][key]
        )
    for key in ("warmup", "ingest", "verification", "codec"):
        assert data[key]["rss_peak_bytes"] >= data[key]["rss_start_bytes"] > 0
    for probe in data["probes"].values():
        assert 0 <= probe["overlap_s"] <= probe["seconds"]
        assert (probe["timing"] == "concurrent") == bool(probe["overlap_s"])
    assert data["probes"]["export"]["overlap_s"] > 0
    assert (
        data["operations"]["export"]["peak_staging_bytes"]
        >= data["operations"]["export"]["staging_bytes"]
        > 0
    )
    data["operations"]["report"]["status"] = "refused"
    data["before"]["export"]["training_rows"] = 0
    assert check_outcomes(data) == ["before.export", "operations.report"]
    assert data["growth"]["total"] > 0 and data["wal_bytes"] > 0
    assert data["zstd"]["session"]["bytes"] < data["zstd"]["call"]["bytes"]


@pytest.mark.skipif(
    os.environ.get("SEDIMENT_CAPACITY_REGRESSION") != "1",
    reason="opt-in PostgreSQL history",
)
def test_scoped_identity_ceiling(tmp_path):
    data = benchmark(tmp_path, "regression")
    assert data["total_calls"] == 50001 + 60
    assert data["before"]["export"]["training_rows"] == 1
    final = data["operations"]["export"]
    assert final["status"] == "ok" and final["training_rows"] == 1
    assert final["training_sha256"] == data["before"]["export"]["training_sha256"]
    assert final["rows"] < 500
    # The 50 additional full calls have no observations and precede the
    # Jaccard window. They cannot compete through Git notes.
    assert final["rows"] == data["before"]["export"]["rows"]
    final["training_sha256"] = "different"
    assert check_outcomes(data) == ["operations.export"]


def test_latency_state_and_precision():
    latency = Latency()
    for _ in range(10000):
        latency.add(0.031)
    assert len(latency.bins) == 1
    assert 0.031 <= latency.summary()["p99"] <= 0.03131


def test_overlap_excludes_idle_and_double_counting(monkeypatch):
    ticks = iter([1, 2, 3, 4, 6])
    monkeypatch.setattr("sim.capacity_metrics.time.perf_counter", lambda: next(ticks))
    clock = DeliveryClock()
    with clock.delivery():
        with clock.delivery():
            pass
    assert clock.sample()[1] == 3
    probes = {
        "idle": dict(start_s=2, finish_s=3, overlap_s=0),
        "after": dict(start_s=8, finish_s=10, overlap_s=0),
    }
    classify_overlap(probes, 1, 6)
    assert [p["timing"] for p in probes.values()] == ["idle", "after"]


def test_staging_peak_includes_earlier_cleanup(tmp_path):
    from sediment_export.derived_bundle import BundleLimits, BundleRecordStore

    metrics = {}
    with staging(tmp_path, metrics):
        for size in [10000, 100]:
            with BundleRecordStore(
                limits=BundleLimits(), temporary_parent=tmp_path, private=True
            ) as stage:
                (stage.directory / "test").write_bytes(b"x" * size)
    assert metrics["peak_staging_bytes"] >= 10000


def test_multiple_dpo_groups(tmp_path):
    data = benchmark(tmp_path, "groups")
    assert data["status"] == "verified"
    for key in ("before", "probes", "operations"):
        assert data[key]["export"]["completions"] == 32
        assert data[key]["export"]["training_rows"] == 16
        assert data[key]["export"]["projection_s"] > 0
