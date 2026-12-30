# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed operational cohort with independently scaled supporting populations."""

import argparse
import hashlib
import json
import re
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
)
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.store import OperationalReportLimitExceeded
from sediment_derive.mirror import MirrorManager
from sediment_export.accepted_work_lifecycle import (
    generate_accepted_work_lifecycle_report,
    lifecycle_report_payload,
)
from sediment_export.merge_retention_report import (
    generate_merge_retention_report_result,
)
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    base_model_report_payload,
    derive_model_report_attribution_share,
    generate_operational_model_report,
)
from sqlalchemy import event

from scripts.release_rehearsal import scratch_database

from .capacity import instrument, stats
from .capacity_capture import ORG, expected
from .capacity_metrics import phase
from .capacity_storage import create_engine, ci_history, history, training_fixture
from .capacity_workload import START, payloads

# ``<id>`` stands for the key interned for that Repository ID.
GROWTH = {
    "ci": """INSERT INTO ci_outcomes
(repository_pk,outcome_id,org_id,
 provider,run_id,repo,commit_sha,branch,result,workflow_name,captured_at,raw,attestation)
SELECT <'123'>,k,org_id,'github_actions',k,'synthetic/unrelated',sha,'main','passed','',t,'{}','ci_integration' FROM h""",
    "push": """INSERT INTO pushes
(repository_pk,push_id,org_id,
 repo,clone_url,ref,before_sha,after_sha,forced,captured_at,commit_coverage)
SELECT <'123'>,k,org_id,'synthetic/unrelated','','refs/heads/main',NULL,sha,false,t,'unknown' FROM h""",
    "notes": """INSERT INTO session_commit_observations
(repository_pk,observation_id,
 org_id,repo,commit_sha,session_id,attestation,captured_at)
SELECT <'520'>,k,org_id,'synthetic/tasks',sha,'prior-0','client_self_asserted',t FROM h""",
    "decisions": """INSERT INTO developer_decisions
(decision_id,org_id,session_id,agent_harness,file_path,
 verdict_kind,interaction_mode,call_ref_kind,call_ref_id,occurred_at,captured_at,raw)
SELECT k,org_id,'prior-0','claude-code','test.py','explicit_accept','agent','tool_call',k,t,t,'{}' FROM h""",
    "edits": """INSERT INTO edit_observations
(observation_id,org_id,session_id,agent_harness,file_path,call_ref_kind,call_ref_id,
 operation,applied_text,observed_file_text,context_coverage,occurred_at,captured_at,raw)
SELECT k,org_id,'prior-0','claude-code','test.py','tool_call',k,'replace','a','b','unknown',t,t,'{}' FROM h""",
}
GROWTH["repos"] = (
    GROWTH["ci"]
    .replace("'123'", "(1000+i%100)::text")
    .replace("'synthetic/unrelated'", "'synthetic/r'||(i%100)")
)

GROWTH["distinct_repos"] = GROWTH["repos"].replace("i%100", "i")
GROWTH["late_push"] = GROWTH["push"].replace(
    "false,t,'unknown' FROM", "false,t+interval '75 days','unknown' FROM"
)
GROWTH["same_commit"] = GROWTH["notes"].replace(
    "sha,'prior-0','client_self_asserted',t",
    """(SELECT after_sha FROM pushes WHERE push_id='push-520'),
'other-'||i,'client_self_asserted',t+interval '60 days'""",
)
GROWTH["forks"] = """INSERT INTO pull_request_revisions
(repository_pk,head_repository_pk,
 revision_id,org_id,repo,pr_number,
 head_repo,head_ref,head_sha,base_ref,base_sha,captured_at)
SELECT <'900'>,<(1000+i)::text>,k,org_id,
 'synthetic/unrelated',i,'fork/r'||i,'topic',sha,'main',repeat('a',40),t FROM h"""


GROWTH["inactive_baseline"] = GROWTH["push"].replace(
    "false,t,'unknown' FROM", "false,t+interval '50 days','unknown' FROM"
)
GROWTH["candidate_forks"] = """INSERT INTO pull_request_merges
(repository_pk,head_repository_pk,
 merge_id,org_id,repo,pr_number,
 head_repo,head_ref,head_sha,base_ref,base_sha,captured_at,merged_at,merge_commit_sha)
SELECT <'123'>,<(1000+i)::text>,k,org_id,
 'synthetic/unrelated',i,'fork/r'||i,'topic',sha,'main',repeat('a',40),t,t,sha FROM h"""


