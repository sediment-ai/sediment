# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed operational cohort with independently scaled supporting populations."""

import argparse
import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

from sediment_core import (
    CIResult,
    PullRequestMerge,
    FactStore,
    InferenceMessage,
    ToolCallPart,
)
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.store import OperationalReportLimitExceeded
from sediment_derive.mirror import MirrorManager
from sediment_export.accepted_work_lifecycle import (
    generate_accepted_work_lifecycle_report,
    lifecycle_report_payload,
)
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    base_model_report_payload,
    generate_operational_model_report,
)
from sqlalchemy import create_engine, event

from scripts.release_rehearsal import scratch_database

from .capacity import instrument, stats
from .capacity_capture import ORG, expected
from .capacity_metrics import phase
from .capacity_storage import ci_history, history, training_fixture
from .capacity_workload import START, payloads

GROWTH = {
    "ci": """INSERT INTO ci_outcomes
(repository_provider,repository_host,repository_id,schema_version,outcome_id,org_id,
 provider,run_id,repo,commit_sha,branch,result,workflow_name,captured_at,raw)
SELECT 'github','github.com','123',2,k,org_id,'github_actions',k,'synthetic/unrelated',sha,'main','passed','""',t,'{}' FROM h""",
    "push": """INSERT INTO pushes
(schema_version,repository_provider,repository_host,repository_id,push_id,org_id,
 provider,repo,clone_url,ref,before_sha,after_sha,forced,captured_at)
SELECT 2,'github','github.com','123',k,org_id,'github','synthetic/unrelated','""','refs/heads/main',repeat('0',40),sha,false,t FROM h""",
    "notes": """INSERT INTO session_commit_observations
(repository_provider,repository_host,repository_id,schema_version,observation_id,
 org_id,repo,commit_sha,session_id,source_push_id,captured_at)
SELECT 'github','github.com','520',2,k,org_id,'synthetic/tasks',sha,'prior-0','push-520',t FROM h""",
    "decisions": """INSERT INTO developer_decisions
(decision_id,org_id,session_id,agent_harness,file_path,
 accepted,explicit,interaction_mode,call_id,occurred_at,captured_at,raw)
SELECT k,org_id,'prior-0','claude-code','test.py',true,true,'agent',k,t,t,'{}' FROM h""",
    "edits": """INSERT INTO edit_observations
(observation_id,org_id,session_id,agent_harness,file_path,call_id,
 applied_text,observed_file_text,occurred_at,captured_at,raw)
SELECT k,org_id,'prior-0','claude-code','test.py',k,'a','b',t,t,'{}' FROM h""",
}
GROWTH["repos"] = (
    GROWTH["ci"]
    .replace("'123'", "(1000+i%100)::text")
    .replace("'synthetic/unrelated'", "'synthetic/r'||(i%100)")
)

GROWTH["distinct_repos"] = GROWTH["repos"].replace("i%100", "i")
GROWTH["late_push"] = GROWTH["push"].replace(
    "false,t FROM", "false,t+interval '75 days' FROM"
)
GROWTH["same_commit"] = GROWTH["notes"].replace(
    "sha,'prior-0','push-520',t",
    """(SELECT after_sha FROM pushes WHERE push_id='push-520'),
'other-'||i,'push-520',t+interval '60 days'""",
)
GROWTH["forks"] = """INSERT INTO pull_request_revisions
(schema_version,repository_provider,repository_host,repository_id,head_repository_provider,
 head_repository_host,head_repository_id,revision_id,org_id,provider,repo,pr_number,
 head_repo,head_ref,head_sha,base_ref,base_sha,captured_at)
SELECT 2,'github','github.com','900','github','github.com',(1000+i)::text,k,org_id,
 'github','synthetic/unrelated',i,'fork/r'||i,'topic',sha,'main',repeat('a',40),t FROM h"""


def populate(store, root, *, collision=False):
    calls = [expected(p, 0, i) for i, p in enumerate(payloads(0, 10))]
    prior = next(history(1))
    if collision:
        prior = prior.model_copy(
            update={
                "output_messages": [
                    InferenceMessage(
                        role="assistant",
                        parts=[ToolCallPart(id=calls[1].model_call_id, name="edit")],
                    )
                ]
            }
        )
    for call in [*calls, prior]:
        store.store_inference_call(call)
    head = training_fixture(store, calls[0], root, 1)
    store.store_pull_request_merge(
        PullRequestMerge(
            org_id=ORG,
            merge_id="joined-520",
            provider="github",
            repo="synthetic/tasks",
            repository_provider="github",
            repository_host="github.com",
            repository_id="520",
            pr_number=1,
            head_repo="synthetic/tasks",
            head_repository_provider="github",
            head_repository_host="github.com",
            head_repository_id="520",
            head_ref="topic",
            head_sha=head,
            base_ref="main",
            base_sha="0" * 40,
            merge_commit_sha=head,
            merged_at=START + timedelta(minutes=5),
            captured_at=START + timedelta(minutes=5),
        )
    )
    for attempt, result in enumerate(("failed", "passed"), 1):
        store.store_ci_outcome(
            next(ci_history(1)).model_copy(
                update=dict(
                    outcome_id=f"selected-{attempt}",
                    repository_id="520",
                    repo="synthetic/tasks",
                    commit_sha=head,
                    run_attempt=attempt,
                    pr_number=1,
                    result=CIResult(result),
                    captured_at=START + timedelta(hours=attempt),
                )
            )
        )


