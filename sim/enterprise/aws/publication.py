# SPDX-License-Identifier: AGPL-3.0-or-later
"""An exclusive allocation of the existing campaign. No provider access."""

import hashlib
import json
import math
import re

from .guard import check, price, reservation, PUBLICATION

# Order is also the dependency chain. The last two allowances cannot launch.
SLOTS = {
    "drill": ("smoke", 2700),
    "smoke": ("smoke", 3600),
    "qualification": ("sustained", 3600),
    "day": ("day", 42300),
    "recovery": ("retention", 3600),
    "failure": ("contingency", 3600),
}


def forecast(prices, now, overhead, history=()):
    rate = price(prices, now)
    check(type(overhead) is int and overhead >= 0, "invalid overhead")
    totals = dict.fromkeys(PUBLICATION, 0)
    totals["smoke"] = overhead
    completed = set()
    slots = []
    for job in history:
        totals[job["phase"]] += job["charge"]
        if job.get("reviewed"):
            completed.add(job["workload"])
    for name, (phase, seconds) in SLOTS.items():
        if name in completed:
            continue
        cost = reservation(rate, seconds)
        slots.append(dict(name=name, phase=phase, seconds=seconds, cents=cost))
        totals[phase] += cost
    cleanup = max(1000, 2 * rate)
    required = sum(totals.values()) + cleanup
    blockers = [k for k, v in totals.items() if v > PUBLICATION[k]]
    if required > 10000:
        blockers.append("campaign")
    if now + sum(row["seconds"] + 900 for row in slots) > prices["as_of"] + 7 * 86400:
        blockers.append("quote horizon")
    return dict(
        totals=totals,
        slots=slots,
        required=required,
        cleanup=cleanup,
        blockers=blockers,
        fits=not blockers,
        authorized=False,
    )


def sizing(result):
    n = 78300
    check(result["verified"] == n, "qualification denominator")
    ratios = {}
    for key in ("database", "total", "wal"):
        delta = result["after"][key] - result["before"][key]
        check(type(delta) is int and delta > 0, "missing storage growth")
        ratios[key] = math.ceil(delta * 2500000 / n)
    seconds = result["verification_s"]
    check(
        type(seconds) in (int, float)
        and math.isfinite(seconds)
        and seconds > 0
        and type(result["wire_bytes"]) is int
        and result["wire_bytes"] > 0,
        "missing timing or bytes",
    )
    ratios.update(
        verification_s=math.ceil(seconds * 2500000 / n * 1.5),
        wire_bytes=math.ceil(result["wire_bytes"] * 2500000 / n),
    )
    return ratios


def fits_day(model):
    gib = 1024**3
    # Charge the entire generated WAL even though PostgreSQL may recycle it.
    return (
        all(
            type(model[k]) is int and model[k] > 0
            for k in ("database", "total", "wal", "verification_s", "wire_bytes")
        )
        and 1.5 * (max(model["database"], model["total"]) + model["wal"]) <= 384 * gib
        and model["verification_s"] <= 10500
        and model["wire_bytes"] <= 200 * gib
    )


def admission(book, plan, now):
    name = "drill" if plan["drill"] else plan["workload"]
    check(
        name in ("drill", "smoke", "qualification", "day")
        and plan["drill"] == (name == "drill")
        and (plan["phase"], plan["seconds"]) == SLOTS[name]
        and plan["pools"] == [2, 3, 2]
        and (plan["Profile"], plan["Scratch"])
        == (("smoke", 32) if name == "drill" else ("campaign", 512)),
        "publication shape",
    )
    history = list(book["runs"].values())
    report = forecast(plan["prices"], now, book["overhead"], history)
    check(report["fits"], "publication budget or quote horizon")
    check(report["slots"][0]["name"] == name, "missing predecessor or repeated trial")
    check(
        all(
            j["revision"] == plan["revision"]
            and j.get("reviewed") is True
            and j.get("settled")
            and len(j.get("audits", [])) == 2
            and j["audits"][1] - j["audits"][0] >= 60
            and j.get("stack")
            and (
                j.get("receipt")
                if j["workload"] == "drill"
                else re.fullmatch("[a-f0-9]{64}", j.get("evidence", ""))
            )
            for j in history
        ),
        "unreviewed history",
    )
    if name != "drill":
        check(
            book.get("drill_passed") is True
            and any(j["workload"] == "drill" for j in history),
            "missing drill",
        )
    if name in ("qualification", "day"):
        check(
            any(
                j["workload"] == "smoke" and j.get("compatibility") is True
                for j in history
            ),
            "missing compatibility",
        )
    if name == "day":
        check(
            any(
                j["workload"] == "qualification" and fits_day(j["model"])
                for j in history
            ),
            "day sizing",
        )
        check(plan.get("capacity_reviewed") is True, "capacity review")
    return name


def evidence(record):
    check(
        record["status"] == "PASS" and record["environment"] == "private-rds",
        "unverified evidence",
    )
    return hashlib.sha256(
        (json.dumps(record, allow_nan=False, sort_keys=True) + "\n").encode()
    ).hexdigest()


def review(job, plan):
    # Settlement without a positive review still charges the failed attempt.
    if job.get("drill") or not plan.get("independent_review"):
        return
    check(
        plan["independent_review"] is True
        and job.get("stack")
        and job.get("evidence")
        and plan["evidence_sha256"] == job["evidence"]
        and plan["revision"] == job["revision"],
        "unbound evidence",
    )
    if job["workload"] == "smoke":
        check(plan.get("compatibility") is True, "missing compatibility review")
        job["compatibility"] = True
    job["reviewed"] = True
