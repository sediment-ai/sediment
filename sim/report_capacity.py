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


GROWTH["inactive_baseline"] = GROWTH["push"].replace(
    "false,t FROM", "false,t+interval '50 days' FROM"
)
GROWTH["candidate_forks"] = """INSERT INTO pull_request_merges
(schema_version,repository_provider,repository_host,repository_id,head_repository_provider,
 head_repository_host,head_repository_id,merge_id,org_id,provider,repo,pr_number,
 head_repo,head_ref,head_sha,base_ref,base_sha,captured_at,merged_at,merge_commit_sha)
SELECT 2,'github','github.com','123','github','github.com',(1000+i)::text,k,org_id,
 'github','synthetic/unrelated',i,'fork/r'||i,'topic',sha,'main',repeat('a',40),t,t,sha FROM h"""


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
        if name == "candidate_forks":
            conn.exec_driver_sql(
                """INSERT INTO pushes
(schema_version,repository_provider,repository_host,repository_id,push_id,org_id,
 provider,repo,clone_url,ref,before_sha,after_sha,forced,captured_at)
VALUES (2,'github','github.com','123','candidate',%s,'github','synthetic/unrelated',
'""','refs/heads/main',repeat('0',40),repeat('a',40),false,%s)""",
                (ORG, START),
            )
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
                elif "rows" in payload:
                    (row,) = payload["rows"]
                    metrics.update(
                        linked=row["ci_linked"],
                        passed=row["ci_passed"],
                        accepted=row["explicit_accepts"],
                    )
                else:
                    metrics["notes"] = payload["notes"]
                metrics["sha256"] = hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).hexdigest()
            except OperationalReportLimitExceeded as exc:
                metrics["refused"] = str(exc)
            metrics["ms"] = round(1000 * (time.perf_counter() - start), 2)
    finally:
        event.remove(engine, "after_cursor_execute", record)
    metrics["fetches"] = stats.counts["fetches"]
    if "sha256" in metrics and "notes" not in metrics and not metrics["fetches"]:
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


class MeasuredMirrors(MirrorManager):
    peak_locks = 0

    def read_repository_snapshot(self, keys):
        keys = set(keys)
        self.peak_locks = max(self.peak_locks, len(keys))
        return super().read_repository_snapshot(keys)


def reports(store, root, *, lag_days=1, historical=False, reuse=False, mirrors=None):
    args = store, mirrors or MirrorManager(str(root / "mirrors")), ORG
    end = START + timedelta(days=lag_days)
    scope = (
        None
        if historical
        else OperationalReportScope(START, START + timedelta(hours=1), end)
    )
    context = None
    if reuse:
        empty = OperationalReportScope(
            START + timedelta(hours=6), START + timedelta(hours=7), end
        )
        context = generate_operational_model_report(*args, empty).repository_context
    return {
        "model": lambda: base_model_report_payload(
            generate_operational_model_report(
                *args, scope, now=end, repository_context=context
            ).result
        ),
        "lifecycle": lambda: lifecycle_report_payload(
            generate_accepted_work_lifecycle_report(
                *args, scope=scope, as_of=end, repository_context=context
            )
        ),
    }


def valid_report(report, metrics, collision, digest):
    accepted = int(not collision)
    expected = 1 if report == "model" else accepted
    return (
        metrics.get("sha256") == digest
        and metrics.get("linked") == metrics.get("passed") == expected
        and (report != "model" or metrics.get("accepted") == accepted)
    )


def note_probes(engine, store, count):
    """Vary overlapping commit windows independently from unrelated Session activity."""
    grow(engine, "notes", count)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """INSERT INTO inference_calls
(schema_version,inference_call_id,org_id,session_id,gateway_provider,input_messages,
 output_messages,call_alias_count,observed_at,raw)
SELECT 1,'old-'||i,%s,'prior-'||i,'litellm','[]','[]',0,%s,'{}'
FROM generate_series(1,2000) i""",
            (ORG, START - timedelta(days=1)),
        )
        conn.exec_driver_sql("ANALYZE")

    def probe(windows):
        with store.read_snapshot() as snapshot:
            return {
                "notes": len(
                    snapshot.report_share_notes(
                        ORG, windows, START + timedelta(days=1), 50000
                    )
                )
            }

    for size in (1, 100, 1000):
        windows = {
            (("github", "github.com", "520"), f"{i:040x}"): {
                (START - timedelta(days=7), START + timedelta(minutes=10))
            }
            for i in range(size)
        }
        yield size, measure(engine, lambda windows=windows: probe(windows))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--count", type=int, default=50001)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    args.directory.mkdir(parents=True, exist_ok=True)
    reference = json.loads(
        Path(__file__).with_name("report-reference.json").read_text()
    )
    failures = []
    for name in [
        "control",
        "late_control",
        "collision",
        "history",
        "reuse",
        *GROWTH,
        "overlap",
    ]:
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
                if name == "overlap":
                    for size, (metrics, plans) in note_probes(
                        engine, store, args.count
                    ):
                        print(name, size, json.dumps(metrics), flush=True)
                        if metrics.get("notes") != 0 or metrics["examined"] > 10 * (
                            args.count + 2010
                        ):
                            failures.append((name, size))
                        (args.directory / f"overlap-{size}.json").write_text(
                            json.dumps(
                                dict(history=args.count, metrics=metrics, plans=plans)
                            )
                        )
                    continue
                count = 300 if name == "candidate_forks" else args.count
                grow(engine, name, count)
                lag = 60 if name in ("late_control", "late_push") else 1
                historical = name in ("history", "reuse")
                control = (
                    "history"
                    if historical
                    else "late_control"
                    if lag == 60
                    else "collision"
                    if name == "collision"
                    else "control"
                )
                mirrors = MeasuredMirrors(str(Path(path) / "mirrors"))
                for report, run in reports(
                    store,
                    Path(path),
                    lag_days=lag,
                    historical=historical,
                    reuse=name == "reuse",
                    mirrors=mirrors,
                ).items():
                    mirrors.peak_locks = 0
                    metrics, plans = measure(engine, run)
                    metrics["peak_locks"] = mirrors.peak_locks
                    if not valid_report(
                        report, metrics, name == "collision", reference[control][report]
                    ) or (name == "candidate_forks" and mirrors.peak_locks > 2):
                        failures.append((name, report))
                    print(name, report, json.dumps(metrics), flush=True)
                    (args.directory / f"{name}-{report}.json").write_text(
                        json.dumps(
                            dict(
                                history=count if name in GROWTH else 0,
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
