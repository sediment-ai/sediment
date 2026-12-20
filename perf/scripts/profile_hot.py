#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Trace wall time for hot endpoints with coarse stage timers."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from catalog_io import catalog_path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _timed_get(url: str, token: str | None) -> tuple[int, float, int]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read()
            elapsed = (time.perf_counter() - start) * 1000
            return resp.status, elapsed, len(body)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        elapsed = (time.perf_counter() - start) * 1000
        return exc.code, elapsed, len(body)


def _pct(samples: list[float], p: float) -> float:
    if not samples:
        return float("nan")
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, round((p / 100) * (len(ordered) - 1))))
    return ordered[idx]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default=os.environ.get("PERF_BASE_URL", "http://127.0.0.1:18000")
    )
    parser.add_argument(
        "--operator-token",
        default=os.environ.get("PERF_OPERATOR_TOKEN")
        or os.environ.get("SEDIMENT_OPERATOR_TOKEN", ""),
    )
    parser.add_argument("--iterations", type=int, default=40)
    parser.add_argument("--out", default=str(ROOT / "results" / "profile.json"))
    args = parser.parse_args()
    catalog = json.loads(catalog_path().read_text())
    sid = (catalog.get("path_sessions") or catalog["sessions"])[0]
    if "/" in sid:
        raise SystemExit("path session ids must not contain '/'")
    sid_path = urllib.parse.quote(sid, safe="")
    sha = catalog["commit_shas"][0]
    run = catalog["ci_runs"][0]
    primary = catalog["primary_repo"]
    paths = {
        "health": "/health",
        "me": "/v1/me",
        "facts": "/v1/facts",
        "facts_session": f"/v1/facts/session/{sid_path}",
        "session_dossier": f"/query/session/{sid_path}",
        "commit": (
            f"/query/commit/{sha}?"
            + urllib.parse.urlencode(
                {
                    "repository_provider": primary["repository_provider"],
                    "repository_host": primary["repository_host"],
                    "repository_id": run["repository_id"],
                }
            )
        ),
        "ci_outcome": (
            "/query/ci/outcome?"
            + urllib.parse.urlencode(
                {
                    "provider": run["provider"],
                    "run_id": run["run_id"],
                    "run_attempt": "1",
                    "repository_provider": run["repository_provider"],
                    "repository_host": run["repository_host"],
                    "repository_id": run["repository_id"],
                }
            )
        ),
        "ci_failures": (
            "/query/ci/failures?"
            + urllib.parse.urlencode(
                {
                    "captured_after": "2020-01-01T00:00:00+00:00",
                    "captured_before": "2030-01-01T00:00:00+00:00",
                    "repository_provider": primary["repository_provider"],
                    "repository_host": primary["repository_host"],
                    "repository_id": primary["repository_id"],
                    "result": "failed",
                    "limit": "20",
                }
            )
        ),
        "evidence": f"/query/evidence?session_id={urllib.parse.quote(sid)}",
    }
    report: dict[str, object] = {}
    for name, path in paths.items():
        samples: list[float] = []
        statuses: list[int] = []
        sizes: list[int] = []
        # Warm once
        _timed_get(
            args.base_url.rstrip("/") + path,
            None if name == "health" else args.operator_token,
        )
        for _ in range(args.iterations):
            status, ms, size = _timed_get(
                args.base_url.rstrip("/") + path,
                None if name == "health" else args.operator_token,
            )
            samples.append(ms)
            statuses.append(status)
            sizes.append(size)
        report[name] = {
            "p50_ms": round(_pct(samples, 50), 3),
            "p95_ms": round(_pct(samples, 95), 3),
            "p99_ms": round(_pct(samples, 99), 3),
            "mean_ms": round(statistics.fmean(samples), 3),
            "status_counts": {str(s): statuses.count(s) for s in sorted(set(statuses))},
            "median_bytes": sorted(sizes)[len(sizes) // 2],
        }
        print(
            f"{name:16s} p50={report[name]['p50_ms']:8.2f} "
            f"p95={report[name]['p95_ms']:8.2f} p99={report[name]['p99_ms']:8.2f} "
            f"bytes~{report[name]['median_bytes']}"
        )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
