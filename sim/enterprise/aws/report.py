# SPDX-License-Identifier: AGPL-3.0-or-later
"""Export only named numeric aggregates and validated public labels."""

import json
import re
import sys


def numbers(row, keys):
    return {k: row[k] for k in keys.split() if type(row.get(k)) in (int, float)}


def public(report):
    out = numbers(
        report,
        "scheduled verified dispatched refused transport_failures retries drain_s api_peak pending_at_end peak_queue calls planned_attempts owners_generated sessions_used last_due_s verification_s measurement_s wire_bytes peak_tree_bytes peak_tree_rss peak_active overlapping_retries retry_owners checkout_peak api_peak_sampled",
    )
    for name, pattern in dict(
        status="PASS|FAIL|INCONCLUSIVE|UNTESTED",
        revision="[a-f0-9]{40}",
        schedule_sha256="[a-f0-9]{64}",
        sha256="[a-f0-9]{64}",
    ).items():
        if re.fullmatch(pattern, report.get(name, "")):
            out[name] = report[name]
    for name, keys in dict(
        manifest="workers pool_size overflow seed duration writers sessions rate turns size inflight queue retry weekly weeks engineers daily read_ms export_ms",
        worker_share="minimum maximum skew",
        scheduler_lag_ms="n p50 p95 p99 maximum",
        lag_ms="n p50 p95 p99 maximum",
        response_ms="n p50 p95 p99 maximum",
        window_ack_ms="n p50 p95 p99 maximum",
        ack_ms="n p50 p95 p99 maximum",
        per_s="scheduled started completed acknowledged new",
        outcomes="gateway_duplicate gateway_stored drop cancelled retryable_http transport_failure",
    ).items():
        out[name] = numbers(report.get(name, {}), keys)
    for key in ("cohort", "mode"):
        value = report.get("manifest", {}).get(key)
        if value in ("day", "qualification", "scaled", "mixed", "capture", "reads"):
            out["manifest"][key] = value
    if type(report.get("manifest", {}).get("isolated")) is bool:
        out["manifest"]["isolated"] = report["manifest"]["isolated"]
    out["environment"] = (
        "private-rds" if report.get("environment") == "private-rds" else "local"
    )
    out["absent"] = [
        label
        for label in (
            "RDS process RSS",
            "RDS process CPU",
            "manual vacuum",
            "API retrieval latency",
        )
        if label in report.get("absent", [])
    ]
    for name in (
        "point",
        "session",
        "report",
        "export",
        "inventory",
        "summary",
        "context",
        "dossier",
    ):
        out[name] = {
            key: numbers(report.get(name, {}).get(key, {}), "n p50 p95 p99 maximum")
            for key in ("ms", "overlapping_ack_ms")
        }
    out["background"] = {
        key: numbers(
            report.get("background", {}).get(key, {}),
            "scheduled attempted completed missed",
        )
        for key in ("reads", "exports")
    }
    out["sft_control"] = numbers(report.get("sft_control", {}), "rows")
    for name in ("training", "reopened"):
        out[name] = {
            key: numbers(report.get(name, {}).get(key, {}), "rows")
            for key in ("sft", "dpo")
        }
    out["backlog"] = [
        numbers(row, "pending waiting") for row in report.get("backlog", [])
    ]
    out["workers"] = [
        dict(
            numbers(row, "connections responses cpu_s rss checkout_peak"),
            checkout_ms=numbers(row.get("checkout_ms", {}), "n p50 p95 p99 maximum"),
        )
        for row in report.get("workers", {}).values()
    ]
    for name in ("before", "after"):
        sample = report.get(name, {})
        out[name] = numbers(
            sample,
            "wal heap_and_forks indexes total toast_with_indexes database connections api_connections other_connections",
        )
        for host in ("driver", "coordinator", "api", "pg"):
            out[name][host] = numbers(sample.get(host, {}), "rss cpu_s") or None
    return out


if __name__ == "__main__":
    print(json.dumps(public(json.load(sys.stdin)), sort_keys=True, allow_nan=False))