def grow(engine, name, n):
    with engine.begin() as conn:
        if name in GROWTH:
            conn.exec_driver_sql(
                """WITH h AS (SELECT i,'old-'||i k,%s::text org_id,lpad(to_hex(i),40,'0') sha,
            %s::timestamptz t FROM generate_series(1,%s) i) """
                + GROWTH[name].replace("%", "%%"),
                (ORG, START - timedelta(days=60), n),
            )
        conn.exec_driver_sql("ANALYZE")


def examined(node):
    own = 0
    if node.get("Relation Name") and node["Node Type"] != "Bitmap Index Scan":
        own = node["Actual Loops"] * (
            node["Actual Rows"]
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0)
        )
    return own + sum(map(examined, node.get("Plans", [])))


def measure(engine, run):
    queries = []
    metrics = {}
    stats.counts = Counter()

    def record(conn, cursor, statement, params, *args):
        queries.append((statement, params))

    event.listen(engine, "after_cursor_execute", record)
    try:
        with phase(metrics):
            start = time.perf_counter()
            try:
                payload = run()
                if "accepted_work" in payload:
                    work = payload["accepted_work"]
                    metrics["linked"] = work["ci_linked"]["count"]
                    metrics["passed"] = work["ci_passed"]
                metrics["sha256"] = hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).hexdigest()
            except OperationalReportLimitExceeded as exc:
                metrics["refused"] = str(exc)
            metrics["ms"] = round(1000 * (time.perf_counter() - start), 2)
    finally:
        event.remove(engine, "after_cursor_execute", record)
    metrics["fetches"] = stats.counts["fetches"]
    if "sha256" in metrics and not metrics["fetches"]:
        raise ValueError("missing server cursor measurements")
    metrics["rows"] = stats.counts["rows"]
    del stats.counts
    plans = []
    with engine.connect() as conn:
        for sql, params in queries:
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                plans.append(
                    conn.exec_driver_sql(
                        "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params
                    ).scalar_one()[0]
                )
    metrics.update(
        statements=len(queries), examined=sum(examined(p["Plan"]) for p in plans)
    )
    return metrics, plans


def reports(store, root, *, lag_days=1):
    args = store, MirrorManager(str(root / "mirrors")), ORG
    scope = OperationalReportScope(
        START, START + timedelta(hours=1), START + timedelta(days=lag_days)
    )
    return {
        "model": lambda: base_model_report_payload(
            generate_operational_model_report(*args, scope).result
        ),
        "lifecycle": lambda: lifecycle_report_payload(
            generate_accepted_work_lifecycle_report(*args, scope=scope)
        ),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--count", type=int, default=50001)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    args.directory.mkdir(parents=True, exist_ok=True)
    reference = {}
    failures = []
    for name in ["control", "late_control", "collision", *GROWTH]:
        with (
            scratch_database(os.environ["SEDIMENT_TEST_DATABASE_URL"]) as url,
            tempfile.TemporaryDirectory() as path,
        ):
            upgrade_database(url)
            engine = create_engine(url)
            instrument(engine, {})
            try:
                with engine.connect() as conn:
                    if (
                        not conn.exec_driver_sql("SHOW server_version")
                        .scalar_one()
                        .startswith("17.")
                    ):
                        raise ValueError("Use PostgreSQL 17")
                store = FactStore(engine)
                populate(store, Path(path), collision=name == "collision")
                grow(engine, name, args.count)
                lag = 60 if name in ("late_control", "late_push") else 1
                for report, run in reports(store, Path(path), lag_days=lag).items():
                    metrics, plans = measure(engine, run)
                    digest = metrics.get("sha256")
                    if name in ("control", "late_control"):
                        reference[report, lag] = digest
                    matches = digest == reference[report, lag]
                    expected = int(name != "collision")
                    bad_ci = report == "lifecycle" and (
                        metrics.get("linked"),
                        metrics.get("passed"),
                    ) != (expected, expected)
                    if not digest or bad_ci or matches != (name != "collision"):
                        failures.append((name, report))
                    print(name, report, json.dumps(metrics), flush=True)
                    (args.directory / f"{name}-{report}.json").write_text(
                        json.dumps(
                            dict(
                                history=args.count if name in GROWTH else 0,
                                metrics=metrics,
                                plans=plans,
                            )
                        )
                    )
            finally:
                engine.dispose()
    if failures:
        raise SystemExit(f"Refusal or unexpected report payload: {failures}")


if __name__ == "__main__":
    main()
