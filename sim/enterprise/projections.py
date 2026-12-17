# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scale one reconciled run by call count, without scaling CPU or latency."""

import argparse
import json
import math
from pathlib import Path

from . import validate
from sim.reliability.cluster import require


def project(r, hours=8, days=22, burst=10, wal_hours=1):
    require(
        0 < hours <= 24
        and 0 < days <= 30
        and math.isfinite(burst)
        and burst >= 1
        and math.isfinite(wal_hours)
        and wal_hours >= 0,
        "invalid planning assumptions",
    )
    require(
        r.get("version") in (1, 2) and r.get("status") == "PASS" and validate(r),
        "need a passing reference",
    )
    n = r["verified"]
    units = {
        key: (r["after"][key] - r["before"][key]) / n
        for key in ("total", "indexes", "wal", "toast_with_indexes")
    }
    require(
        units["total"] > 0 and units["wal"] > 0 and min(units.values()) >= 0,
        "invalid growth",
    )
    units.update({key: v["total"] / n for key, v in r["bytes"].items()})
    if "backup" in r:
        units["archive_with_seed"] = r["backup"]["bytes"] / n
    for usage, daily, turns in [
        ("light", 5, 20),
        ("standard", 10, 50),
        ("heavy", 20, 100),
    ]:
        for engineers in (100, 500, 1000, 2500, 5000, 10000):
            calls = engineers * daily * turns
            rate = calls / (hours * 3600)
            yield dict(
                status="PROJECTED",
                usage=usage,
                engineers=engineers,
                calls=calls,
                average_s=rate,
                burst_s=burst * rate,
                daily_bytes={k: round(v * calls) for k, v in units.items()},
                retained_bytes={
                    length: round(units["total"] * calls * days * length / 30)
                    for length in (30, 90, 365)
                },
                wal_window_bytes=round(units["wal"] * rate * 3600 * wal_hours),
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("result", type=Path)
    parser.add_argument("--hours", type=float, default=8)
    parser.add_argument("--days", type=float, default=22)
    parser.add_argument("--burst", type=float, default=10)
    parser.add_argument("--wal-hours", type=float, default=1)
    args = parser.parse_args()
    reference = json.loads(args.result.read_text())
    print(
        json.dumps(
            dict(
                source=args.result.name,
                hours=args.hours,
                days=args.days,
                burst=args.burst,
                wal_hours=args.wal_hours,
                rows=list(
                    project(
                        reference, args.hours, args.days, args.burst, args.wal_hours
                    )
                ),
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
