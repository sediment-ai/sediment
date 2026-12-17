# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scheduled open-loop capture. Times are monotonic seconds relative to epoch."""

import math
import random
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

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
    rng = random.Random(f"retry/{a.seed}")
    for i in range(a.duration * a.rate):
        t = i / a.rate
        yield t, i, False
        if rng.random() < a.retry:
            yield t, i, True


def schedule(a, send, epoch, cancel=None, stream=None):
    cancel = cancel or Event()
    events = [] if stream is None else stream
    pending = deque()
    lock = Lock()
    running = peak = depth = 0

    def dispatch(index, due, retry):
        nonlocal running, peak
        with lock:
            pending.popleft()
            running += 1
            peak = max(peak, running)
        if cancel.is_set():
            if stream is not None:
                with lock:
                    running -= 1
                    events.append((due, index, retry, None, None, "cancelled"))
            return
        start = time.monotonic() - epoch
        result = send(index)
        end = time.monotonic() - epoch
        with lock:
            running -= 1
            events.append((due, index, retry, start, end, result))

    futures = deque()
    with ThreadPoolExecutor(min(a.writers, a.inflight)) as pool:
        for due, index, retry in arrivals(a) if stream is None else stream.arrivals():
            delay = epoch + due - time.monotonic()
            if cancel.wait(max(0, delay)):
                break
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
    return (sorted(events) if stream is None else stream), peak, depth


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
    if any(r.get(flag) for flag in ("limit_exceeded", "monitor_failed", "error")):
        return False
    a = r["manifest"]
    n = a["duration"] * a["rate"]
    o = r["outcomes"]
    if "version" in r:
        require(r["version"] in (1, 2) and r["calls"] == n, "wrong workload")
        for k in ("before", "after"):
            d = r[k]
            require(
                all(
                    type(d[field]) is int and d[field] >= 0
                    for field in (
                        "heap_and_forks",
                        "indexes",
                        "toast_with_indexes",
                        "wal",
                    )
                )
                and d["total"]
                == d["heap_and_forks"] + d["indexes"] + d["toast_with_indexes"],
                "invalid storage sample",
            )
        require(
            r["peak_tree_bytes"] <= r["limits"]["tree_bytes"]
            and r["peak_tree_rss"] <= r["limits"]["rss_bytes"],
            "resource limit",
        )
        if a.get("recovery"):
            require(
                r.get("reverified") == r["verified"]
                and r.get("backup", {}).get("verified") is True
                and r["backup"]["bytes"] > 0,
                "unverified recovery",
            )
        if a.get("interrupt") or a.get("kill_worker"):
            fault = r["outage"]
            require(
                fault["pending"]
                == sum(fault["receipts"].values())
                == o.get("retryable_http", 0) + o.get("transport_failure", 0),
                "replay discrepancy",
            )
        if a.get("kill_worker"):
            require(
                fault["remaining"] == 0
                and 0
                < fault["committed_before_replay"]
                == fault["receipts"].get("gateway_duplicate", 0),
                "ambiguous commit",
            )
        if r.get("backlog"):
            require(
                r["backlog"][-1]["pending"] == r["pending_at_end"],
                "backlog discrepancy",
            )
        if r["version"] == 2:
            require(
                r["window_end_s"] >= a["duration"] and len(r["samples"]) == 19,
                "incomplete measurement",
            )
            require(
                len(r["backlog"]) == 20 and r["scheduled"] == r["planned_attempts"],
                "incomplete schedule",
            )
            require(
                r["peak_active"] <= min(a["writers"], a["inflight"])
                and r["peak_queue"] <= a["queue"],
                "concurrency discrepancy",
            )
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
    if a.get("cohort"):
        window = r["window_ack_ms"]
        require(
            window["n"] == r["ack_ms"]["n"] - r["pending_at_end"], "window receipts"
        )
        if not window["n"] or not (
            0 <= window["p95"] < 250
            and window["p95"] <= window["p99"] < 1000
            and r["ack_ms"]["maximum"] < 1000
        ):
            return False
    if "workers" in a:
        check_workers(r)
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
        for name in (
            "point",
            "summary",
            "session",
            "report",
            "inventory",
            "context",
            "dossier",
        ):
            if name not in r or not r[name]["ms"]["n"]:
                return False
            require(
                0 <= r[name]["overlapping_ack_ms"]["n"] <= r["verified"],
                "invalid overlap",
            )
        if (
            not r["report"]["overlapping_ack_ms"]["n"]
            or r["point"]["ms"]["p95"] >= 250
            or r["summary"]["ms"]["p95"] >= 100
        ):
            return False
        if a["mode"] == "mixed":
            if "workers" in a and (
                not r["point"]["overlapping_ack_ms"]["n"]
                or not r["session"]["overlapping_ack_ms"]["n"]
                or all(b["waiting"] for b in r["backlog"][-5:])
            ):
                return False
            if "export" not in r or not r["export"]["overlapping_ack_ms"]["n"]:
                return False
            selected = a["weekly"] * a["turns"] if a["weeks"] else 10
            require(
                r["selected"] == selected and r.get("release_cycles") == 1,
                "missing cohort or release",
            )
            require(
                r["training"]["dpo"]["rows"] == 1
                and r["training"]["sft"]["rows"] == int(not a["weeks"]),
                "training row mismatch",
            )
            if r["version"] == 2:
                require(
                    r.get("visibility_checked") and r["training"] == r["reopened"],
                    "unverified training",
                )

    return (
        r.get("status", "PASS") == "PASS"
        and r["verified"] == n
        and r["ack_ms"]["n"] == r["scheduled"]
        and r["ack_ms"]["p95"] < 250
        and r["ack_ms"]["p99"] < 1000
        and 0 <= r["drain_s"] < 1
        and throughput["new"] >= 0.99 * a["rate"]
        and throughput["completed"] >= 0.99 * throughput["scheduled"]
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


def check_workers(r):
    a = r["manifest"]
    if a["mode"] in ("transport", "driver"):
        return
    rows = r["workers"]
    ceiling = (a["pool_size"] + a["overflow"]) * (
        2 if r.get("environment") == "private-rds" else 1
    )
    if "samples" in r:
        samples = [
            r["idle"],
            r["before"],
            *(s for _, s in r["samples"]),
            r["window_end"],
            r["after"],
            r["vacuum"],
        ]
        require(
            max(s["api_connections"] for s in samples) == r["api_peak"]
            and all(
                sum(s["clients"].get(pid, 0) for pid in rows) == s["api_connections"]
                for s in samples
            ),
            "unattributed API connections",
        )
        require(
            set(r["after"]["clients"]).intersection(rows)
            == rows.keys() - set(r["killed"]),
            "unexpected live workers",
        )
    require(
        0 < r["api_peak"] <= a["workers"] * ceiling,
        "API connection budget",
    )
    require(
        r["dispatched"]
        == r["scheduled"] - r["outcomes"].get("drop", 0)
        == r["ack_ms"]["n"] + r["refused"] + r.get("transport_failures", 0),
        "dispatch ledger",
    )
    require(
        len(rows) == a["workers"] + int(a["kill_worker"])
        and all(
            0 < row["connections"] <= ceiling
            and row["responses"]
            and row["checkout_ms"]["n"]
            and row["cpu_s"] > 0
            and row["rss"] > 0
            for row in rows.values()
        ),
        "worker participation",
    )
    require(
        len(r["killed"]) == int(a["kill_worker"]) and set(r["killed"]) <= rows.keys(),
        "worker loss",
    )
    require(
        sum(w["responses"] for w in rows.values())
        == r["ack_ms"]["n"] + r.get("outage", {}).get("pending", 0) + len(r["killed"]),
        "worker receipt ledger",
    )
