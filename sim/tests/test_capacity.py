# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public workload contract for scoped reads and storage experiments."""

import json
import os
import subprocess
import sys
from collections import Counter, defaultdict

import pytest
from sediment_capture import resolve_identity
from sim.capacity_storage import codec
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
    assert sessions[5] == list(payloads(5, 10))
    assert sessions[5] != list(payloads(5, 10, 521))


def test_frame_boundaries():
    metrics = defaultdict(Counter)
    codec([b"a" * 150000, b"b" * 150000], metrics, "blocks", 1)
    assert metrics["blocks"]["frames"] == 2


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
    assert options["developers"] * options["sessions"] * options["calls"] == total


def test_smoke(tmp_path):
    data = benchmark(tmp_path, "smoke")
    assert (
        data["fixture_sha256"]
        == "92ffdb63ab4555ff55940013d3a6875136ff58b44021604c258f5f2b9dad8b24"
    )
    assert data["status"] == "verified" and data["backup"]["verified"]
    assert data["receipts"] == dict(
        accepted=60, duplicate=6, refused=0, failed=0, missing=0
    )
    for phase in ("before", "concurrent", "operations"):
        assert all(result["status"] == "ok" for result in data[phase].values())
        assert data[phase]["export"]["training_rows"] == 1
        assert data[phase]["session"]["calls"] == 10
    for key, histogram in data["distribution"].items():
        assert sum(histogram.values()) == 60
        assert (
            sum(int(size) * n for size, n in histogram.items()) == data["logical"][key]
        )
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
    assert data["operations"]["export"]["status"] == "refused"
    assert (
        data["operations"]["export"]["reason"]
        == "Inference call identity population exceeds 50000"
    )
