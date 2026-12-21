# SPDX-License-Identifier: AGPL-3.0-or-later
"""Immutable HTTP contract lock for Sediment API optimization.

Record once before changing code; never re-record. If verification fails,
the optimization changed observable behavior and must be rejected.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

KEY_HEADERS = ("content-type", "cache-control")
_ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+00:00$")


def load_contract_snapshot(path: Path) -> dict[str, dict[str, object]]:
    """Read a plain or gzip-compressed frozen contract snapshot."""
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    return json.loads(path.read_text(encoding="utf-8"))


def _normalize_session_commit_query(url: str) -> str:
    parsed = urlparse(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    normalized = []
    for k, v in pairs:
        if k == "as_of":
            if not _ISO_UTC.match(v):
                raise AssertionError(f"invalid dynamic as_of in commit_query: {v!r}")
            datetime.fromisoformat(v)
            normalized.append((k, "<DYNAMIC_AS_OF_UTC>"))
        else:
            normalized.append((k, v))
    return urlunparse(parsed._replace(query=urlencode(normalized)))


def _normalize_body(
    endpoint: str, status: int, content_type: str, raw: bytes
) -> object:
    if "application/json" not in content_type:
        return raw.decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if (
        endpoint == "query_session_dossier"
        and status == 200
        and isinstance(parsed, dict)
    ):
        outcomes = parsed.get("ci_outcomes")
        if isinstance(outcomes, list):
            for item in outcomes:
                if isinstance(item, dict) and isinstance(item.get("commit_query"), str):
                    item["commit_query"] = _normalize_session_commit_query(
                        item["commit_query"]
                    )
    return parsed


def _build_cases(
    manifest: dict[str, object], client: httpx.Client, operator_token: str
) -> list[dict[str, object]]:
    as_of_end = str(manifest["as_of_end"])
    sessions: list[str] = manifest["sessions"]  # type: ignore[assignment]
    evidence_calls: list[dict[str, str]] = manifest["evidence_calls"]  # type: ignore[assignment]
    evidence_reads: list[dict[str, object]] = manifest["evidence_reads"]  # type: ignore[assignment]
    commits: list[dict[str, str]] = manifest["commits"]  # type: ignore[assignment]
    ci_runs: list[dict[str, object]] = manifest["ci_runs"]  # type: ignore[assignment]
    ci_failures: list[dict[str, object]] = manifest["ci_failure_queries"]  # type: ignore[assignment]
    discover_qs: list[dict[str, object]] = manifest["context_discover_queries"]  # type: ignore[assignment]
    selected_qs: list[dict[str, object]] = manifest["context_selected_queries"]  # type: ignore[assignment]
    report_windows: list[dict[str, str]] = manifest["report_windows"]  # type: ignore[assignment]

    first_fail = ci_failures[0]
    page1_params = {k: str(v) for k, v in first_fail.items()}
    page1_resp = client.get(
        "/query/ci/failures",
        params=page1_params,
        headers={"Authorization": f"Bearer {operator_token}"},
    )
    page1_cursor = None
    if page1_resp.status_code == 200:
        page1_cursor = page1_resp.json().get("next_cursor")

    primary_specs: list[dict[str, object]] = [
        {
            "endpoint": "v1_me",
            "name": "v1_me:primary",
            "method": "GET",
            "path": "/v1/me",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/v1/me",
                "role": "operator",
                "headers": {"Authorization": "Basic bad"},
            },
        },
        {
            "endpoint": "v1_me",
            "name": "v1_me:ingest_role",
            "method": "GET",
            "path": "/v1/me",
            "primary_role": "ingest",
            "second_role": "retrieval",
            "bad": None,
        },
        {
            "endpoint": "v1_facts",
            "name": "v1_facts:primary",
            "method": "GET",
            "path": "/v1/facts",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {"method": "POST", "path": "/v1/facts", "role": "operator"},
        },
        {
            "endpoint": "v1_session_facts",
            "name": "v1_session_facts:hit_1",
            "method": "GET",
            "path": f"/v1/facts/session/{sessions[0]}",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/v1/facts/session/%20%20",
                "role": "operator",
            },
        },
        {
            "endpoint": "v1_session_facts",
            "name": "v1_session_facts:hit_2",
            "method": "GET",
            "path": f"/v1/facts/session/{sessions[14]}",
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "v1_session_facts",
            "name": "v1_session_facts:miss",
            "method": "GET",
            "path": "/v1/facts/session/sess-unknown-1",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": None,
        },
        {
            "endpoint": "v1_session_inference_calls",
            "name": "v1_session_inference_calls:hit_1",
            "method": "GET",
            "path": f"/v1/facts/session/{sessions[0]}/inference-calls",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/v1/facts/session/%20/inference-calls",
                "role": "operator",
            },
        },
        {
            "endpoint": "v1_session_inference_calls",
            "name": "v1_session_inference_calls:quarantined_session",
            "method": "GET",
            "path": f"/v1/facts/session/{sessions[4]}/inference-calls",
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "query_ci_outcome",
            "name": "query_ci_outcome:hit_repo",
            "method": "GET",
            "path": "/query/ci/outcome",
            "params": {
                "provider": ci_runs[0]["provider"],
                "run_id": ci_runs[0]["run_id"],
                "run_attempt": ci_runs[0]["run_attempt"],
                "repo": ci_runs[0]["repo"],
                "as_of": as_of_end,
            },
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/query/ci/outcome",
                "params": {"provider": "invalid_ci", "run_id": "run-1"},
                "role": "operator",
            },
        },
        {
            "endpoint": "query_ci_outcome",
            "name": "query_ci_outcome:hit_identity",
            "method": "GET",
            "path": "/query/ci/outcome",
            "params": {
                "provider": ci_runs[7]["provider"],
                "run_id": ci_runs[7]["run_id"],
                "run_attempt": ci_runs[7]["run_attempt"],
                "repository_provider": ci_runs[7]["repository_provider"],
                "repository_host": ci_runs[7]["repository_host"],
                "repository_id": ci_runs[7]["repository_id"],
                "as_of": as_of_end,
            },
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "query_ci_outcome",
            "name": "query_ci_outcome:miss",
            "method": "GET",
            "path": "/query/ci/outcome",
            "params": {
                "provider": "github_actions",
                "run_id": "run-missing-999999",
                "run_attempt": 1,
                "repo": "acme/api",
                "as_of": as_of_end,
            },
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": None,
        },
        {
            "endpoint": "query_ci_failures",
            "name": "query_ci_failures:page1",
            "method": "GET",
            "path": "/query/ci/failures",
            "params": page1_params,
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/query/ci/failures",
                "params": {
                    "repo": "acme/api",
                    "captured_after": first_fail["captured_before"],
                    "captured_before": first_fail["captured_after"],
                },
                "role": "operator",
            },
        },
        {
            "endpoint": "query_ci_failures",
            "name": "query_ci_failures:workflow_filtered",
            "method": "GET",
            "path": "/query/ci/failures",
            "params": {k: str(v) for k, v in ci_failures[1].items()},
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": {
                "method": "GET",
                "path": "/query/ci/failures",
                "params": {**page1_params, "cursor": "not-valid-base64!!!"},
                "role": "operator",
            },
        },
        {
            "endpoint": "query_session_dossier",
            "name": "query_session_dossier:rich",
            "method": "GET",
            "path": f"/query/session/{sessions[0]}",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {"method": "GET", "path": "/query/session/%20", "role": "operator"},
        },
        {
            "endpoint": "query_session_dossier",
            "name": "query_session_dossier:no_commits",
            "method": "GET",
            "path": "/query/session/sess-0225",
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "query_session_dossier",
            "name": "query_session_dossier:not_found",
            "method": "GET",
            "path": "/query/session/sess-unknown-1",
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": None,
        },
        {
            "endpoint": "query_commit",
            "name": "query_commit:hit_bare",
            "method": "GET",
            "path": f"/query/commit/{commits[0]['commit_sha']}",
            "params": {"as_of": as_of_end},
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/query/commit/not-a-sha",
                "role": "operator",
            },
        },
        {
            "endpoint": "query_commit",
            "name": "query_commit:hit_repo",
            "method": "GET",
            "path": f"/query/commit/{commits[5]['commit_sha']}",
            "params": {"repo": commits[5]["repo"], "as_of": as_of_end},
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "query_commit",
            "name": "query_commit:miss",
            "method": "GET",
            "path": f"/query/commit/{'0' * 40}",
            "params": {"as_of": as_of_end},
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": None,
        },
        {
            "endpoint": "query_evidence_inventory",
            "name": "query_evidence_inventory:hit",
            "method": "GET",
            "path": "/query/evidence",
            "params": {"session_id": sessions[0]},
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/query/evidence",
                "params": {"session_id": "   "},
                "role": "operator",
            },
        },
        {
            "endpoint": "query_evidence_inventory",
            "name": "query_evidence_inventory:miss",
            "method": "GET",
            "path": "/query/evidence",
            "params": {"session_id": "sess-unknown-1"},
            "primary_role": "operator",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "query_evidence_manifest",
            "name": "query_evidence_manifest:hit",
            "method": "GET",
            "path": "/query/evidence/manifest",
            "params": {
                "session_id": evidence_calls[0]["session_id"],
                "inference_call_id": evidence_calls[0]["inference_call_id"],
            },
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/query/evidence/manifest",
                "params": {
                    "session_id": sessions[0],
                    "inference_call_id": "missing-call",
                },
                "role": "operator",
            },
        },
        {
            "endpoint": "query_evidence_read",
            "name": "query_evidence_read:hit",
            "method": "POST",
            "path": "/query/evidence/read",
            "json": evidence_reads[0],
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "POST",
                "path": "/query/evidence/read",
                "json": {
                    "schema_version": 1,
                    "session_id": sessions[0],
                    "references": [],
                },
                "role": "operator",
            },
        },
        {
            "endpoint": "query_context_discover",
            "name": "query_context_discover:keyword_and_commit",
            "method": "POST",
            "path": "/query/context/discover",
            "json": discover_qs[0],
            "primary_role": "retrieval",
            "second_role": "operator",
            "third_role": "ingest",
            "bad": {
                "method": "POST",
                "path": "/query/context/discover",
                "json": {"schema_version": 1, "query": "ok", "extra_field": 1},
                "role": "retrieval",
            },
        },
        {
            "endpoint": "query_context_discover",
            "name": "query_context_discover:keyword_only",
            "method": "POST",
            "path": "/query/context/discover",
            "json": discover_qs[1],
            "primary_role": "retrieval",
            "second_role": "ingest",
            "bad": None,
        },
        {
            "endpoint": "query_context_selected",
            "name": "query_context_selected:hit",
            "method": "POST",
            "path": "/query/context/selected",
            "json": selected_qs[0],
            "primary_role": "retrieval",
            "second_role": "operator",
            "third_role": "ingest",
            "bad": {
                "method": "POST",
                "path": "/query/context/selected",
                "json": {
                    "schema_version": 1,
                    "session_id": "sess-0200",
                    "query": "pagination latency",
                    "max_bytes": 16384,
                },
                "role": "retrieval",
            },
        },
        {
            "endpoint": "reports_model_outcomes",
            "name": "reports_model_outcomes:window_0",
            "method": "GET",
            "path": "/v1/reports/model-outcomes",
            "params": report_windows[0],
            "primary_role": "operator",
            "second_role": "retrieval",
            "bad": {
                "method": "GET",
                "path": "/v1/reports/model-outcomes",
                "params": {
                    "cohort_start": "2026-06-01T00:00:00+00:00",
                    "cohort_end": "2026-08-01T00:00:00+00:00",
                    "as_of": as_of_end,
                },
                "role": "operator",
            },
        },
    ]

    if page1_cursor:
        primary_specs.append(
            {
                "endpoint": "query_ci_failures",
                "name": "query_ci_failures:page2_cursor",
                "method": "GET",
                "path": "/query/ci/failures",
                "params": {**page1_params, "cursor": page1_cursor},
                "primary_role": "operator",
                "second_role": "retrieval",
                "bad": None,
            }
        )

    cases: list[dict[str, object]] = []
    for spec in primary_specs:
        base = {
            "endpoint": spec["endpoint"],
            "method": spec["method"],
            "path": spec["path"],
            "params": spec.get("params"),
            "json": spec.get("json"),
        }
        cases.append(
            {
                **base,
                "case_id": f"{spec['name']}__primary",
                "role": spec["primary_role"],
            }
        )
        cases.append(
            {
                **base,
                "case_id": f"{spec['name']}__second_user",
                "role": spec["second_role"],
            }
        )
        if spec.get("third_role"):
            cases.append(
                {
                    **base,
                    "case_id": f"{spec['name']}__third_user",
                    "role": spec["third_role"],
                }
            )
        cases.append({**base, "case_id": f"{spec['name']}__no_auth", "role": None})
        bad = spec.get("bad")
        if isinstance(bad, dict):
            cases.append(
                {
                    "endpoint": spec["endpoint"],
                    "case_id": f"{spec['name']}__bad_input",
                    "method": bad["method"],
                    "path": bad["path"],
                    "params": bad.get("params"),
                    "json": bad.get("json"),
                    "role": bad.get("role"),
                    "headers": bad.get("headers"),
                }
            )
    return cases


def _execute_case(
    client: httpx.Client, case: dict[str, object], tokens: dict[str, str]
) -> dict[str, object]:
    headers: dict[str, str] = {}
    role = case.get("role")
    if isinstance(role, str):
        headers["Authorization"] = f"Bearer {tokens[role]}"
    extra_headers = case.get("headers")
    if isinstance(extra_headers, dict):
        headers.update({str(k): str(v) for k, v in extra_headers.items()})

    resp = client.request(
        str(case["method"]),
        str(case["path"]),
        params=case.get("params"),  # type: ignore[arg-type]
        json=case.get("json"),
        headers=headers,
    )
    key_headers = {h: resp.headers.get(h) for h in KEY_HEADERS if h in resp.headers}
    body = _normalize_body(
        str(case["endpoint"]),
        resp.status_code,
        resp.headers.get("content-type", ""),
        resp.content,
    )
    return {
        "status": resp.status_code,
        "headers": key_headers,
        "body": body,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Record or verify API contract lock.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true")
    mode.add_argument("--verify", action="store_true")
    parser.add_argument("--base-url", default="http://127.0.0.1:8123")
    parser.add_argument("--manifest", default="perf/manifest.json")
    parser.add_argument("--lock-file", default="perf/contract_snapshot.json.gz")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--operator-token", default=os.environ.get("PERF_OPERATOR_TOKEN", "")
    )
    parser.add_argument(
        "--retrieval-token", default=os.environ.get("PERF_RETRIEVAL_TOKEN", "")
    )
    parser.add_argument(
        "--ingest-token", default=os.environ.get("PERF_INGEST_TOKEN", "")
    )
    args = parser.parse_args()

    lock_path = Path(args.lock_file)
    if args.record and lock_path.exists():
        print(
            f"ERROR: contract lock {lock_path} already exists; never re-record.",
            file=sys.stderr,
        )
        sys.exit(2)

    tokens = {
        "operator": args.operator_token,
        "retrieval": args.retrieval_token,
        "ingest": args.ingest_token,
    }
    manifest = json.loads(Path(args.manifest).read_text())

    with httpx.Client(base_url=args.base_url, timeout=30.0) as client:
        cases = _build_cases(manifest, client, tokens["operator"])
        if args.record:
            snapshot: dict[str, object] = {}
            for case in cases:
                cid = str(case["case_id"])
                snapshot[cid] = {
                    "request": {
                        "endpoint": case["endpoint"],
                        "method": case["method"],
                        "path": case["path"],
                        "params": case.get("params"),
                        "json": case.get("json"),
                        "role": case.get("role"),
                        "headers": case.get("headers"),
                    },
                    "response": _execute_case(client, case, tokens),
                }
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
            if lock_path.suffix == ".gz":
                with gzip.open(lock_path, "wb", mtime=0) as handle:
                    handle.write(serialized.encode("utf-8"))
            else:
                lock_path.write_text(serialized, encoding="utf-8")
            print(f"Recorded {len(snapshot)} contract cases to {lock_path}")
            return

    expected_all = load_contract_snapshot(lock_path)

    def check_one(item: tuple[str, dict[str, object]]) -> tuple[str, str | None]:
        cid, entry = item
        req = dict(entry["request"])  # type: ignore[arg-type]
        req["case_id"] = cid
        expected = entry["response"]
        with httpx.Client(base_url=args.base_url, timeout=30.0) as worker_client:
            actual = _execute_case(worker_client, req, tokens)
        if actual != expected:
            return (
                cid,
                f"MISMATCH on {cid}:\n  expected status={expected['status']} headers={expected['headers']}\n"
                f"  actual   status={actual['status']} headers={actual['headers']}\n"
                f"  body equal? {actual['body'] == expected['body']}",
            )
        return cid, None

    failures: list[str] = []
    items = list(expected_all.items())
    if args.concurrency <= 1:
        with httpx.Client(base_url=args.base_url, timeout=30.0) as client:
            for cid, entry in items:
                req = dict(entry["request"])
                req["case_id"] = cid
                expected = entry["response"]
                actual = _execute_case(client, req, tokens)
                if actual != expected:
                    failures.append(
                        f"MISMATCH on {cid}: status {actual['status']} vs {expected['status']}, "
                        f"headers {actual['headers']} vs {expected['headers']}, "
                        f"body_equal={actual['body'] == expected['body']}"
                    )
    else:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            for _cid, err in pool.map(check_one, items):
                if err is not None:
                    failures.append(err)

    if failures:
        for line in failures:
            print(line, file=sys.stderr)
        print(
            f"Contract lock FAILED: {len(failures)}/{len(items)} mismatches",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"Contract lock PASSED: {len(items)}/{len(items)} cases matched exactly")


if __name__ == "__main__":
    main()
