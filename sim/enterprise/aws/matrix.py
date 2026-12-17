# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cost lower bounds. No SDK and no implied authorization."""

from itertools import product
from .guard import PHASES, check, price, reservation


def forecast(prices, now, overhead, prior=0):
    rate = price(prices, now)
    check(all(type(v) is int and v >= 0 for v in (overhead, prior)), "invalid prior")
    slots = []

    def slot(phase, name, seconds, **details):
        slots.append(
            dict(
                phase=phase,
                name=name,
                seconds=seconds,
                cents=reservation(rate, seconds),
                **details,
            )
        )

    slot("smoke", "client loss", 2700)
    slot("smoke", "authenticated smoke", 2700)
    for workers in (1, 2, 4):
        slot("sustained", "short control", 3600, workers=workers)
    for workers, (hz, duration), repeat in product(
        (2, 4), ((87, 900), (174, 300)), (1, 2)
    ):
        slot(
            "sustained",
            "mixed",
            3600,
            workers=workers,
            hz=hz,
            duration=duration,
            repeat=repeat,
            calls=hz * duration,
        )
    for name in ("worker loss and replay", "large 30/s", "burst 870/s"):
        slot("sustained", name, 3600)
    slot("retention", "weekly", 14400, calls=240000)
    slot("retention", "restore and compare", 14400)
    slot("day", "eight hours", 9 * 3600, calls=2500000, duration=28800)
    # A failed setup is charged even if no measurement starts.
    slot("contingency", "failed attempt", 3600)
    totals = {
        phase: sum(s["cents"] for s in slots if s["phase"] == phase) for phase in PHASES
    }
    totals["smoke"] += overhead
    cleanup = max(1000, rate * 2)
    required = prior + sum(totals.values()) + cleanup
    blockers = [key for key in totals if totals[key] > PHASES[key]]
    if required > 10000:
        blockers.append("campaign")
    blockers.extend(
        ["day exceeds 500000 calls", "unimplemented fault and recovery controls"]
    )
    return dict(
        slots=slots,
        totals=totals,
        prior=prior,
        cleanup=cleanup,
        required=required,
        blockers=blockers,
        full_matrix_allowed=False,
    )


def reduced(prices, now, overhead):
    """Fresh-campaign sensitivity only. Simulate the real phase gates in order."""
    from .guard import REGION, reserve

    rate = price(prices, now)
    book = dict(
        account="0" * 12, campaign="a" * 16, active=None, runs={}, overhead=overhead
    )
    slots = []
    for index, (phase, name, seconds, hz, duration) in enumerate(
        (
            ("smoke", "drill", 2700, 0, 0),
            ("smoke", "smoke", 2700, 20, 10),
            ("sustained", "sustained", 3600, 87, 900),
            ("sustained", "double", 3600, 174, 300),
            ("retention", "retention", 14400, 5, 30),
        )
    ):
        plan = dict(
            account=book["account"],
            campaign=book["campaign"],
            Run=f"{index:016x}",
            region=REGION,
            phase=phase,
            seconds=seconds,
            prices=prices,
        )
        job = reserve(book, plan, now)
        slots.append(
            dict(
                phase=phase,
                name=name,
                seconds=seconds,
                workers=2 if hz else 0,
                hz=hz,
                duration=duration,
                cents=job["charge"],
            )
        )
        now += seconds + 900
        job.update(actual=job["charge"], settled=now)
        book["active"] = None
    totals = {
        phase: sum(s["cents"] for s in slots if s["phase"] == phase)
        for phase in ("smoke", "sustained", "retention")
    }
    totals["smoke"] += overhead
    cleanup = max(1000, rate * 2)
    failure = reservation(rate, 3600)
    required = sum(totals.values()) + failure + cleanup
    check(required <= 10000 and failure + cleanup <= 3000, "insufficient contingency")
    return dict(
        slots=slots,
        totals=totals,
        failure_allowance=failure,
        cleanup=cleanup,
        required=required,
        full_matrix_allowed=False,
        scope="offline only",
        retry_authorized=False,
    )
