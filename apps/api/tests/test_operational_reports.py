# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded operational-report application service tests."""

from datetime import UTC, datetime, timedelta

import pytest
from sediment_core import ForgeProvider, Push, SessionCommitObservation
from sediment_derive import MirrorManager
from sediment_export.operational_scope import OperationalReportScope


@pytest.mark.parametrize("entry_point", ["scoped", "rows", "result"])
def test_model_report_generators_keep_direct_decisions_and_fates_without_commits(
    postgres_store, tmp_path, entry_point
):
    from sediment_api.services.operational_reports import (
        generate_operational_model_report,
    )
    from sediment_core import (
        AgentHarness,
        DeveloperDecision,
        EditObservation,
        FactTable,
        GatewayProvider,
        InferenceCall,
        InferenceMessage,
        InteractionMode,
        ToolCallPart,
    )
    from sediment_export.outcome_report import (
        generate_model_report,
        generate_model_report_result,
    )

    end = datetime.now(UTC)
    occurred = end - timedelta(days=20)
    call = InferenceCall(
        org_id="acme",
        session_id="session",
        inference_call_id="inference",
        gateway_provider=GatewayProvider.LITELLM,
        model="model-a",
        input_messages=[],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[ToolCallPart(id="tool", name="Edit", arguments={})],
            )
        ],
        observed_at=occurred,
    )
    decisions = [
        DeveloperDecision(
            org_id="acme",
            session_id="session",
            call_id="tool",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="a.py",
            accepted=accepted,
            explicit=True,
            interaction_mode=InteractionMode.AGENT,
            occurred_at=occurred + timedelta(seconds=index),
            captured_at=occurred,
        )
        for index, accepted in enumerate((True, False))
    ]
    observation = EditObservation(
        org_id="acme",
        session_id="session",
        call_id="tool",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="a.py",
        applied_text="def answer(): return 42",
        observed_file_text="def answer(): return 42",
        external_lines_added=1,
        external_lines_removed=0,
        occurred_at=occurred,
        captured_at=occurred,
    )
    postgres_store.store_inference_call(call)
    for decision in decisions:
        postgres_store.store_decision(decision)
    postgres_store.store_edit_observation(observation)
    mirrors = MirrorManager(tmp_path / "mirrors")

    def build():
        if entry_point == "scoped":
            report = generate_operational_model_report(
                postgres_store,
                mirrors,
                "acme",
                OperationalReportScope.trailing_days(30, as_of=end),
            )
            assert report.attributed_completions == []
            assert report.result.abandonment.negative_completions == 0
            return report.result.rows[0]
        if entry_point == "rows":
            return generate_model_report(postgres_store, mirrors, "acme")[0]
        return generate_model_report_result(postgres_store, mirrors, "acme").rows[0]

    row = build()
    assert (row.explicit_accepts, row.explicit_rejects) == (1, 1)
    assert row.explicit_rejects_by_agent_harness == {"claude-code": 1}
    assert row.fates == row.explicit_accept_fates == {"unmodified": 1}
    assert row.fates_with_external_changes == {"unmodified": 1}
    assert row.attributed_inference_calls == row.ci_linked == 0

    # Captured evidence after the boundary cannot change direct counts or Fate.
    postgres_store.store_decision(
        decisions[0].model_copy(
            update={
                "decision_id": "late-decision",
                "occurred_at": occurred + timedelta(seconds=5),
                "captured_at": end + timedelta(days=1),
            }
        )
    )
    postgres_store.store_edit_observation(
        observation.model_copy(
            update={
                "observation_id": "late-observation",
                "occurred_at": occurred + timedelta(seconds=5),
                "captured_at": end + timedelta(days=1),
                "observed_file_text": "",
            }
        )
    )
    assert build() == row

    postgres_store.quarantine_fact(
        "acme", FactTable.DEVELOPER_DECISIONS, decisions[0].decision_id, reason="review"
    )
    quarantined = build()
    assert (quarantined.explicit_accepts, quarantined.explicit_rejects) == (0, 1)
    assert quarantined.fates == {"unmodified": 1}
    assert quarantined.explicit_accept_fates == {}
    postgres_store.quarantine_fact(
        "acme", FactTable.EDIT_OBSERVATIONS, observation.observation_id, reason="review"
    )
    without_fate = build()
    assert without_fate.explicit_rejects == 1
    assert without_fate.fates == without_fate.fates_with_external_changes == {}


