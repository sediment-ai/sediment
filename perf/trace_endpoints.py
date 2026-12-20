# SPDX-License-Identifier: AGPL-3.0-or-later
"""Detailed millisecond-level tracer for every hot Sediment API endpoint.

Measures SQL round-trips, SQL execution time, serialization time, auth time,
repository-context time, and EXPLAIN (ANALYZE, BUFFERS) for slow queries.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from pathlib import Path

from sqlalchemy import event

ROOT = Path(__file__).resolve().parents[1]

OPERATOR_TOKEN = "sediment-perf-operator-token-0001"
RETRIEVAL_TOKEN = "sediment-perf-retrieval-token-0002"
INGEST_TOKEN = "sediment-perf-ingest-token-0003"
WEBHOOK_SECRET = "sediment-perf-webhook-secret-0004"
RUNTIME_DB_URL = (
    "postgresql+psycopg://sediment_runtime:sediment-perf-runtime-pass-0002"
    "@127.0.0.1:55432/sediment_perf"
)


def _norm_sql(sql: str) -> str:
    s = " ".join(sql.split())
    s = re.sub(r"IN \([^)]{40,}\)", "IN (...)", s)
    return s[:160]


def main() -> None:
    manifest = json.loads((ROOT / "perf" / "manifest.json").read_text())
    os.environ.update(
        {
            "SEDIMENT_DATABASE_URL": RUNTIME_DB_URL,
            "SEDIMENT_ORG_ID": str(manifest["org_id"]),
            "SEDIMENT_OPERATOR_TOKEN": OPERATOR_TOKEN,
            "SEDIMENT_RETRIEVAL_TOKEN": RETRIEVAL_TOKEN,
            "SEDIMENT_RETRIEVAL_SESSION_IDS": json.dumps(manifest["grant_session_ids"]),
            "SEDIMENT_INGEST_TOKENS": json.dumps({"perf-client": INGEST_TOKEN}),
            "SEDIMENT_GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "SEDIMENT_ALLOWED_CLONE_HOSTS": json.dumps(["github.com"]),
            "SEDIMENT_ENABLE_DOCS": "false",
            "SEDIMENT_DEV_MODE": "false",
        }
    )

    from fastapi.testclient import TestClient
    import sediment_core.evidence as evidence_mod
    import sediment_derive.repository_context as repo_ctx_mod
    from sediment_api.main import app

    trace = {
        "active": False,
        "sql_calls": [],
        "encode_ms": 0.0,
        "repo_ctx_ms": 0.0,
        "repo_witness_ms": 0.0,
    }

    orig_encode = evidence_mod.encode_evidence_json
    orig_repo_ctx = repo_ctx_mod.read_repository_context
    orig_repo_wit = repo_ctx_mod.read_repository_witness_context

    def wrapped_encode(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return orig_encode(*args, **kwargs)
        finally:
            if trace["active"]:
                trace["encode_ms"] += (time.perf_counter() - t0) * 1000.0

    def wrapped_repo_ctx(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return orig_repo_ctx(*args, **kwargs)
        finally:
            if trace["active"]:
                trace["repo_ctx_ms"] += (time.perf_counter() - t0) * 1000.0

    def wrapped_repo_wit(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return orig_repo_wit(*args, **kwargs)
        finally:
            if trace["active"]:
                trace["repo_witness_ms"] += (time.perf_counter() - t0) * 1000.0

    evidence_mod.encode_evidence_json = wrapped_encode
    import sediment_api.routers.query as query_mod

    query_mod.encode_evidence_json = wrapped_encode
    query_mod.read_repository_context = wrapped_repo_ctx
    query_mod.read_repository_witness_context = wrapped_repo_wit
    repo_ctx_mod.read_repository_context = wrapped_repo_ctx
    repo_ctx_mod.read_repository_witness_context = wrapped_repo_wit

    def hook_engine(eng) -> None:
        @event.listens_for(eng, "before_cursor_execute")
        def _before(conn, cursor, statement, parameters, context, executemany):
            context._trace_t0 = time.perf_counter()

        @event.listens_for(eng, "after_cursor_execute")
        def _after(conn, cursor, statement, parameters, context, executemany):
            if trace["active"]:
                dt = (time.perf_counter() - context._trace_t0) * 1000.0
                trace["sql_calls"].append((dt, _norm_sql(statement)))

    op_h = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
    ret_h = {"Authorization": f"Bearer {RETRIEVAL_TOKEN}"}
    as_of_end = manifest["as_of_end"]

    requests_to_trace = [
        ("v1_me", "GET", "/v1/me", None, None, op_h),
        ("v1_facts", "GET", "/v1/facts", None, None, op_h),
        (
            "v1_session_facts",
            "GET",
            f"/v1/facts/session/{manifest['sessions'][0]}",
            None,
            None,
            op_h,
        ),
        (
            "v1_session_inference_calls",
            "GET",
            f"/v1/facts/session/{manifest['sessions'][0]}/inference-calls",
            None,
            None,
            op_h,
        ),
        (
            "query_ci_outcome",
            "GET",
            "/query/ci/outcome",
            {
                "provider": manifest["ci_runs"][0]["provider"],
                "run_id": manifest["ci_runs"][0]["run_id"],
                "run_attempt": manifest["ci_runs"][0]["run_attempt"],
                "repo": manifest["ci_runs"][0]["repo"],
                "as_of": as_of_end,
            },
            None,
            op_h,
        ),
        (
            "query_ci_failures",
            "GET",
            "/query/ci/failures",
            manifest["ci_failure_queries"][0],
            None,
            op_h,
        ),
        (
            "query_session_dossier",
            "GET",
            f"/query/session/{manifest['sessions'][0]}",
            None,
            None,
            op_h,
        ),
        (
            "query_commit",
            "GET",
            f"/query/commit/{manifest['commits'][0]['commit_sha']}",
            {"as_of": as_of_end},
            None,
            op_h,
        ),
        (
            "query_evidence_inventory",
            "GET",
            "/query/evidence",
            {"session_id": manifest["sessions"][0]},
            None,
            op_h,
        ),
        (
            "query_evidence_manifest",
            "GET",
            "/query/evidence/manifest",
            {
                "session_id": manifest["evidence_calls"][0]["session_id"],
                "inference_call_id": manifest["evidence_calls"][0]["inference_call_id"],
            },
            None,
            op_h,
        ),
        (
            "query_evidence_read",
            "POST",
            "/query/evidence/read",
            None,
            manifest["evidence_reads"][0],
            op_h,
        ),
        (
            "query_context_discover",
            "POST",
            "/query/context/discover",
            None,
            manifest["context_discover_queries"][0],
            ret_h,
        ),
        (
            "query_context_selected",
            "POST",
            "/query/context/selected",
            None,
            manifest["context_selected_queries"][0],
            ret_h,
        ),
        (
            "reports_model_outcomes",
            "GET",
            "/v1/reports/model-outcomes",
            manifest["report_windows"][0],
            None,
            op_h,
        ),
    ]

    with TestClient(app) as client:
        hook_engine(app.state.database_engine)
        hook_engine(app.state.workers._engine)
        # Warm connection pools with one request each.
        client.get("/v1/facts", headers=op_h)
        client.get(
            "/query/evidence",
            params={"session_id": manifest["sessions"][0]},
            headers=op_h,
        )

        for name, method, path, params, body, headers in requests_to_trace:
            # Run 3 times and report the 3rd (warmed) trace.
            for _run in range(3):
                trace["sql_calls"] = []
                trace["encode_ms"] = 0.0
                trace["repo_ctx_ms"] = 0.0
                trace["repo_witness_ms"] = 0.0
                trace["active"] = True
                t0 = time.perf_counter()
                resp = client.request(
                    method, path, params=params, json=body, headers=headers
                )
                total_ms = (time.perf_counter() - t0) * 1000.0
                trace["active"] = False
            sql_calls = trace["sql_calls"]
            sql_ms = sum(dt for dt, _ in sql_calls)
            grouped: dict[str, list[float]] = defaultdict(list)
            for dt, stmt in sql_calls:
                grouped[stmt].append(dt)
            top = sorted(
                ((sum(v), len(v), k) for k, v in grouped.items()),
                reverse=True,
            )[:5]
            print(
                f"\n=== {name} (status={resp.status_code}, bytes={len(resp.content)}) ==="
            )
            print(
                f"  total={total_ms:.2f}ms | sql={sql_ms:.2f}ms ({len(sql_calls)} stmts) "
                f"| repo_ctx={trace['repo_ctx_ms']:.2f}ms | repo_witness={trace['repo_witness_ms']:.2f}ms "
                f"| encode={trace['encode_ms']:.2f}ms | other_py={total_ms - sql_ms - trace['encode_ms']:.2f}ms"
            )
            for tot, cnt, stmt in top:
                print(f"    {tot:7.2f}ms ({cnt:2d}x)  {stmt}")


if __name__ == "__main__":
    main()