GROWTH["unscored_baseline"] = GROWTH["inactive_baseline"]
GROWTH["linked_revisions"] = (
    GROWTH["forks"]
    .replace("'900'", "'520'")
    .replace("'synthetic/unrelated',i", "'synthetic/tasks',1")
)
GROWTH["unlinked_calls"] = """INSERT INTO inference_calls
(inference_call_id,org_id,session_id,gateway_provider,input_messages,
 output_messages,observed_at,captured_at,raw)
SELECT k,org_id,'unrelated-'||i,'litellm','[]','[]',t+interval '55 days',t+interval '55 days','{}' FROM h"""
GROWTH["one_day_calls"] = GROWTH["unlinked_calls"].replace("55 days", "59 days")
GROWTH["future_calls"] = GROWTH["unlinked_calls"].replace("55 days", "61 days 1 second")


def populate(store, root, *, collision=False):
    calls = [expected(p, 0, i) for i, p in enumerate(payloads(0, 10))]
    prior = next(history(1))
    if collision:
        prior = prior.model_copy(
            # A second owner of the accepted decision's reference.
            update={
                "session_id": calls[1].session_id,
                "output_messages": calls[1].output_messages,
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
                    pr_numbers=[1],
                    result=CIResult(result),
                    captured_at=START + timedelta(hours=attempt),
                )
            )
        )


ROWS = """WITH h AS (SELECT i,'old-'||i k,%s::text org_id,lpad(to_hex(i),40,'0') sha,
%s::timestamptz t FROM generate_series(1,%s) i) """


def grow(engine, name, n):
    with engine.begin() as conn:
        if name == "distinct_repos":
            conn.exec_driver_sql("ANALYZE repositories")
        for repository_id in {"'123'", *re.findall(r"<(.+?)>", GROWTH.get(name, ""))}:
            conn.exec_driver_sql(
                ROWS
                + f"""INSERT INTO repositories (org_id,provider,host,provider_repository_id)
SELECT DISTINCT org_id,'github','github.com',{repository_id} FROM h
ON CONFLICT DO NOTHING""".replace("%", "%%"),
                (ORG, START, n),
            )
        if name == "future_calls":
            conn.exec_driver_sql(
                """INSERT INTO pushes
(repository_pk,push_id,org_id,
 repo,clone_url,ref,before_sha,after_sha,forced,captured_at,commit_coverage)
SELECT repository_pk,'at-cutoff',org_id,
 repo,clone_url,'refs/heads/again',before_sha,after_sha,forced,%s,commit_coverage
FROM pushes WHERE org_id=%s AND push_id='push-520'""",
                (START + timedelta(days=1), ORG),
            )
        if name in ("candidate_forks", "unscored_baseline"):
            conn.exec_driver_sql(
                """INSERT INTO pushes
(repository_pk,push_id,org_id,
 repo,clone_url,ref,before_sha,after_sha,forced,captured_at,commit_coverage)
VALUES ((SELECT repository_pk FROM repositories WHERE org_id=%s AND provider='github' AND host='github.com' AND provider_repository_id='123'),'candidate',%s,'synthetic/unrelated',
'','refs/heads/main',NULL,repeat('a',40),false,%s,'unknown')""",
                (ORG, ORG, START),
            )
        if name in GROWTH:
            statement = ROWS + re.sub(
                r"<(.+?)>",
                r"""(SELECT repository_pk FROM repositories r
 WHERE r.org_id=h.org_id AND r.provider='github' AND r.host='github.com'
 AND r.provider_repository_id=\1)""",
                GROWTH[name],
            ).replace("%", "%%")
            if name == "distinct_repos":
                import warnings

                for step in ("initial", "cached", "analyzed"):
                    if step == "analyzed":
                        conn.exec_driver_sql("ANALYZE repositories")
                    with conn.begin_nested() as sample:
                        plan = conn.exec_driver_sql(
                            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement,
                            (ORG, START - timedelta(days=60), 200),
                        ).scalar_one()[0]
                        sample.rollback()
                    warnings.warn(f"repository load {step}: {plan}", stacklevel=2)
            conn.exec_driver_sql(statement, (ORG, START - timedelta(days=60), n))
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


