# SPDX-License-Identifier: AGPL-3.0-or-later
"""Check a matched set of five-minute mixed trials and sender control."""

import json
import sys
from pathlib import Path
from statistics import median

from sim.reliability.cluster import require
from . import validate


def check_series(control, trials):
    require(len(trials) >= 3, "need three mixed trials")
    base = control["manifest"]
    n = base["rate"] * base["duration"]
    require(
        base["mode"] == "transport"
        and base["isolated"]
        and base["duration"] == 300
        and not base["retry"]
        and control["status"] == "INCONCLUSIVE"
        and not any(
            control.get(k) for k in ("error", "limit_exceeded", "monitor_failed")
        )
        and control["outcomes"] == {"transported": n}
        and control["scheduled"] == control["scheduler_lag_ms"]["n"] == n
        and control["per_s"]["completed"] >= 0.99 * base["rate"]
        and control["drain_s"] < 1,
        "invalid transport control",
    )
    seeds = set()
    digests = set()
    for trial in trials:
        seed = trial["manifest"]["seed"]
        require(
            trial["manifest"] == dict(base, mode="mixed", seed=seed)
            and all(
                trial[k] == control[k]
                for k in ("revision", "postgres", "schema", "settings")
            )
            and seed not in seeds
            and trial["sha256"] not in digests,
            "unmatched or duplicate trial",
        )
        seeds.add(seed)
        digests.add(trial["sha256"])
        if seed == base["seed"]:
            require(trial["sha256"] == control["sha256"], "different control payload")
        require(
            validate(trial) and trial["outcomes"] == {"gateway_stored": n},
            "failed mixed trial",
        )
        samples = trial["backlog"]
        first, last = samples[:10], samples[10:]
        require(
            samples[-1]["waiting"] == 0
            and median(s["pending"] for s in last)
            <= median(s["pending"] for s in first) + 1
            and median(s["waiting"] for s in last) == 0,
            "persistent backlog",
        )
    require(base["seed"] in seeds, "missing paired trial")
    return dict(
        offered=base["rate"],
        trials=len(trials),
        minimum_new_per_s=min(r["per_s"]["new"] for r in trials),
    )


if __name__ == "__main__":
    control, *trials = [json.loads(Path(p).read_text()) for p in sys.argv[1:]]
    print(json.dumps(check_series(control, trials)))
