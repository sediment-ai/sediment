#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extract p50/p95/p99 and error rates from a k6 JSON summary."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _metric_map(metric: dict | None) -> dict[str, float]:
    if not metric:
        return {}
    if "values" in metric and isinstance(metric["values"], dict):
        return {str(k): float(v) for k, v in metric["values"].items()}
    out: dict[str, float] = {}
    for key, value in metric.items():
        if isinstance(value, (int, float)):
            out[str(key)] = float(value)
    return out


def _pct(values: dict[str, float], *names: str) -> float | None:
    for name in names:
        if name in values:
            return values[name]
    return None


def _error_rate(metric: dict | None) -> float | None:
    if not metric:
        return None
    values = _metric_map(metric)
    if "rate" in values:
        return values["rate"]
    # Rate metrics in summary-export use value/passes/fails.
    if "value" in metric and isinstance(metric["value"], (int, float)):
        return float(metric["value"])
    passes = metric.get("passes")
    fails = metric.get("fails")
    if isinstance(passes, int) and isinstance(fails, int) and passes + fails:
        return fails / (passes + fails)
    return None


def summarize(path: Path) -> dict[str, object]:
    data = json.loads(path.read_text())
    metrics = data.get("metrics") or data
    endpoints = [
        "health",
        "me",
        "facts",
        "facts_session",
        "session_dossier",
        "commit",
        "ci_outcome",
        "ci_failures",
        "evidence",
        "gateway_redelivery",
    ]
    rows = {}
    for name in endpoints:
        lat = _metric_map(metrics.get(f"latency_{name}"))
        rows[name] = {
            "p50_ms": _pct(lat, "med", "p(50)", "p50"),
            "p95_ms": _pct(lat, "p(95)", "p95"),
            "p99_ms": _pct(lat, "p(99)", "p99"),
            "max_ms": _pct(lat, "max"),
            "error_rate": _error_rate(metrics.get(f"errors_{name}")),
            "count": _pct(lat, "count"),
        }
    http = _metric_map(metrics.get("http_req_duration"))
    combined = {
        "p50_ms": _pct(http, "med", "p(50)", "p50"),
        "p95_ms": _pct(http, "p(95)", "p95"),
        "p99_ms": _pct(http, "p(99)", "p99"),
        "error_rate": _error_rate(metrics.get("errors_combined")),
        "http_req_failed": _error_rate(metrics.get("http_req_failed")),
    }
    return {"endpoints": rows, "combined": combined}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary_json")
    parser.add_argument("--out", help="Write normalized JSON here")
    args = parser.parse_args()
    result = summarize(Path(args.summary_json))
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.out:
        Path(args.out).write_text(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