def test_operational_model_report_service_owns_explicit_scope() -> None:
    from sediment_api.services.operational_reports import model_report_payload

    scope = OperationalReportScope.trailing_days(
        30, as_of=datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    )

    assert callable(model_report_payload)
    assert scope.as_of.isoformat() == "2026-09-06T12:00:00+00:00"


def test_operational_model_report_returns_canonical_payload_without_writes(
    tmp_path, postgres_store, monkeypatch
) -> None:
    from sediment_api.services import operational_reports

    scope = OperationalReportScope.trailing_days(
        30, as_of=datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    )
    before = postgres_store.count_sessions("acme")

    captured = {}

    def attribution_share(*args, **kwargs):
        captured.update(kwargs)
        return [], []

    monkeypatch.setattr(
        operational_reports,
        "derive_model_report_attribution_share",
        attribution_share,
    )
    payload = operational_reports.model_report_payload(
        postgres_store, MirrorManager(tmp_path / "mirrors"), "acme", scope
    )

    assert set(payload) == {
        "rows",
        "abandonment",
        "fate_skipped",
        "fate_provenance",
        "repository_skipped",
        "ci_skipped",
        "attribution_share",
        "attribution_alerts",
    }
    assert payload["fate_provenance"] == {
        "policy_version": "1",
        "quarantine_revision": 0,
        "policy_digest": None,
    }
    assert postgres_store.count_sessions("acme") == before
    assert captured["candidate_limit"] == 50_000
    assert captured["note_session_ids_by_commit"] == {}


def test_operational_model_report_rounds_partial_days_up(
    tmp_path, postgres_store, monkeypatch
) -> None:
    from sediment_api.services import operational_reports

    end = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    scope = OperationalReportScope(
        cohort_start=end - timedelta(hours=36),
        cohort_end=end,
        as_of=end,
    )
    captured = {}

    def attribution_share(*args, **kwargs):
        captured["since_days"] = args[3]
        return [], []

    monkeypatch.setattr(
        operational_reports,
        "derive_model_report_attribution_share",
        attribution_share,
    )

    operational_reports.generate_operational_model_report(
        postgres_store, MirrorManager(tmp_path / "mirrors"), "acme", scope
    )

    assert captured["since_days"] == 2