def intermediate_rows(node):
    own = 0 if node.get("Relation Name") else node["Actual Rows"] * node["Actual Loops"]
    return own + sum(map(intermediate_rows, node.get("Plans", [])))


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
                    metrics.update(payload)
                metrics["sha256"] = hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).hexdigest()
            except OperationalReportLimitExceeded as exc:
                metrics["refused"] = str(exc)
            metrics["ms"] = round(1000 * (time.perf_counter() - start), 2)
    finally:
        event.remove(engine, "after_cursor_execute", record)
    metrics["fetches"] = stats.counts["fetches"]
    if "linked" in metrics and not metrics["fetches"]:
        raise ValueError("missing server cursor measurements")
    metrics["rows"] = stats.counts["rows"]
    del stats.counts
    plans = []
    with engine.connect() as conn:
        for sql, params in queries:
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                plans.append(
                    conn.exec_driver_sql(
                        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params
                    ).scalar_one()[0]
                )
    metrics.update(
        statements=len(queries),
        examined=sum(examined(p["Plan"]) for p in plans),
        intermediate=sum(intermediate_rows(p["Plan"]) for p in plans),
        temp_blocks_written=sum(p["Plan"]["Temp Written Blocks"] for p in plans),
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


def context_probes(store, root):
    args = store, MirrorManager(str(root / "mirrors")), ORG
    end = START + timedelta(days=60)
    empty = OperationalReportScope(end - timedelta(hours=1), end, end)
    context = generate_operational_model_report(*args, empty).repository_context

    def retention():
        result = generate_merge_retention_report_result(
            *args, as_of=end, repository_context=context
        )
        return {
            "scored": result.report.scored_rows,
            "joined": result.report.candidates_joined_to_merge,
        }

    def share():
        rows, _ = derive_model_report_attribution_share(
            *args, now=end, repository_context=context
        )
        return {"repositories": len(rows)}

    return {
        "retention": (retention, {"scored": 2, "joined": 2}),
        "share": (share, {"repositories": 1}),
    }


def measure_notes(engine, store, windows):
    def probe():
        with store.read_snapshot() as snapshot:
            notes = snapshot.report_share_notes(
                ORG, windows, START + timedelta(days=1), 50000
            )
            return {
                "notes": sorted(
                    (n.observation_id, n.commit_sha, n.session_id) for n in notes
                )
            }

    return measure(engine, probe)


def note_probes(engine, store, count):
    """Positive matches at both ends of a batch, with many ineligible edges."""
    (source,) = store.read_session_commit_observations(ORG)
    grow(engine, "notes", count)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """INSERT INTO inference_calls
(inference_call_id,org_id,session_id,gateway_provider,input_messages,
 output_messages,observed_at,captured_at,raw)
SELECT 'old-'||i,%s,'prior-'||i,'litellm','[]','[]',%s,%s,'{}'
FROM generate_series(1,2000) i""",
            (ORG, START - timedelta(days=1), START - timedelta(days=1)),
        )
    positives = []
    for index in (0, 99, 999):
        sha = f"{index:040x}"
        identifier = f"positive-{index}"
        store.store_session_commit_observation(
            source.model_copy(update={"observation_id": identifier, "commit_sha": sha})
        )
        positives.append((identifier, sha, source.session_id))
    with engine.begin() as conn:
        conn.exec_driver_sql("ANALYZE")
    for hits, size in enumerate((1, 100, 1000), 1):
        windows = {
            (("github", "github.com", "520"), f"{i:040x}"): {
                (START - timedelta(days=7), START + timedelta(minutes=10))
            }
            for i in range(size)
        }
        metrics, plans = measure_notes(engine, store, windows)
        metrics["expected_notes"] = positives[:hits]
        yield size, (metrics, plans)


def repeated_probes(engine, store, count):
    (source,) = store.read_session_commit_observations(ORG)
    grow(engine, "same_commit", count)
    for size in (1, 50, 200):
        windows = {
            (("github", "github.com", "520"), source.commit_sha): {
                (
                    START - timedelta(days=7) + timedelta(seconds=i),
                    START + timedelta(minutes=10, seconds=i),
                )
                for i in range(size)
            }
        }
        metrics, plans = measure_notes(engine, store, windows)
        metrics["expected_notes"] = [
            (source.observation_id, source.commit_sha, source.session_id)
        ]
        yield size, (metrics, plans)


def valid_notes(metrics, count):
    return (
        metrics.get("notes") == metrics["expected_notes"]
        and metrics["examined"] <= 10 * (count + 2010)
        and metrics["intermediate"] <= 20 * (count + 2010)
    )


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
        "contexts",
        "overlap",
        "repeated",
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
                if name == "contexts":
                    for report, (run, expectation) in context_probes(
                        store, Path(path)
                    ).items():
                        metrics, plans = measure(engine, run)
                        if any(metrics.get(k) != v for k, v in expectation.items()):
                            failures.append((name, report))
                        (args.directory / f"{name}-{report}.json").write_text(
                            json.dumps(dict(history=0, metrics=metrics, plans=plans))
                        )
                    continue
                if name in ("overlap", "repeated"):
                    probe = note_probes if name == "overlap" else repeated_probes
                    count = args.count if name == "overlap" else min(5001, args.count)
                    for size, (metrics, plans) in probe(engine, store, count):
                        print(name, size, json.dumps(metrics), flush=True)
                        if not valid_notes(metrics, count):
                            failures.append((name, size))
                        (args.directory / f"{name}-{size}.json").write_text(
                            json.dumps(
                                dict(history=count, metrics=metrics, plans=plans)
                            )
                        )
                    continue
                count = (
                    300
                    if name in ("candidate_forks", "linked_revisions")
                    else args.count
                )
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
                    if (
                        not valid_report(
                            report,
                            metrics,
                            name == "collision",
                            reference[control][report],
                        )
                        or (name == "candidate_forks" and mirrors.peak_locks > 2)
                        or (name == "linked_revisions" and mirrors.peak_locks > 1)
                    ):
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
