# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail closed on incomplete trials and compare matched p99s in milliseconds."""

import argparse
import json
import math
from pathlib import Path


def _number(row, field):
    value = row[field]
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid {field}: {value!r}")
    return value


def _rows(summary, rates, candidate, duration, mixed_duration):
    if set(summary["endpoints"]) != set(rates["endpoints"]):
        raise ValueError("endpoint set differs from the benchmark manifest")
    dropped = _number(summary, "dropped_iterations")
    if candidate and dropped:
        raise ValueError(f"{dropped} dropped iterations")
    rows = {**summary["endpoints"], "ALL_TOGETHER": summary["all_together"]}
    for name, row in rows.items():
        mixed = name == "ALL_TOGETHER"
        expected = rates["all_together"] if mixed else rates["endpoints"][name]
        rate = _number(row, "rate_rps")
        if rate <= 0 or rate != expected["rate_rps"]:
            raise ValueError(f"{name}: unmatched arrival rate")
        count = _number(row, "reqs")
        errors = _number(row, "err_rate")
        rejected = _number(row, "s503")
        if not count or errors >= 1:
            raise ValueError(f"{name}: no successful requests")
        if candidate and (
            errors or rejected or count < rate * (mixed_duration if mixed else duration)
        ):
            raise ValueError(f"{name}: incomplete or erroneous trial")
        p50, p95, p99 = (
            _number(row, field) for field in ("p50_ms", "p95_ms", "p99_ms")
        )
        if not 0 < p50 <= p95 <= p99:
            raise ValueError(f"{name}: invalid percentiles")
    return rows


def compare(control, candidate, rates, duration=8, mixed_duration=15):
    if len(control) != 2 or len(candidate) != 2:
        raise ValueError("two runs per revision are required")
    runs = [
        _rows(run, rates, i >= 2, duration, mixed_duration)
        for i, run in enumerate([*control, *candidate])
    ]
    failures = []
    for name in runs[0]:
        a, b, x, y = (run[name]["p99_ms"] for run in runs)
        noise = abs(a - b)
        base = max(a, b)
        margin = max(noise, base * 0.05, 1.0)
        limit = base + margin
        print(
            f"{name} p99 ms: control {a:.3f}/{b:.3f}, candidate {x:.3f}/{y:.3f}, gap {noise:.3f}, margin {margin:.3f}"
        )
        if max(x, y) > limit:
            failures.append(f"{name}: {max(x, y):.3f} ms exceeds {limit:.3f} ms")
    if failures:
        raise ValueError("\n".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", nargs=2, type=Path, required=True)
    parser.add_argument("--candidate", nargs=2, type=Path, required=True)
    args = parser.parse_args()
    compare(
        [json.loads(path.read_text()) for path in args.control],
        [json.loads(path.read_text()) for path in args.candidate],
        json.loads(Path(__file__).with_name("baseline.json").read_text()),
    )