def test_operational_model_report_note_snapshot_covers_baseline_sessions(
    tmp_path, postgres_store, monkeypatch
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from sediment_api.services import operational_reports
    from sediment_export import outcome_report

    end = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    old_head = "a" * 40
    current_head = "b" * 40
    repo_identity = {
        "repository_provider": "github",
        "repository_host": "github.com",
        "repository_id": "101",
    }
    old_push = Push(
        org_id="acme",
        provider=ForgeProvider.GITHUB,
        repo="acme/repo",
        clone_url="https://example.com/acme/repo.git",
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha=old_head,
        captured_at=end - timedelta(days=20),
        **repo_identity,
    )
    for push in (
        old_push,
        Push(
            org_id="acme",
            provider=ForgeProvider.GITHUB,
            repo="acme/repo",
            clone_url="https://example.com/acme/repo.git",
            ref="refs/heads/main",
            before_sha=old_head,
            after_sha=current_head,
            captured_at=end - timedelta(days=1),
            **repo_identity,
        ),
    ):
        postgres_store.store_push(push)
    from sediment_core import InferenceCall

    postgres_store.store_inference_call(
        InferenceCall(
            org_id="acme",
            session_id="baseline-session",
            inference_call_id="baseline",
            gateway_provider="litellm",
            input_messages=[],
            output_messages=[],
            observed_at=old_push.captured_at,
        )
    )
    postgres_store.store_session_commit_observation(
        SessionCommitObservation(
            org_id="acme",
            session_id="baseline-session",
            repo="acme/repo",
            commit_sha=old_head,
            source_push_id=old_push.push_id,
            captured_at=end - timedelta(days=19),
            **repo_identity,
        )
    )

    class Mirrors:
        @contextmanager
        def read_repository_snapshot(self, keys):
            yield

        def open_repository(self, key):
            return self

        def list_push_commits(self, push, limit):
            return [push.after_sha]

    mirrors = Mirrors()
    captured = {}
    monkeypatch.setattr(
        outcome_report,
        "derive_attribution_result",
        lambda *args, **kwargs: SimpleNamespace(attributions=[]),
    )

    from sediment_derive import CommitKey, RepositoryIdentity, RepositoryKey

    repo_key = RepositoryKey("acme", RepositoryIdentity("github", "github.com", "101"))

    def attribution_share(*args, **kwargs):
        assert kwargs["note_session_ids_by_commit"] == {}
        baseline, notes, _ = kwargs["load_baseline"](
            {repo_key}, end - timedelta(days=30), end - timedelta(days=2)
        )
        captured.update(baseline=baseline, notes=notes)
        return [], []

    monkeypatch.setattr(
        operational_reports,
        "derive_model_report_attribution_share",
        attribution_share,
    )

    operational_reports.generate_operational_model_report(
        postgres_store,
        mirrors,
        "acme",
        OperationalReportScope.trailing_days(2, as_of=end),
    )

    assert [push.push_id for push in captured["baseline"]] == [old_push.push_id]
    assert captured["notes"][CommitKey(repo_key, old_head)] == frozenset(
        {"baseline-session"}
    )


def test_operational_model_report_rejects_oversized_derived_keys_before_read(
    tmp_path, postgres_store, monkeypatch
) -> None:
    from types import SimpleNamespace

    from sediment_api.services import operational_reports
    from sediment_core import store as store_module
    from sediment_derive import RepositoryIdentity
    from sediment_export import outcome_report

    scope = OperationalReportScope.trailing_days(
        30, as_of=datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    )
    for index, (repo, sha) in enumerate(
        (("acme/one", "a" * 40), ("acme/two", "b" * 40)), 1
    ):
        postgres_store.store_push(
            Push(
                push_id=f"push-limit-{index}",
                org_id="acme",
                provider=ForgeProvider.GITHUB,
                repo=repo,
                clone_url=f"https://github.com/{repo}.git",
                ref="refs/heads/main",
                before_sha="0" * 40,
                after_sha=sha,
                captured_at=scope.as_of,
                repository_provider="github",
                repository_host="github.com",
                repository_id=str(index),
            )
        )
    attributions = [
        SimpleNamespace(
            org_id="acme",
            repo="acme/one",
            commit_sha="a" * 40,
            repository_identity=RepositoryIdentity("github", "github.com", "1"),
        ),
        SimpleNamespace(
            org_id="acme",
            repo="acme/two",
            commit_sha="b" * 40,
            repository_identity=RepositoryIdentity("github", "github.com", "2"),
        ),
    ]
    monkeypatch.setattr(store_module, "REPOSITORY_FILTER_KEY_LIMIT", 1)
    monkeypatch.setattr(
        outcome_report,
        "derive_attribution_result",
        lambda *a, **k: SimpleNamespace(attributions=attributions),
    )

    with pytest.raises(ValueError, match="Repository filter exceeds"):
        operational_reports.generate_operational_model_report(
            postgres_store, MirrorManager(tmp_path / "mirrors"), "acme", scope
        )


@pytest.mark.parametrize("evidence_lag_days", [0, 7])
def test_scoped_model_service_keeps_cohort_when_evidence_cutoff_advances(
    postgres_store, tmp_path, evidence_lag_days
):
    from sediment_api.services.operational_reports import (
        generate_operational_model_report,
    )
    from sediment_core import GatewayProvider, InferenceCall

    at = datetime(2026, 8, 1, 12, tzinfo=UTC)
    scope = OperationalReportScope(
        at - timedelta(hours=1),
        at + timedelta(hours=1),
        at + timedelta(hours=1, days=evidence_lag_days),
    )
    for identifier, observed_at in (
        ("before", scope.cohort_start - timedelta(microseconds=1)),
        ("start", scope.cohort_start),
        ("inside", at),
        ("end", scope.cohort_end),
    ):
        postgres_store.store_inference_call(
            InferenceCall(
                org_id="acme",
                session_id="session",
                inference_call_id=identifier,
                gateway_provider=GatewayProvider.LITELLM,
                model="model-a",
                input_messages=[],
                output_messages=[],
                observed_at=observed_at,
            )
        )
    report = generate_operational_model_report(
        postgres_store,
        MirrorManager(tmp_path / "mirrors"),
        "acme",
        scope,
    ).result
    [row] = report.rows
    assert row.completions == 2
    assert row.session_commit_unobserved == 0


@pytest.mark.parametrize(
    "entry_point", ["scoped_model", "model", "scoped_lifecycle", "lifecycle"]
)
def test_public_reports_do_not_materialize_large_unused_histories(
    postgres_store, postgres_engine, tmp_path, entry_point
):
    import gc
    import tracemalloc

    from sediment_api.services.operational_reports import (
        generate_operational_model_report,
    )
    from sediment_core import GatewayProvider, InferenceCall, InferenceMessage, TextPart
    from sediment_export.accepted_work_lifecycle import (
        generate_accepted_work_lifecycle_report,
    )
    from sediment_export.outcome_report import generate_model_report_result
    from sqlalchemy import event

    boundary = datetime(2026, 9, 6, tzinfo=UTC)
    payload = "x" * (1024 * 1024)
    for index in range(16):
        postgres_store.store_inference_call(
            InferenceCall(
                org_id="acme",
                session_id=f"session-{index}",
                gateway_provider=GatewayProvider.LITELLM,
                model="model-a",
                model_call_id=f"call-{index}",
                input_messages=[
                    InferenceMessage(role="user", parts=[TextPart(content=payload)])
                ],
                output_messages=[
                    InferenceMessage(role="assistant", parts=[TextPart(content="Done")])
                ],
                raw={"content": payload},
                observed_at=boundary - timedelta(days=1),
            )
        )
    del payload
    gc.collect()
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", record)
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    tracemalloc.start()
    try:
        if entry_point == "scoped_model":
            report = generate_operational_model_report(
                postgres_store, mirrors, "acme", scope
            ).result
            assert report.rows[0].completions == 16
        elif entry_point == "model":
            report = generate_model_report_result(
                postgres_store, mirrors, "acme", now=boundary
            )
            assert report.rows[0].completions == 16
        else:
            report = generate_accepted_work_lifecycle_report(
                postgres_store,
                mirrors,
                "acme",
                scope=scope if entry_point == "scoped_lifecycle" else None,
                as_of=boundary,
            )
            assert report.org_id == "acme"
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        event.remove(postgres_engine, "before_cursor_execute", record)
    assert peak < 16 * 1024 * 1024, f"{entry_point} allocated {peak} bytes"
    selected = " ".join(statement.partition("FROM")[0] for statement in statements)
    assert "inference_calls.input_messages" not in selected
    assert "inference_calls.raw" not in selected


def test_model_trailing_window_matches_pure_builder_at_both_bounds(
    postgres_store, tmp_path
):
    from sediment_core import GatewayProvider, InferenceCall
    from sediment_export.outcome_report import (
        build_model_report,
        generate_model_report_result,
        generate_operational_model_report,
    )

    end = datetime(2026, 9, 1, tzinfo=UTC)
    start = end - timedelta(days=1)
    tick = timedelta(microseconds=1)
    calls = []
    for index, instant in enumerate((start - tick, start, end, end + tick)):
        call = InferenceCall(
            org_id="acme",
            session_id="session",
            inference_call_id=str(index),
            gateway_provider=GatewayProvider.LITELLM,
            model=f"model-{index}",
            input_messages=[],
            output_messages=[],
            observed_at=instant,
        )
        postgres_store.store_inference_call(call)
        calls.append(call)
    mirrors = MirrorManager(tmp_path / "mirrors")
    trailing = generate_model_report_result(
        postgres_store, mirrors, "acme", since_days=1, now=end
    )
    assert trailing.rows == build_model_report(calls, [], since_days=1, now=end)
    assert [row.model for row in trailing.rows] == ["model-1", "model-2"]
    explicit = generate_operational_model_report(
        postgres_store, mirrors, "acme", OperationalReportScope(start, end, end)
    )
    assert [row.model for row in explicit.result.rows] == ["model-1"]


def test_history_counts_decisions_without_visible_calls_only_through_as_of(
    postgres_store, tmp_path
):
    from sediment_core import AgentHarness, DeveloperDecision, InteractionMode
    from sediment_export.outcome_report import (
        generate_model_report_result,
        generate_operational_model_report,
    )

    end = datetime(2026, 9, 1, tzinfo=UTC)
    for session, captured in (
        ("unmatched", end),
        ("committed", end),
        ("later", end + timedelta(seconds=1)),
    ):
        postgres_store.store_decision(
            DeveloperDecision(
                org_id="acme",
                session_id=session,
                call_id=session,
                agent_harness=AgentHarness.CLAUDE_CODE,
                file_path="a.py",
                accepted=True,
                explicit=True,
                interaction_mode=InteractionMode.AGENT,
                occurred_at=end,
                captured_at=captured,
            )
        )

    push = Push(
        org_id="acme",
        provider=ForgeProvider.GITHUB,
        repo="acme/repo",
        clone_url="https://github.com/acme/repo.git",
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha="a" * 40,
        captured_at=end,
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
    )
    postgres_store.store_push(push)
    postgres_store.store_session_commit_observation(
        SessionCommitObservation(
            org_id="acme",
            session_id="committed",
            repo=push.repo,
            commit_sha=push.after_sha,
            source_push_id=push.push_id,
            captured_at=end,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
    )
    mirrors = MirrorManager(tmp_path / "mirrors")
    history = generate_model_report_result(postgres_store, mirrors, "acme", now=end)
    assert history.abandonment.derivation_skipped == {
        "session_commit_unobserved": 1,
        "reached_a_commit": 1,
    }
    assert history.rows == []

    trailing = generate_model_report_result(
        postgres_store, mirrors, "acme", since_days=1, now=end
    )
    scope = OperationalReportScope(end - timedelta(days=1), end, end)
    explicit = generate_operational_model_report(postgres_store, mirrors, "acme", scope)
    assert trailing.abandonment.derivation_skipped == {}
    assert explicit.result.abandonment.derivation_skipped == {}


def test_history_uses_projected_evidence_and_only_scores_calls_near_pushes(
    postgres_store, postgres_engine, tmp_path, monkeypatch
):
    from sqlalchemy import event
    from sediment_core import GatewayProvider, InferenceCall
    from sediment_derive import AttributionPolicy
    from sediment_export import operational_scope
    from sediment_export.outcome_report import generate_model_report_result

    at = datetime(2026, 9, 1, tzinfo=UTC)
    policy = AttributionPolicy()
    lower = at - timedelta(minutes=policy.git_notes.lookback_window_minutes)
    upper = at + timedelta(minutes=policy.post_push_grace_period_minutes)
    tick = timedelta(microseconds=1)
    for index, instant in enumerate((lower - tick, lower, upper, upper + tick)):
        postgres_store.store_inference_call(
            InferenceCall(
                org_id="acme",
                session_id="session",
                inference_call_id=str(index),
                gateway_provider=GatewayProvider.LITELLM,
                model="model-a",
                input_messages=[],
                output_messages=[],
                observed_at=instant,
            )
        )
    scored = []
    render = operational_scope.render_scoring_text

    def record_call(call):
        scored.append(call.inference_call_id)
        return render(call)

    monkeypatch.setattr(operational_scope, "render_scoring_text", record_call)
    statements = []

    def record_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.partition("FROM")[0])

    mirrors = MirrorManager(tmp_path / "mirrors")
    event.listen(postgres_engine, "before_cursor_execute", record_sql)
    try:
        generate_model_report_result(postgres_store, mirrors, "acme", now=upper + tick)
    finally:
        event.remove(postgres_engine, "before_cursor_execute", record_sql)
    assert scored == []
    selected = " ".join(statements)
    for table in ("developer_decisions", "edit_observations"):
        assert f"{table}.session_id" in selected
        assert f"{table}.raw" not in selected

    postgres_store.store_push(
        Push(
            push_id="push",
            org_id="acme",
            provider=ForgeProvider.GITHUB,
            repo="acme/repo",
            clone_url="https://github.com/acme/repo.git",
            ref="refs/heads/main",
            before_sha="0" * 40,
            after_sha="a" * 40,
            captured_at=at,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
    )
    result = generate_model_report_result(
        postgres_store, mirrors, "acme", now=upper + tick
    )
    assert result.rows[0].completions == 4
    assert scored == ["1", "2"]


def test_model_report_payload_matches_hydrated_report_without_rereading_raw_decisions(
    tmp_path, postgres_store, postgres_engine
):
    from sqlalchemy import event

    from sediment_api.services import operational_reports
    from sediment_core import (
        AgentHarness,
        DeveloperDecision,
        GatewayProvider,
        InferenceCall,
        InferenceMessage,
        InteractionMode,
        ToolCallPart,
    )
    from sediment_export.outcome_report import base_model_report_payload

    end = datetime(2026, 9, 20, 12, tzinfo=UTC)
    occurred = end - timedelta(hours=6)
    postgres_store.store_inference_call(
        InferenceCall(
            org_id="acme",
            session_id="sess-abandoned",
            inference_call_id="call-1",
            gateway_provider=GatewayProvider.LITELLM,
            model="model-a",
            input_messages=[],
            output_messages=[
                InferenceMessage(
                    role="assistant",
                    parts=[ToolCallPart(id="tc-1", name="Edit", arguments={})],
                )
            ],
            observed_at=occurred,
        )
    )
    postgres_store.store_decision(
        DeveloperDecision(
            org_id="acme",
            session_id="sess-abandoned",
            call_id="tc-1",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="app.py",
            accepted=True,
            explicit=True,
            interaction_mode=InteractionMode.AGENT,
            occurred_at=occurred + timedelta(seconds=1),
            captured_at=occurred + timedelta(seconds=2),
        )
    )
    scope = OperationalReportScope.trailing_days(7, as_of=end)
    mirrors = MirrorManager(tmp_path / "mirrors")
    hydrated = base_model_report_payload(
        operational_reports.generate_operational_model_report(
            postgres_store, mirrors, "acme", scope
        ).result
    )
    decision_selects = []

    def record_sql(_conn, _cursor, statement, *_args):
        if "FROM developer_decisions" in statement:
            decision_selects.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", record_sql)
    try:
        payload = operational_reports.model_report_payload(
            postgres_store, mirrors, "acme", scope
        )
    finally:
        event.remove(postgres_engine, "before_cursor_execute", record_sql)
    assert payload == hydrated
    assert len(decision_selects) == 1
    assert "developer_decisions.raw" not in decision_selects[0].partition("FROM")[0]
