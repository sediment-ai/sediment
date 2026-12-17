# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scheduled open-loop capture. Times are monotonic seconds relative to epoch."""

import math
import random
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from sim.reliability.cluster import require


def distribution(values):
    v = sorted(values)
    if not v:
        return {"n": 0}
    return dict(
        n=len(v),
        total=sum(v),
        mean=sum(v) / len(v),
        maximum=v[-1],
        **{f"p{p}": v[math.ceil(p * len(v) / 100) - 1] for p in (10, 50, 90, 95, 99)},
    )


def arrivals(a):
    rng = random.Random(a.seed)
    for i in range(a.duration * a.rate):
        t = i / a.rate
        yield t, i, False
        if rng.random() < a.retry:
            yield t, i, True


def schedule(a, send, epoch):
    events = []
    pending = deque()
    lock = Lock()
    running = peak = depth = 0

    def dispatch(index, due, retry):
        nonlocal running, peak
        with lock:
            pending.popleft()
            running += 1
            peak = max(peak, running)
        start = time.monotonic() - epoch
        result = send(index)
        end = time.monotonic() - epoch
        with lock:
            running -= 1
            events.append((due, index, retry, start, end, result))

    futures = deque()
    with ThreadPoolExecutor(min(a.writers, a.inflight)) as pool:
        for due, index, retry in arrivals(a):
            delay = epoch + due - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            futures = deque(f for f in futures if not done(f))
            with lock:
                if (
                    len(pending) + running >= a.inflight + a.queue
                    or len(pending) >= a.queue
                ):
                    events.append((due, index, retry, None, None, "drop"))
                    continue
                pending.append(due)
                depth = max(depth, len(pending))
            futures.append(pool.submit(dispatch, index, due, retry))
        for f in futures:
            f.result()
    return sorted(events), peak, depth


def done(future):
    if future.done():
        future.result()
        return True
    return False


def summarize(events, duration):
    started = [e for e in events if e[3] is not None]
    ack = [e for e in started if e[-1] in ("gateway_stored", "gateway_duplicate")]
    rates = dict(
        scheduled=len(events),
        started=sum(e[3] < duration for e in started),
        completed=sum(e[4] < duration for e in started),
        acknowledged=sum(e[4] < duration for e in ack),
        new=sum(e[4] < duration and e[-1] == "gateway_stored" for e in ack),
    )
    return dict(
        scheduled=len(events),
        retries=sum(e[2] for e in events),
        outcomes=Counter(e[-1] for e in events),
        per_s={k: v / duration for k, v in rates.items()},
        lag_ms=distribution((s - t) * 1000 for t, _, _, s, _, _ in started),
        response_ms=distribution((e[4] - e[3]) * 1000 for e in started),
        ack_ms=distribution((e[4] - e[0]) * 1000 for e in ack),
        drain_s=max([0] + [e[4] - duration for e in started]),
        pending_at_end=sum(e[4] >= duration for e in started),
    )


def validate(r):
    a = r["manifest"]
    n = a["duration"] * a["rate"]
    o = r["outcomes"]
    require(
        sum(o.values()) == r["scheduled"] == n + r["retries"], "arrival discrepancy"
    )
    require(
        r["ack_ms"]["n"] == o.get("gateway_stored", 0) + o.get("gateway_duplicate", 0),
        "receipt discrepancy",
    )
    replayed = r.get("outage", {}).get("pending", 0)
    require(
        r["verified"] == o.get("gateway_stored", 0) + replayed, "storage discrepancy"
    )
    attempts = r["scheduled"] - o.get("drop", 0)
    require(
        all(type(v) is int and v >= 0 for v in o.values())
        and attempts == r["response_ms"]["n"] == r["lag_ms"]["n"]
        and r["verified"] <= n
        and r["retries"] <= n
        and 0 <= r["pending_at_end"] <= attempts,
        "inconsistent samples",
    )
    if "bytes" in r:
        require(
            all(
                d["n"] == n
                and d["mean"] > 0
                and math.isclose(d["mean"] * n, d["total"])
                for d in r["bytes"].values()
            ),
            "payload discrepancy",
        )
    throughput = r["per_s"]
    require(
        throughput["scheduled"] == r["scheduled"] / a["duration"]
        and 0
        <= throughput["new"]
        <= throughput["acknowledged"]
        <= throughput["completed"]
        <= throughput["started"]
        <= throughput["scheduled"]
        and throughput["new"] <= o.get("gateway_stored", 0) / a["duration"]
        and throughput["started"] <= attempts / a["duration"]
        and throughput["acknowledged"] <= r["ack_ms"]["n"] / a["duration"]
        and o.get("gateway_stored", 0) - throughput["new"] * a["duration"]
        <= r["pending_at_end"] + 1e-6
        and abs(
            throughput["completed"] * a["duration"]
            + r["pending_at_end"]
            + o.get("drop", 0)
            - r["scheduled"]
        )
        < 1e-6,
        "rate discrepancy",
    )
    for name in ("ack_ms", "response_ms", "lag_ms"):
        d = r[name]
        if d["n"]:
            q = [d[k] for k in ("p10", "p50", "p90", "p95", "p99", "maximum")]
            require(
                all(math.isfinite(v) for v in q)
                and q == sorted(q)
                and q[0] >= 0
                and math.isclose(d["total"], d["mean"] * d["n"]),
                "invalid distribution",
            )
    if a["mode"] in ("reads", "mixed"):
        if not all(name in r for name in ("point", "summary", "report")):
            return False
        if (
            not r["report"]["overlapping_ack_ms"]["n"]
            or r["point"]["ms"]["p95"] >= 250
            or r["summary"]["ms"]["p95"] >= 100
        ):
            return False
        if a["mode"] == "mixed" and (
            "export" not in r or not r["export"]["overlapping_ack_ms"]["n"]
        ):
            return False
    return (
        r["verified"] == n
        and r["ack_ms"]["n"] == r["scheduled"]
        and r["ack_ms"]["p95"] < 250
        and r["ack_ms"]["p99"] < 1000
        and r["drain_s"] < 1
    )


def backlog(events, duration):
    """Outstanding admitted arrivals at evenly spaced boundaries."""
    for j in range(1, 21):
        at = duration * j / 20
        active = [
            (d, s) for d, _, _, s, t, _ in events if s is not None and d < at <= t
        ]
        queued = [d for d, s in active if s >= at]
        yield dict(
            at=at,
            pending=len(active),
            waiting=len(queued),
            oldest_s=at - min(queued, default=at),
        )
