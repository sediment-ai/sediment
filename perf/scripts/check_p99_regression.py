#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail CI when hot-endpoint p99 regresses beyond the measured noise floor."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _load(path: Path) -> dict[str, object]:
    return json.loads(path.read_text())


def _p99(payload: dict[str, object], endpoint: str | None) -> float:
    if endpoint is None:
        combined = payload["combined"]
        assert isinstance(combined, dict)
        return float(combined["p99_ms"])
    endpoints = payload["endpoints"]
    assert isinstance(endpoints, dict)
    row = endpoints[endpoint]
    assert isinstance(row, dict)
    return float(row["p99_ms"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--current-a", type=Path, required=True)
    parser.add_argument("--current-b", type=Path, required=True)
    parser.add_argument("--noise-floor", type=Path, required=True)
    parser.add_argument(
        "--margin-factor",
        type=float,
        default=1.0,
        help="Multiply per-endpoint noise by this factor (default 1.0).",
    )
    args = parser.parse_args()

    baseline = _load(args.baseline)
    run_a = _load(args.current_a)
    run_b = _load(args.current_b)
    noise = _load(args.noise_floor)
    per_noise = noise.get("per_endpoint_p99_delta_ms")
    assert isinstance(per_noise, dict)
    max_noise = float(noise["max_p99_delta_ms"]) * args.margin_factor

    failures = 0
    endpoints = sorted((baseline["endpoints"] or {}).keys())  # type: ignore[union-attr]
    for endpoint in endpoints:
        base = _p99(baseline, str(endpoint))
        # Use the worse of the two current runs so a lucky single sample cannot pass.
        current = max(_p99(run_a, str(endpoint)), _p99(run_b, str(endpoint)))
        allowed = float(per_noise.get(str(endpoint), max_noise)) * args.margin_factor
        # Absolute floor: never fail on sub-millisecond jitter for tiny endpoints.
        allowed = max(allowed, 5.0)
        delta = current - base
        if delta > allowed:
            print(
                f"REGRESS {endpoint}: p99 {current:.2f}ms exceeds baseline "
                f"{base:.2f}ms by {delta:.2f}ms (allowed {allowed:.2f}ms)",
                file=sys.stderr,
            )
            failures += 1
        else:
            print(
                f"ok {endpoint}: p99 {current:.2f}ms (baseline {base:.2f}ms, "
                f"delta {delta:+.2f}ms, allowed {allowed:.2f}ms)"
            )

    base_c = _p99(baseline, None)
    cur_c = max(_p99(run_a, None), _p99(run_b, None))
    allowed_c = max(max_noise, 5.0)
    delta_c = cur_c - base_c
    if delta_c > allowed_c:
        print(
            f"REGRESS combined: p99 {cur_c:.2f}ms exceeds baseline {base_c:.2f}ms "
            f"by {delta_c:.2f}ms (allowed {allowed_c:.2f}ms)",
            file=sys.stderr,
        )
        failures += 1
    else:
        print(
            f"ok combined: p99 {cur_c:.2f}ms (baseline {base_c:.2f}ms, "
            f"delta {delta_c:+.2f}ms, allowed {allowed_c:.2f}ms)"
        )

    for label, payload in (("a", run_a), ("b", run_b)):
        combined = payload["combined"]
        assert isinstance(combined, dict)
        err = float(combined.get("error_rate") or 0.0)
        if err > 0.01:
            print(f"REGRESS errors_combined run_{label}: {err}", file=sys.stderr)
            failures += 1

    if failures:
        print(f"{failures} p99 regression check(s) failed", file=sys.stderr)
        return 1
    print("p99 regression check ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
