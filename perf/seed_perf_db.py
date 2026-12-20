# SPDX-License-Identifier: AGPL-3.0-or-later
"""Seed a deterministic, realistic PostgreSQL dataset for API load tests."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sediment_core.models import (
    AgentHarness,
    CIProvider,
    CIResult,
    ComputeAllocationSource,
    FactTable,
    ForgeProvider,
    GatewayProvider,
    InteractionMode,
    QuarantineAction,
)
from sediment_core.postgres_engine import create_postgres_engine
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.postgres_schema import (
    ci_outcomes,
    compute_allocations,
    developer_decisions,
    edit_observations,
    fact_quarantine,
    inference_call_aliases,
    inference_calls,
    pull_request_merges,
    pull_request_revisions,
    pushes,
    rejected_edits,
    repository_renames,
    retry_linkages,
    session_commit_observations,
    sessions,
)
from sqlalchemy import create_engine, insert
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

ORG_ID = "perf-org"
BASE_TIME = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
AS_OF_END = BASE_TIME + timedelta(days=31)

REPOS: tuple[tuple[str, str, str | None], ...] = (
    ("1001", "acme/api", "acme/api-legacy"),
    ("1002", "acme/web", None),
    ("1003", "acme/worker", "acme/jobs"),
    ("1004", "acme/sdk", None),
    ("1005", "acme/infra", None),
    ("1006", "acme/billing", None),
    ("1007", "acme/cli", None),
    ("1008", "acme/docs", None),
)

WORKFLOWS = ("CI", "Integration Tests", "Lint and Typecheck", "Security Scan")
MODELS = (
    ("anthropic", "claude-sonnet-4-5"),
    ("openai", "gpt-4.1"),
    ("google", "gemini-2.5-pro"),
)
HARNESSES = (
    AgentHarness.CLAUDE_CODE.value,
    AgentHarness.CODEX.value,
    AgentHarness.CURSOR.value,
    AgentHarness.PI.value,
)
KEYWORDS = (
    "pagination",
    "deadlock",
    "retry",
    "cache",
    "auth",
    "timeout",
    "schema",
    "migration",
    "cursor",
    "quorum",
    "ratelimit",
    "webhook",
    "redaction",
    "snapshot",
    "telemetry",
    "compression",
)
FILES = (
    "src/api/router.py",
    "src/store/queries.py",
    "src/auth/tokens.py",
    "src/worker/pool.py",
    "src/billing/ledger.py",
    "src/cli/client.py",
    "src/sync/mirror.py",
    "tests/test_router.py",
)

NUM_SESSIONS = 250
CALLS_PER_SESSION = 10
GRANT_SESSION_COUNT = 16


def _sha(label: str) -> str:
    return hashlib.sha1(label.encode("utf-8")).hexdigest()


def _serialize(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _ensure_database(admin_url: str, db_name: str) -> str:
    if make_url(admin_url).host != "127.0.0.1" or db_name != "sediment_perf":
        raise ValueError("Use a fresh disposable loopback cluster and sediment_perf")
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("CREATE DATABASE sediment_perf")
    finally:
        engine.dispose()
    return (
        make_url(admin_url).set(database=db_name).render_as_string(hide_password=False)
    )


def _bulk_insert(
    conn, table, rows: list[dict[str, object]], chunk_size: int = 500
) -> None:
    for start in range(0, len(rows), chunk_size):
        conn.execute(insert(table), rows[start : start + chunk_size])


def seed(database_url: str, manifest_path: Path) -> dict[str, object]:
    upgrade_database(database_url)
    rng = random.Random(20261220)
    engine = create_postgres_engine(database_url)

    session_rows: list[dict[str, object]] = []
    call_rows: list[dict[str, object]] = []
    alias_rows: list[dict[str, object]] = []
    decision_rows: list[dict[str, object]] = []
    edit_obs_rows: list[dict[str, object]] = []
    rejected_rows: list[dict[str, object]] = []
    retry_rows: list[dict[str, object]] = []
    compute_rows: list[dict[str, object]] = []
    push_rows: list[dict[str, object]] = []
    sco_rows: list[dict[str, object]] = []
    ci_rows: list[dict[str, object]] = []
    pr_merge_rows: list[dict[str, object]] = []
    pr_rev_rows: list[dict[str, object]] = []
    rename_rows: list[dict[str, object]] = []
    quarantine_rows: list[dict[str, object]] = []

    manifest_sessions: list[str] = []
    manifest_evidence_calls: list[dict[str, object]] = []
    manifest_commits: list[dict[str, object]] = []
    manifest_ci_runs: list[dict[str, object]] = []

    for repo_id, new_name, old_name in REPOS:
        if old_name is not None:
            rename_time = BASE_TIME + timedelta(days=10, hours=int(repo_id) % 12)
            rename_rows.append(
                {
                    "schema_version": 1,
                    "rename_id": f"rename-{repo_id}",
                    "org_id": ORG_ID,
                    "repository_provider": ForgeProvider.GITHUB.value,
                    "repository_host": "github.com",
                    "repository_id": repo_id,
                    "old_repo": old_name,
                    "new_repo": new_name,
                    "source_event_id": f"evt-rename-{repo_id}",
                    "occurred_at": rename_time,
                    "captured_at": rename_time + timedelta(seconds=5),
                }
            )

    for s_idx in range(1, NUM_SESSIONS + 1):
        session_id = f"sess-{s_idx:04d}"
        manifest_sessions.append(session_id)
        user_id = f"dev-{(s_idx % 25) + 1:02d}"
        harness = HARNESSES[s_idx % len(HARNESSES)]
        s_start = BASE_TIME + timedelta(hours=s_idx * 2.8)
        s_end = s_start + timedelta(minutes=CALLS_PER_SESSION * 3)
        session_rows.append(
            {
                "org_id": ORG_ID,
                "session_id": session_id,
                "user_id": user_id,
                "user_id_conflict": False,
                "first_observed_at": s_start,
                "last_observed_at": s_end,
            }
        )

        kw1 = KEYWORDS[(s_idx - 1) % len(KEYWORDS)]
        kw2 = KEYWORDS[(s_idx * 3) % len(KEYWORDS)]
        file_path = FILES[s_idx % len(FILES)]

        for c_idx in range(CALLS_PER_SESSION):
            call_id_pk = f"ic-{s_idx:04d}-{c_idx:02d}"
            model_call_id = f"mc-{s_idx:04d}-{c_idx:02d}"
            tool_call_id = f"tc-{s_idx:04d}-{c_idx:02d}"
            model_provider, model = MODELS[(s_idx + c_idx) % len(MODELS)]
            observed_at = s_start + timedelta(minutes=c_idx * 3)
            kw_turn = KEYWORDS[(s_idx + c_idx) % len(KEYWORDS)]
            input_msgs = [
                {
                    "role": "user",
                    "parts": [
                        {
                            "type": "text",
                            "content": (
                                f"Investigate {kw1} and {kw_turn} latency in "
                                f"{file_path} for session {session_id} turn {c_idx}. "
                                f"Check {kw2} boundary handling and error codes."
                            ),
                        }
                    ],
                    "finish_reason": None,
                },
                {
                    "role": "tool",
                    "parts": [
                        {
                            "type": "tool_call_response",
                            "id": f"prev-{s_idx:04d}-{c_idx:02d}",
                            "result": {
                                "file": file_path,
                                "topic": kw_turn,
                                "status": "ok",
                                "lines": 120 + c_idx * 10,
                            },
                        }
                    ],
                    "finish_reason": None,
                },
            ]
            output_msgs = [
                {
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "reasoning",
                            "content": (
                                f"Analyzing {kw1} path in {file_path}; verifying "
                                f"{kw_turn} invariants before editing."
                            ),
                        },
                        {
                            "type": "text",
                            "content": (
                                f"Updated {file_path} to tighten {kw1} and {kw_turn} "
                                f"behavior without changing the response contract."
                            ),
                        },
                        {
                            "type": "tool_call",
                            "id": tool_call_id,
                            "name": "Edit",
                            "arguments": {
                                "file_path": file_path,
                                "old_string": f"def handle_{kw_turn}(x): return x",
                                "new_string": (
                                    f"def handle_{kw_turn}(x): return fast_{kw1}(x)"
                                ),
                            },
                        },
                    ],
                    "finish_reason": "tool_calls",
                }
            ]
            aliases = sorted({model_call_id, tool_call_id})
            call_rows.append(
                {
                    "schema_version": 1,
                    "inference_call_id": call_id_pk,
                    "org_id": ORG_ID,
                    "session_id": session_id,
                    "user_id": user_id,
                    "gateway_provider": GatewayProvider.LITELLM.value,
                    "model_provider": model_provider,
                    "model": model,
                    "input_messages": _serialize(input_msgs),
                    "output_messages": _serialize(output_msgs),
                    "input_tokens": 800 + c_idx * 120,
                    "output_tokens": 250 + c_idx * 40,
                    "duration_ms": 400 + rng.randint(50, 1500),
                    "model_call_id": model_call_id,
                    "call_alias_count": len(aliases),
                    "observed_at": observed_at,
                    "raw": _serialize(
                        {"id": model_call_id, "provider": model_provider}
                    ),
                }
            )
            for ordinal, alias in enumerate(aliases):
                alias_rows.append(
                    {
                        "inference_call_id": call_id_pk,
                        "ordinal": ordinal,
                        "org_id": ORG_ID,
                        "call_id": alias,
                    }
                )
            if c_idx == 2 and s_idx <= 120:
                manifest_evidence_calls.append(
                    {
                        "session_id": session_id,
                        "inference_call_id": call_id_pk,
                    }
                )

            accepted = (s_idx + c_idx) % 5 != 0
            decision_rows.append(
                {
                    "decision_id": f"dec-{s_idx:04d}-{c_idx:02d}",
                    "org_id": ORG_ID,
                    "session_id": session_id,
                    "user_id": user_id,
                    "agent_harness": harness,
                    "file_path": file_path if accepted else "",
                    "accepted": accepted,
                    "explicit": c_idx % 2 == 0,
                    "interaction_mode": InteractionMode.AGENT.value,
                    "commit_sha": None,
                    "call_id": tool_call_id,
                    "edit_retention_score": None,
                    "observation_delay_ms": None,
                    "occurred_at": observed_at + timedelta(seconds=15),
                    "captured_at": observed_at + timedelta(seconds=20),
                    "raw": _serialize({"call_id": tool_call_id}),
                }
            )
            if c_idx < 5:
                edit_obs_rows.append(
                    {
                        "observation_id": f"eo-{s_idx:04d}-{c_idx:02d}",
                        "org_id": ORG_ID,
                        "session_id": session_id,
                        "user_id": user_id,
                        "agent_harness": harness,
                        "file_path": file_path,
                        "call_id": tool_call_id,
                        "applied_text": _serialize(f"return fast_{kw1}(x)\n"),
                        "observed_file_text": _serialize(f"return fast_{kw1}(x)\n"),
                        "edit_part_index": None,
                        "external_lines_added": c_idx % 3,
                        "external_lines_removed": 0,
                        "occurred_at": observed_at + timedelta(seconds=45),
                        "captured_at": observed_at + timedelta(seconds=50),
                        "raw": _serialize({"call_id": tool_call_id}),
                    }
                )
            if c_idx in (0, 5):
                rejected_rows.append(
                    {
                        "rejection_id": f"rej-{s_idx:04d}-{c_idx:02d}",
                        "org_id": ORG_ID,
                        "session_id": session_id,
                        "user_id": user_id,
                        "agent_harness": harness,
                        "file_path": file_path,
                        "call_id": tool_call_id,
                        "proposed": _serialize(f"def bad_{kw_turn}(): pass\n"),
                        "occurred_at": observed_at + timedelta(seconds=25),
                        "captured_at": observed_at + timedelta(seconds=30),
                        "raw": _serialize({"call_id": tool_call_id}),
                    }
                )
                retry_rows.append(
                    {
                        "retry_linkage_id": f"ret-{s_idx:04d}-{c_idx:02d}",
                        "org_id": ORG_ID,
                        "session_id": session_id,
                        "user_id": user_id,
                        "agent_harness": harness,
                        "file_path": file_path,
                        "tool_name": "Edit",
                        "rejected_call_id": tool_call_id,
                        "accepted_call_id": f"tc-{s_idx:04d}-{c_idx + 1:02d}",
                        "occurred_at": observed_at + timedelta(seconds=40),
                        "captured_at": observed_at + timedelta(seconds=45),
                        "raw": _serialize({"retry": True}),
                    }
                )
            if c_idx in (0, 6):
                compute_rows.append(
                    {
                        "allocation_id": f"ca-{s_idx:04d}-{c_idx:02d}",
                        "org_id": ORG_ID,
                        "session_id": session_id,
                        "allocation_source": ComputeAllocationSource.DEFAULT.value
                        if c_idx == 0
                        else ComputeAllocationSource.AGENT_REQUEST.value,
                        "cpu_millicores": 2000 if c_idx == 0 else 4000,
                        "memory_bytes": 4 * 1024**3 if c_idx == 0 else 8 * 1024**3,
                        "occurred_at": observed_at,
                        "captured_at": observed_at + timedelta(seconds=2),
                    }
                )

    for p_idx in range(1, 1501):
        repo_id, new_name, old_name = REPOS[p_idx % len(REPOS)]
        push_time = BASE_TIME + timedelta(minutes=p_idx * 28)
        repo_name = (
            old_name
            if old_name is not None and push_time < BASE_TIME + timedelta(days=10)
            else new_name
        )
        before_sha = _sha(f"push-before-{repo_id}-{p_idx}")
        after_sha = _sha(f"push-after-{repo_id}-{p_idx}")
        push_id = f"push-{p_idx:05d}"
        push_rows.append(
            {
                "schema_version": 2,
                "repository_provider": ForgeProvider.GITHUB.value,
                "repository_host": "github.com",
                "repository_id": repo_id,
                "push_id": push_id,
                "org_id": ORG_ID,
                "provider": ForgeProvider.GITHUB.value,
                "repo": repo_name,
                "clone_url": f"https://github.com/{repo_name}.git",
                "ref": "refs/heads/main"
                if p_idx % 3 == 0
                else f"refs/heads/feat-{p_idx % 50}",
                "before_sha": before_sha,
                "after_sha": after_sha,
                "forced": False,
                "captured_at": push_time,
            }
        )
        linked_session_idx = ((p_idx - 1) % 200) + 1
        linked_session = f"sess-{linked_session_idx:04d}"
        sco_rows.append(
            {
                "schema_version": 2,
                "repository_provider": ForgeProvider.GITHUB.value,
                "repository_host": "github.com",
                "repository_id": repo_id,
                "observation_id": f"sco-{p_idx:05d}",
                "org_id": ORG_ID,
                "repo": repo_name,
                "commit_sha": after_sha,
                "session_id": linked_session,
                "source_push_id": push_id,
                "captured_at": push_time + timedelta(seconds=10),
            }
        )
        if p_idx <= 100:
            manifest_commits.append(
                {
                    "commit_sha": after_sha,
                    "repo": new_name,
                    "repository_provider": ForgeProvider.GITHUB.value,
                    "repository_host": "github.com",
                    "repository_id": repo_id,
                    "session_id": linked_session,
                }
            )

    ci_results = (
        CIResult.FAILED.value,
        CIResult.FAILED.value,
        CIResult.PASSED.value,
        CIResult.PASSED.value,
        CIResult.CANCELLED.value,
    )
    for ci_idx in range(1, 3001):
        p_idx = ((ci_idx - 1) % 1500) + 1
        repo_id, new_name, old_name = REPOS[p_idx % len(REPOS)]
        ci_time = BASE_TIME + timedelta(minutes=p_idx * 28 + (ci_idx // 1500) * 5 + 1)
        repo_name = (
            old_name
            if old_name is not None and ci_time < BASE_TIME + timedelta(days=10)
            else new_name
        )
        commit_sha = _sha(f"push-after-{repo_id}-{p_idx}")
        result = ci_results[ci_idx % len(ci_results)]
        wf = WORKFLOWS[ci_idx % len(WORKFLOWS)]
        run_id = f"run-{ci_idx:06d}"
        run_attempt = 1 if ci_idx % 4 != 0 else 2
        pr_num = (p_idx % 200) + 1 if ci_idx % 3 != 0 else None
        ci_rows.append(
            {
                "schema_version": 2,
                "repository_provider": ForgeProvider.GITHUB.value,
                "repository_host": "github.com",
                "repository_id": repo_id,
                "outcome_id": f"ci-{ci_idx:06d}",
                "org_id": ORG_ID,
                "provider": CIProvider.GITHUB_ACTIONS.value,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "repo": repo_name,
                "commit_sha": commit_sha,
                "branch": "main" if p_idx % 3 == 0 else f"feat-{p_idx % 50}",
                "result": result,
                "workflow_name": wf,
                "workflow_id": f"wf-{(ci_idx % len(WORKFLOWS)) + 1}",
                "workflow_path": f".github/workflows/wf-{(ci_idx % len(WORKFLOWS)) + 1}.yml",
                "run_url": f"https://github.com/{repo_name}/actions/runs/{ci_idx}",
                "provider_result": "failure" if result == "failed" else "success",
                "error_type": "test_failure" if result == "failed" else None,
                "reason": (
                    f"AssertionError in {FILES[ci_idx % len(FILES)]}"
                    if result == "failed"
                    else None
                ),
                "source_event_type": "workflow_run",
                "source_spec_version": "1",
                "source_event_id": f"evt-ci-{ci_idx:06d}",
                "pr_number": pr_num,
                "captured_at": ci_time,
                "raw": _serialize({"run_id": run_id, "conclusion": result}),
            }
        )
        if ci_idx <= 100:
            manifest_ci_runs.append(
                {
                    "provider": CIProvider.GITHUB_ACTIONS.value,
                    "run_id": run_id,
                    "run_attempt": run_attempt,
                    "repo": new_name,
                    "repository_provider": ForgeProvider.GITHUB.value,
                    "repository_host": "github.com",
                    "repository_id": repo_id,
                }
            )

    for m_idx in range(1, 401):
        repo_id, new_name, _ = REPOS[m_idx % len(REPOS)]
        m_time = BASE_TIME + timedelta(hours=m_idx * 1.7)
        pr_merge_rows.append(
            {
                "schema_version": 2,
                "repository_provider": ForgeProvider.GITHUB.value,
                "repository_host": "github.com",
                "repository_id": repo_id,
                "head_repository_provider": ForgeProvider.GITHUB.value,
                "head_repository_host": "github.com",
                "head_repository_id": repo_id,
                "merge_id": f"prm-{m_idx:04d}",
                "org_id": ORG_ID,
                "provider": ForgeProvider.GITHUB.value,
                "repo": new_name,
                "pr_number": m_idx,
                "head_repo": new_name,
                "head_ref": f"feat-{m_idx}",
                "head_sha": _sha(f"pr-head-{m_idx}"),
                "base_ref": "main",
                "base_sha": _sha(f"pr-base-{m_idx}"),
                "merge_commit_sha": _sha(f"pr-merge-{m_idx}"),
                "merged_at": m_time,
                "source_event_id": f"evt-prm-{m_idx:04d}",
                "captured_at": m_time + timedelta(seconds=5),
            }
        )

    for r_idx in range(1, 801):
        repo_id, new_name, _ = REPOS[r_idx % len(REPOS)]
        r_time = BASE_TIME + timedelta(minutes=r_idx * 50)
        pr_rev_rows.append(
            {
                "schema_version": 2,
                "repository_provider": ForgeProvider.GITHUB.value,
                "repository_host": "github.com",
                "repository_id": repo_id,
                "head_repository_provider": ForgeProvider.GITHUB.value,
                "head_repository_host": "github.com",
                "head_repository_id": repo_id,
                "revision_id": f"prr-{r_idx:04d}",
                "org_id": ORG_ID,
                "provider": ForgeProvider.GITHUB.value,
                "repo": new_name,
                "pr_number": (r_idx % 400) + 1,
                "head_repo": new_name,
                "head_ref": f"feat-{(r_idx % 400) + 1}",
                "head_sha": _sha(f"pr-rev-head-{r_idx}"),
                "base_ref": "main",
                "base_sha": _sha(f"pr-rev-base-{r_idx}"),
                "previous_head_sha": None,
                "source_event_id": f"evt-prr-{r_idx:04d}",
                "captured_at": r_time,
            }
        )

    q_targets = (
        [(FactTable.INFERENCE_CALLS.value, f"ic-{i:04d}-09") for i in range(1, 16)]
        + [
            (FactTable.DEVELOPER_DECISIONS.value, f"dec-{i:04d}-09")
            for i in range(1, 11)
        ]
        + [(FactTable.CI_OUTCOMES.value, f"ci-{i * 50:06d}") for i in range(1, 8)]
    )
    for q_idx, (ftable, fid) in enumerate(q_targets, start=1):
        q_time = BASE_TIME + timedelta(days=20, minutes=q_idx)
        quarantine_rows.append(
            {
                "quarantine_id": f"q-{q_idx:04d}",
                "org_id": ORG_ID,
                "fact_table": ftable,
                "fact_id": fid,
                "action": QuarantineAction.QUARANTINE.value,
                "reason": f"synthetic audit quarantine #{q_idx}",
                "recorded_at": q_time,
            }
        )
    for r_idx, (ftable, fid) in enumerate(q_targets[:8], start=1):
        r_time = BASE_TIME + timedelta(days=21, minutes=r_idx)
        quarantine_rows.append(
            {
                "quarantine_id": f"qr-{r_idx:04d}",
                "org_id": ORG_ID,
                "fact_table": ftable,
                "fact_id": fid,
                "action": QuarantineAction.RELEASE.value,
                "reason": f"synthetic audit release #{r_idx}",
                "recorded_at": r_time,
            }
        )

    with engine.begin() as conn:
        _bulk_insert(conn, sessions, session_rows)
        _bulk_insert(conn, inference_calls, call_rows)
        _bulk_insert(conn, inference_call_aliases, alias_rows)
        _bulk_insert(conn, developer_decisions, decision_rows)
        _bulk_insert(conn, edit_observations, edit_obs_rows)
        _bulk_insert(conn, rejected_edits, rejected_rows)
        _bulk_insert(conn, retry_linkages, retry_rows)
        _bulk_insert(conn, compute_allocations, compute_rows)
        _bulk_insert(conn, pushes, push_rows)
        _bulk_insert(conn, session_commit_observations, sco_rows)
        _bulk_insert(conn, ci_outcomes, ci_rows)
        _bulk_insert(conn, pull_request_merges, pr_merge_rows)
        _bulk_insert(conn, pull_request_revisions, pr_rev_rows)
        _bulk_insert(conn, repository_renames, rename_rows)
        _bulk_insert(conn, fact_quarantine, quarantine_rows)

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("VACUUM ANALYZE")
    engine.dispose()

    ci_failure_queries = []
    for idx in range(40):
        repo_id, repo_name, _ = REPOS[idx % len(REPOS)]
        start_day = (idx * 3) % 20
        span_days = 5 + (idx % 6)
        c_after = (BASE_TIME + timedelta(days=start_day)).isoformat()
        c_before = (BASE_TIME + timedelta(days=start_day + span_days)).isoformat()
        entry: dict[str, object] = {
            "repo": repo_name,
            "captured_after": c_after,
            "captured_before": c_before,
            "result": "failed" if idx % 3 != 0 else "passed",
            "limit": 20 if idx % 2 == 0 else 50,
        }
        if idx % 4 == 1:
            entry["workflow_name"] = WORKFLOWS[idx % len(WORKFLOWS)]
        ci_failure_queries.append(entry)

    grant_sessions = manifest_sessions[:GRANT_SESSION_COUNT]
    context_discover_queries = []
    for idx in range(32):
        kw_a = KEYWORDS[idx % len(KEYWORDS)]
        kw_b = KEYWORDS[(idx * 5 + 3) % len(KEYWORDS)]
        payload: dict[str, object] = {
            "schema_version": 1,
            "query": f"{kw_a} {kw_b} latency boundary",
            "max_bytes": 16384,
        }
        if idx % 3 == 0:
            c = manifest_commits[idx % len(manifest_commits)]
            payload["commit"] = {
                "repository_provider": c["repository_provider"],
                "repository_host": c["repository_host"],
                "repository_id": c["repository_id"],
                "commit_sha": c["commit_sha"],
            }
        context_discover_queries.append(payload)

    context_selected_queries = []
    for idx in range(32):
        sid = grant_sessions[idx % len(grant_sessions)]
        kw_a = KEYWORDS[idx % len(KEYWORDS)]
        kw_b = KEYWORDS[(idx * 3 + 1) % len(KEYWORDS)]
        context_selected_queries.append(
            {
                "schema_version": 1,
                "session_id": sid,
                "query": f"{kw_a} {kw_b} router",
                "max_bytes": 16384,
            }
        )

    report_windows = []
    for idx in range(16):
        start_day = idx
        span_days = 3 + (idx % 5)
        c_start = (BASE_TIME + timedelta(days=start_day)).isoformat()
        c_end = (BASE_TIME + timedelta(days=start_day + span_days)).isoformat()
        report_windows.append(
            {
                "cohort_start": c_start,
                "cohort_end": c_end,
                "as_of": AS_OF_END.isoformat(),
            }
        )

    evidence_reads = []
    for idx, item in enumerate(manifest_evidence_calls[:100]):
        sid = item["session_id"]
        cid = item["inference_call_id"]
        refs = [
            {
                "inference_call_id": cid,
                "side": "input",
                "message_index": 0,
                "part_index": 0,
            },
            {
                "inference_call_id": cid,
                "side": "output",
                "message_index": 0,
                "part_index": 1,
            },
            {
                "inference_call_id": cid,
                "side": "output",
                "message_index": 0,
                "part_index": 2,
            },
        ]
        if idx % 2 == 0:
            refs.append(
                {
                    "inference_call_id": cid,
                    "side": "input",
                    "message_index": 1,
                    "part_index": 0,
                }
            )
        evidence_reads.append(
            {
                "schema_version": 1,
                "session_id": sid,
                "references": refs,
            }
        )

    manifest = {
        "org_id": ORG_ID,
        "as_of_end": AS_OF_END.isoformat(),
        "grant_session_ids": grant_sessions,
        "sessions": manifest_sessions[:100]
        + ["sess-0225", "sess-0240", "sess-unknown-1"],
        "evidence_calls": manifest_evidence_calls[:100],
        "evidence_reads": evidence_reads,
        "commits": manifest_commits[:100],
        "ci_runs": manifest_ci_runs[:100],
        "ci_failure_queries": ci_failure_queries,
        "context_discover_queries": context_discover_queries,
        "context_selected_queries": context_selected_queries,
        "report_windows": report_windows,
        "row_counts": {
            "sessions": len(session_rows),
            "inference_calls": len(call_rows),
            "inference_call_aliases": len(alias_rows),
            "developer_decisions": len(decision_rows),
            "edit_observations": len(edit_obs_rows),
            "rejected_edits": len(rejected_rows),
            "retry_linkages": len(retry_rows),
            "compute_allocations": len(compute_rows),
            "pushes": len(push_rows),
            "session_commit_observations": len(sco_rows),
            "ci_outcomes": len(ci_rows),
            "pull_request_merges": len(pr_merge_rows),
            "pull_request_revisions": len(pr_rev_rows),
            "repository_renames": len(rename_rows),
            "fact_quarantine": len(quarantine_rows),
        },
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed deterministic perf database.")
    parser.add_argument(
        "--admin-url",
        default="postgresql+psycopg://postgres@127.0.0.1:55432/postgres",
    )
    parser.add_argument("--database", default="sediment_perf")
    parser.add_argument("--manifest", default="perf/manifest.json")
    args = parser.parse_args()

    target_url = _ensure_database(args.admin_url, args.database)
    manifest = seed(target_url, Path(args.manifest))
    print(f"Seeded {args.database}: {json.dumps(manifest['row_counts'])}")


if __name__ == "__main__":
    main()
