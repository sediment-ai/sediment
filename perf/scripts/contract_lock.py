#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Snapshot and verify HTTP contracts for hot Sediment API paths.

Record once with --record. Later runs compare status, selected headers, and
body bytes. Never re-record after optimizations begin.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
CONTRACTS = ROOT / "contracts"
LOCK_PATH = CONTRACTS / "hot_endpoints.lock.json"

TRACKED_HEADERS = ("content-type", "cache-control")
# Wall-clock and generated id fields change across re-seeds; strip them so the
# lock stays portable for CI while still catching payload-shape drift.
_VOLATILE_KEYS = frozenset(
    {
        "captured_at",
        "first_observed_at",
        "last_observed_at",
        "occurred_at",
        "observed_at",
        "outcome_id",
        "fact_id",
        "push_id",
        "decision_id",
        "observation_id",
        "inference_call_id",
        "allocation_id",
        "as_of",
        "commit_query",
        "quarantine_revision",
    }
)


def _canonicalize(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _canonicalize(item)
            for key, item in sorted(value.items())
            if key not in _VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_canonicalize(item) for item in value]
    return value


def _body_digest(content: bytes) -> tuple[str, int]:
    try:
        payload = json.loads(content.decode("utf-8"))
        canonical = json.dumps(
            _canonicalize(payload),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        return hashlib.sha256(canonical).hexdigest(), len(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest(), len(content)


def _request(
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: bytes | None = None,
    content_type: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if content_type is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return (
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            {k.lower(): v for k, v in exc.headers.items()},
            exc.read(),
        )


def _case(
    name: str,
    method: str,
    path: str,
    *,
    token: str | None,
    body: bytes | None = None,
    content_type: str | None = None,
) -> dict[str, object]:
    return {
        "name": name,
        "method": method,
        "path": path,
        "token": token,
        "body": None if body is None else body.decode("utf-8"),
        "content_type": content_type,
    }


def _build_cases(
    catalog: dict[str, object],
    operator: str,
    ingest: str,
) -> list[dict[str, object]]:
    sessions = catalog.get("path_sessions") or catalog["sessions"]
    assert isinstance(sessions, list) and sessions
    commits = catalog["commit_shas"]
    assert isinstance(commits, list) and commits
    ci_runs = catalog["ci_runs"]
    assert isinstance(ci_runs, list) and ci_runs
    primary = catalog["primary_repo"]
    assert isinstance(primary, dict)
    sid = str(sessions[0])
    if "/" in sid:
        raise SystemExit(
            "path session ids must not contain '/'; re-seed with path_sessions"
        )
    sid_path = urllib.parse.quote(sid, safe="")
    sha = str(commits[0])
    run = ci_runs[0]
    assert isinstance(run, dict)
    q = urllib.parse.urlencode(
        {
            "provider": run["provider"],
            "run_id": run["run_id"],
            "run_attempt": "1",
            "repository_provider": run["repository_provider"],
            "repository_host": run["repository_host"],
            "repository_id": run["repository_id"],
        }
    )
    failures_q = urllib.parse.urlencode(
        {
            "captured_after": "2020-01-01T00:00:00+00:00",
            "captured_before": "2030-01-01T00:00:00+00:00",
            "repository_provider": primary["repository_provider"],
            "repository_host": primary["repository_host"],
            "repository_id": primary["repository_id"],
            "result": "failed",
            "limit": "20",
        }
    )
    evidence_q = urllib.parse.urlencode({"session_id": sid})
    cases = [
        _case("health", "GET", "/health", token=None),
        _case("me_operator", "GET", "/v1/me", token=operator),
        _case("me_ingest", "GET", "/v1/me", token=ingest),
        _case("me_unauth", "GET", "/v1/me", token=None),
        _case("me_bad_token", "GET", "/v1/me", token="not-a-real-token-xxxxxxxx"),
        _case("facts", "GET", "/v1/facts", token=operator),
        _case("facts_forbidden_ingest", "GET", "/v1/facts", token=ingest),
        _case(
            "facts_session",
            "GET",
            f"/v1/facts/session/{sid_path}",
            token=operator,
        ),
        _case(
            "facts_session_inference",
            "GET",
            f"/v1/facts/session/{sid_path}/inference-calls",
            token=operator,
        ),
        _case(
            "facts_session_compat",
            "GET",
            f"/v1/facts/session/{sid_path}/compatibility-evidence",
            token=operator,
        ),
        _case(
            "session_dossier",
            "GET",
            f"/query/session/{sid_path}",
            token=operator,
        ),
        _case(
            "session_dossier_forbidden",
            "GET",
            f"/query/session/{sid_path}",
            token=ingest,
        ),
        _case("commit_query", "GET", f"/query/commit/{sha}", token=operator),
        _case(
            "commit_query_selected",
            "GET",
            f"/query/commit/{sha}?"
            + urllib.parse.urlencode(
                {
                    "repository_provider": primary["repository_provider"],
                    "repository_host": primary["repository_host"],
                    "repository_id": primary["repository_id"],
                }
            ),
            token=operator,
        ),
        _case("ci_outcome", "GET", f"/query/ci/outcome?{q}", token=operator),
        _case("ci_failures", "GET", f"/query/ci/failures?{failures_q}", token=operator),
        _case(
            "evidence_inventory", "GET", f"/query/evidence?{evidence_q}", token=operator
        ),
        _case(
            "bad_sha",
            "GET",
            "/query/commit/not-a-sha",
            token=operator,
        ),
        _case(
            "gateway_bad_json",
            "POST",
            "/ingest/gateway",
            token=ingest,
            body=b"{",
            content_type="application/json",
        ),
        _case(
            "model_outcomes_missing_scope",
            "GET",
            "/v1/reports/model-outcomes",
            token=operator,
        ),
    ]
    # Second session path so multi-user / multi-id contracts stay locked.
    if len(sessions) > 1:
        sid2_path = urllib.parse.quote(str(sessions[1]), safe="")
        cases.append(
            _case(
                "session_dossier_second",
                "GET",
                f"/query/session/{sid2_path}",
                token=operator,
            )
        )
    return cases


def _snapshot_case(base: str, case: dict[str, object]) -> dict[str, object]:
    body = case["body"]
    raw_body = None if body is None else str(body).encode()
    status, headers, content = _request(
        str(case["method"]),
        base.rstrip("/") + str(case["path"]),
        token=None if case["token"] is None else str(case["token"]),
        body=raw_body,
        content_type=None
        if case["content_type"] is None
        else str(case["content_type"]),
    )
    tracked = {name: headers.get(name) for name in TRACKED_HEADERS if name in headers}
    digest, size = _body_digest(content)
    return {
        "name": case["name"],
        "method": case["method"],
        "path": case["path"],
        "status": status,
        "headers": tracked,
        "body_sha256": digest,
        "body_bytes": size,
        # Keep a truncated body for human diffs; equality uses the digest.
        "body_preview": content[:512].decode("utf-8", "replace"),
    }


def record(base: str, catalog: dict[str, object], operator: str, ingest: str) -> int:
    if LOCK_PATH.exists():
        print(f"refusing to re-record existing lock at {LOCK_PATH}", file=sys.stderr)
        return 2
    CONTRACTS.mkdir(parents=True, exist_ok=True)
    cases = _build_cases(catalog, operator, ingest)
    snapshots = [_snapshot_case(base, case) for case in cases]
    payload = {
        "version": 1,
        "base_url_note": "loopback only; path+status+headers+body digest are authoritative",
        "catalog_sha256": (FIXTURES / "seed_catalog.sha256").read_text().strip(),
        "cases": snapshots,
    }
    LOCK_PATH.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    print(f"recorded {len(snapshots)} cases -> {LOCK_PATH}")
    return 0


def verify(
    base: str,
    catalog: dict[str, object],
    operator: str,
    ingest: str,
    *,
    allow_catalog_drift: bool = False,
) -> int:
    if not LOCK_PATH.exists():
        print(f"missing lock {LOCK_PATH}; run with --record once", file=sys.stderr)
        return 2
    expected = json.loads(LOCK_PATH.read_text())
    catalog_sha = (FIXTURES / "seed_catalog.sha256").read_text().strip()
    if expected.get("catalog_sha256") != catalog_sha:
        if not allow_catalog_drift:
            print(
                "seed catalog digest changed; refuse to verify against a new seed",
                file=sys.stderr,
            )
            return 1
        print(
            "catalog digest drifted (fact ids); continuing with canonical body checks",
            file=sys.stderr,
        )
    cases = {case["name"]: case for case in _build_cases(catalog, operator, ingest)}
    failures = 0
    for snap in expected["cases"]:
        name = snap["name"]
        case = cases.get(name)
        if case is None:
            print(f"MISSING case definition for {name}", file=sys.stderr)
            failures += 1
            continue
        actual = _snapshot_case(base, case)
        # body_bytes is informational: wall-clock strings change length across
        # seeds while the canonical body_sha256 stays stable.
        for field in ("status", "headers", "body_sha256"):
            if actual[field] != snap[field]:
                print(
                    f"CONTRACT FAIL {name}.{field}: expected={snap[field]!r} actual={actual[field]!r}",
                    file=sys.stderr,
                )
                if field == "body_sha256":
                    print(
                        f"  expected preview: {snap.get('body_preview')!r}",
                        file=sys.stderr,
                    )
                    print(
                        f"  actual preview:   {actual.get('body_preview')!r}",
                        file=sys.stderr,
                    )
                failures += 1
    if failures:
        print(f"{failures} contract field failures", file=sys.stderr)
        return 1
    print(f"contract lock ok ({len(expected['cases'])} cases)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default=os.environ.get("PERF_BASE_URL", "http://127.0.0.1:18000")
    )
    parser.add_argument(
        "--operator-token",
        default=os.environ.get("PERF_OPERATOR_TOKEN")
        or os.environ.get("SEDIMENT_OPERATOR_TOKEN", ""),
    )
    parser.add_argument(
        "--ingest-token",
        default=os.environ.get("PERF_INGEST_TOKEN")
        or os.environ.get("SEDIMENT_API_BEARER_TOKEN", ""),
    )
    parser.add_argument("--record", action="store_true")
    parser.add_argument(
        "--allow-catalog-drift",
        action="store_true",
        help="CI reseeds mint new fact ids; keep status/header/canonical body checks.",
    )
    args = parser.parse_args()
    catalog_path = FIXTURES / "seed_catalog.json"
    if not catalog_path.exists():
        print(f"missing {catalog_path}; run seed_api.py first", file=sys.stderr)
        return 2
    catalog = json.loads(catalog_path.read_text())
    if args.record:
        return record(args.base_url, catalog, args.operator_token, args.ingest_token)
    return verify(
        args.base_url,
        catalog,
        args.operator_token,
        args.ingest_token,
        allow_catalog_drift=args.allow_catalog_drift,
    )


if __name__ == "__main__":
    raise SystemExit(main())
