# SPDX-License-Identifier: AGPL-3.0-or-later
"""Check live responses against main and both frozen performance fixtures."""

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from math import sqrt
from pathlib import Path
from statistics import NormalDist
from tempfile import TemporaryDirectory

import httpx

from contract_lock import _execute_case
from run_perf import (
    INGEST_TOKEN,
    OPERATOR_TOKEN,
    RETRIEVAL_TOKEN,
    ROOT,
    _api_env,
    _provision_roles,
    _stop_process,
    _wait_health,
)

PERF = ROOT / "perf"
TOKENS = {
    "operator": OPERATOR_TOKEN,
    "retrieval": RETRIEVAL_TOKEN,
    "ingest": INGEST_TOKEN,
}
ME_CASES = {
    f"v1_me:{route}__{role}"
    for route in ("primary", "ingest_role")
    for role in ("primary", "second_user")
}


def first_difference(expected, actual, path="response"):
    """Locate drift in synthetic data without printing response bodies."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(expected.keys() | actual.keys()):
            if key not in expected or key not in actual:
                return f"{path}.{key} missing from one response"
            if expected[key] != actual[key]:
                return first_difference(expected[key], actual[key], f"{path}.{key}")
    if isinstance(expected, list) and isinstance(actual, list):
        for i, (left, right) in enumerate(zip(expected, actual, strict=False)):
            if left != right:
                return first_difference(left, right, f"{path}[{i}]")
        return f"{path} length {len(expected)} vs {len(actual)}"
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return f"{path} {expected} vs {actual}"
    return path


def zero_success_interval(n, z):
    """Wilson bounds for the three fixed zero-attribution rows only."""
    scale = 1 + z * z / n
    center = z * z / (2 * n) / scale
    width = z * sqrt(z * z / (4 * n) / n) / scale
    return [max(0.0, center - width), center + width]


def check_control(case_id, frozen, live):
    """Require exactly the release changes between d63f4c7 and 26103b0."""
    expected = deepcopy(frozen)
    body = expected["body"]
    if case_id in ME_CASES:
        if body["version"] != "0.8.0":
            raise ValueError("unexpected original release")
        body["version"] = "1.2.0"
    elif case_id == "reports_model_outcomes:window_0__primary":
        report = body["report"]
        # Main removed these diagnostics in #480 and advanced the policy in #486.
        del report["signal_funnel"], report["stratification"]
        for row in report["rows"]:
            if row["provenance"]["policy_version"] != "4":
                raise ValueError("unexpected original policy")
            row["provenance"]["policy_version"] = "5"
            # NormalDist.inv_cdf differs between arm64 macOS and x86 Linux.
            # Authenticate the old bounds before using this host's exact z.
            n = row.get("completions")
            if n in (80, 81, 82) and row["attributed_inference_calls"] == 0:
                if row["attribution_rate_ci"] != zero_success_interval(
                    n, 1.9599639845400534
                ):
                    raise ValueError("unexpected historical Wilson bounds")
                row["attribution_rate_ci"] = zero_success_interval(
                    n, NormalDist().inv_cdf(0.975)
                )
    if expected != live:
        raise ValueError(
            f"{case_id}: control diverged at {first_difference(expected, live)}"
        )


@contextmanager
def server(tree, port, env):
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            tree / ".venv/bin/python",
            "-m",
            "uvicorn",
            "sediment_api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
        ],
        cwd=tree,
        env=env,
        start_new_session=True,
    )
    try:
        _wait_health(url)
        if proc.poll() is not None:
            raise RuntimeError("fixture server exited")
        yield url
    finally:
        _stop_process(proc)


def verify(control, candidate):
    cases = json.loads((PERF / "contract_snapshot.json").read_text())
    if len(cases) != 101:
        raise ValueError("incomplete contract")

    def check(item):
        cid, entry = item
        request = entry["request"]
        with httpx.Client(base_url=control, timeout=30) as client:
            original = _execute_case(client, request, TOKENS)
        check_control(cid, entry["response"], original)
        with httpx.Client(base_url=candidate, timeout=30) as client:
            actual = _execute_case(client, request, TOKENS)
        if original != actual:
            raise ValueError(
                f"{cid}: candidate differs at {first_difference(original, actual)}"
            )

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(check, cases.items()))
    print("101 live comparisons passed (96 unchanged, 5 with explicit main changes)")


def legacy(tree, runtime, directory):
    env = dict(
        os.environ,
        SEDIMENT_DATABASE_URL=runtime,
        SEDIMENT_ORG_ID="default",
        SEDIMENT_OPERATOR_TOKEN=OPERATOR_TOKEN,
        SEDIMENT_API_BEARER_TOKEN=INGEST_TOKEN,
        SEDIMENT_GITHUB_WEBHOOK_SECRET="local-performance-fixture-secret",
        PERF_CATALOG_PATH=str(directory / "catalog.json"),
        PERF_OPERATOR_TOKEN=OPERATOR_TOKEN,
        PERF_INGEST_TOKEN=INGEST_TOKEN,
    )
    with server(tree, 18125, env) as url:
        env["PERF_BASE_URL"] = url
        for script, args in (
            ("seed_api.py", ["--lock-history"]),
            ("contract_lock.py", []),
        ):
            subprocess.run(
                [sys.executable, PERF / "scripts" / script, *args],
                env=env,
                cwd=ROOT,
                check=True,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, default=ROOT)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--legacy", action="store_true")
    args = parser.parse_args()
    from sqlalchemy.engine import make_url

    url = make_url(args.database_url)
    if url.host != "127.0.0.1" or url.database not in {
        "sediment_perf",
        "sediment_legacy",
    }:
        parser.error("expected an isolated loopback fixture")
    runtime = _provision_roles(args.database_url)
    with TemporaryDirectory() as tmp:
        if args.legacy:
            if url.database != "sediment_legacy":
                parser.error("legacy needs its own empty sediment_legacy database")
            legacy(args.candidate, runtime, Path(tmp))
            return
        env = _api_env(runtime, json.loads((PERF / "manifest.json").read_text()))
        with (
            server(args.control, 18123, env) as control,
            server(args.candidate, 18124, env) as candidate,
        ):
            verify(control, candidate)


if __name__ == "__main__":
    main()
