# SPDX-License-Identifier: AGPL-3.0-or-later
"""Report cohorts cannot hide organization-wide decision ambiguity."""

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sediment_api.services.operational_reports import generate_operational_model_report
from sediment_core import (
    AgentHarness,
    DecisionVerdictKind,
    DeveloperDecision,
    EditObservation,
    FactTable,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InteractionMode,
    TextPart,
    ToolCallPart,
)
from sediment_derive import MirrorManager
from sediment_export.accepted_work_lifecycle import (
    generate_accepted_work_lifecycle_report,
)
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import generate_model_report_result


def _population(
    store,
    boundary,
    *,
    case="tool-tool",
    same_session=True,
    org_id="acme",
    outside_at=None,
    outside_org=None,
    decision_key="shared",
    decision_kind="tool_call",
    include_decisions=True,
    seed=None,
):
    def call(identity, session, observed, provider_id, tool_id):
        return InferenceCall(
            inference_call_id=identity,
            org_id=org_id,
            session_id=session,
            gateway_provider=GatewayProvider.LITELLM,
            model="model-a",
            model_call_id=provider_id,
            input_messages=[],
            output_messages=[
                InferenceMessage(
                    role="assistant",
                    parts=[
                        TextPart(content="def answer(): return 42"),
                        *(
                            [
                                ToolCallPart(
                                    id=tool_id,
                                    name="Edit",
                                    arguments={
                                        "text": "\ud800\x00",
                                        "number": float("nan"),
                                    },
                                ),
                                ToolCallPart(id=tool_id, name="Edit", arguments={}),
                            ]
                            if tool_id
                            else []
                        ),
                    ],
                )
            ],
            observed_at=observed,
            captured_at=observed,
        )

    inside = call(
        "inside",
        "current",
        boundary - timedelta(days=10),
        "inside-provider",
        None if case == "older-only" else "shared",
    )
    outside = call(
        "outside",
        "current" if same_session else "older",
        outside_at or boundary - timedelta(days=40),
        "shared" if case == "tool-provider" else "outside-provider",
        None if case == "tool-provider" else "shared",
    )
    if outside_org is not None:
        outside = outside.model_copy(update={"org_id": outside_org})
    facts = [outside, inside]
    if seed is not None:
        random.Random(seed).shuffle(facts)
    for fact in facts:
        assert store.store_inference_call(fact)
    decisions = [
        DeveloperDecision(
            org_id=org_id,
            session_id=inside.session_id,
            call_ref_kind=decision_key and decision_kind,
            call_ref_id=decision_key,
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="a.py",
            verdict_kind=("explicit_accept" if accepted else "explicit_reject"),
            interaction_mode=InteractionMode.AGENT,
            occurred_at=inside.observed_at + timedelta(seconds=index),
            captured_at=inside.observed_at,
        )
        for index, accepted in enumerate((True, False) if include_decisions else ())
    ]
    for decision in decisions:
        assert store.store_decision(decision)
    store.store_edit_observation(
        EditObservation(
            org_id=org_id,
            session_id=inside.session_id,
            call_ref_kind="tool_call",
            call_ref_id="shared",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="a.py",
            operation="replace",
            applied_text="def answer(): return 42",
            observed_file_text="def answer(): return 42",
            external_lines_added=1,
            external_lines_removed=0,
            occurred_at=inside.observed_at,
            captured_at=inside.observed_at,
        )
    )
    return inside, outside, decisions


@pytest.mark.parametrize(
    ("case", "same_session"), [("tool-tool", False), ("tool-provider", True)]
)
def test_other_sessions_and_namespaces_never_make_a_reference_ambiguous(
    postgres_store, tmp_path, case, same_session
):
    boundary = datetime.now(UTC)
    _population(postgres_store, boundary, case=case, same_session=same_session)
    mirrors = MirrorManager(tmp_path / "mirrors")
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    row = generate_operational_model_report(
        postgres_store, mirrors, "acme", scope
    ).result.rows[0]
    assert (row.completions, row.explicit_accepts, row.explicit_rejects) == (1, 1, 1)
    work = generate_accepted_work_lifecycle_report(
        postgres_store, mirrors, "acme", scope=scope
    ).accepted_work
    assert work.accepted_calls == 1
    assert not work.skips.get("ambiguous_decision_call_ref")


def test_a_cohort_never_hides_a_second_owner_in_its_session(postgres_store, tmp_path):
    boundary = datetime.now(UTC)
    # The second owner is in the same Session, but older than the cohort.
    _, outside, _ = _population(postgres_store, boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)

    scoped = generate_operational_model_report(postgres_store, mirrors, "acme", scope)
    history = generate_model_report_result(postgres_store, mirrors, "acme")
    lifecycle = generate_accepted_work_lifecycle_report(
        postgres_store, mirrors, "acme", scope=scope
    )
    assert scoped.result.rows[0].completions == 1
    assert history.rows[0].completions == 2
    assert (
        scoped.result.rows[0].explicit_accepts == history.rows[0].explicit_accepts == 0
    )
    assert scoped.result.rows[0].explicit_rejects == 0
    assert scoped.result.rows[0].fates == {}
    history_lifecycle = generate_accepted_work_lifecycle_report(
        postgres_store, mirrors, "acme"
    )
    assert (
        lifecycle.accepted_work.accepted_calls
        == history_lifecycle.accepted_work.accepted_calls
        == 0
    )
    assert lifecycle.accepted_work.skips["ambiguous_decision_call_ref"] == 2

    postgres_store.quarantine_fact(
        "acme", FactTable.INFERENCE_CALLS, outside.inference_call_id, reason="control"
    )
    unique = generate_operational_model_report(
        postgres_store, mirrors, "acme", scope
    ).result.rows[0]
    assert (unique.completions, unique.explicit_accepts, unique.explicit_rejects) == (
        1,
        1,
        1,
    )
    assert unique.explicit_rejects_by_agent_harness == {"claude-code": 1}
    assert (
        unique.fates
        == unique.explicit_accept_fates
        == unique.fates_with_external_changes
        == {"unmodified": 1}
    )
    assert (
        generate_accepted_work_lifecycle_report(
            postgres_store, mirrors, "acme", scope=scope
        ).accepted_work.accepted_calls
        == 1
    )


@pytest.mark.parametrize("offset,expected", [(0, 0), (1, 1)])
def test_scoped_identity_witnesses_use_explicit_as_of(
    postgres_store, tmp_path, offset, expected
):
    boundary = datetime.now(UTC) - timedelta(days=2)
    _population(
        postgres_store, boundary, outside_at=boundary + timedelta(microseconds=offset)
    )
    mirrors = MirrorManager(tmp_path / "mirrors")
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    report = generate_operational_model_report(postgres_store, mirrors, "acme", scope)
    assert report.result.rows[0].completions == 1
    assert report.result.rows[0].explicit_accepts == expected
    assert (
        generate_accepted_work_lifecycle_report(
            postgres_store, mirrors, "acme", scope=scope
        ).accepted_work.accepted_calls
        == expected
    )


def test_foreign_identity_does_not_hide_unique_cohort_decisions(
    postgres_store, tmp_path
):
    boundary = datetime.now(UTC)
    _population(postgres_store, boundary, outside_org="foreign")
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    row = generate_operational_model_report(
        postgres_store, mirrors, "acme", scope
    ).result.rows[0]
    assert (row.completions, row.explicit_accepts, row.explicit_rejects) == (1, 1, 1)
    assert (
        generate_accepted_work_lifecycle_report(
            postgres_store, mirrors, "acme", scope=scope
        ).accepted_work.accepted_calls
        == 1
    )


def test_older_unique_call_in_cohort_session_does_not_become_cohort_work(
    postgres_store, tmp_path
):
    boundary = datetime.now(UTC)
    _population(postgres_store, boundary, case="older-only", same_session=True)
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    row = generate_operational_model_report(
        postgres_store, mirrors, "acme", scope
    ).result.rows[0]
    assert (row.completions, row.explicit_accepts, row.explicit_rejects) == (1, 0, 0)
    lifecycle = generate_accepted_work_lifecycle_report(
        postgres_store, mirrors, "acme", scope=scope
    )
    assert lifecycle.accepted_work.accepted_calls == 0
    assert not lifecycle.accepted_work.skips.get("unmatched_decision_call_ref")


@pytest.mark.parametrize(
    "preloaded,expected", [(None, 1), ("empty", 0), ("complete", 0), ("unique", 1)]
)
def test_preloaded_identity_population_is_authoritative_for_public_builders(
    postgres_store, tmp_path, preloaded, expected
):
    from sediment_derive import Attribution, Provenance
    from sediment_derive.abandonment import AbandonmentResult
    from sediment_derive.attribution import AttributionSource
    from sediment_export import assemble_attributed_completions_result
    from sediment_export.outcome_report import (
        build_model_report,
        build_model_report_result,
    )

    boundary = datetime.now(UTC)
    inside, _, decisions = _population(postgres_store, boundary)
    identities = postgres_store.read_inference_call_identities(
        "acme", captured_through=boundary, limit=2
    )
    supplied = (
        None
        if preloaded is None
        else []
        if preloaded == "empty"
        else identities
        if preloaded == "complete"
        else [
            item
            for item in identities
            if item.inference_call_id == inside.inference_call_id
        ]
    )
    from sediment_core import ForgeProvider, Push
    from sediment_derive import RepositoryIdentity

    identity = RepositoryIdentity("github", "github.com", "101")
    postgres_store.store_push(
        Push(
            push_id="push-attachment-scope",
            org_id="acme",
            provider=ForgeProvider.GITHUB,
            repo="acme/repo",
            clone_url="https://github.com/acme/repo.git",
            ref="refs/heads/main",
            before_sha=None,
            after_sha="a" * 40,
            captured_at=boundary,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
    )
    kwargs = dict(decisions=decisions, decision_identities=supplied)
    for population in (
        supplied,
        list(reversed(supplied)) if supplied is not None else None,
    ):
        kwargs["decision_identities"] = population
        assembly = assemble_attributed_completions_result(
            postgres_store,
            MirrorManager(tmp_path / "mirrors"),
            "acme",
            completions=[inside],
            attributions=[
                Attribution(
                    org_id="acme",
                    session_id=inside.session_id,
                    inference_call_id=inside.inference_call_id,
                    repo="acme/repo",
                    commit_sha="a" * 40,
                    file_path="a.py",
                    similarity_score=1.0,
                    attribution_source=AttributionSource.TOKEN_SIMILARITY,
                    provenance=Provenance("2", 0),
                    repository_identity=identity,
                    source_push_id="push-attachment-scope",
                )
            ],
            edit_observations=[],
            ci_outcomes=[],
            abandonment=AbandonmentResult(),
            session_commit_observations=[],
            as_of=boundary,
            **kwargs,
        )
        assert len(assembly.rows) == 1
        assert (
            sum(
                decision.verdict_kind.applied for decision in assembly.rows[0].decisions
            )
            == expected
        )
        for builder in (build_model_report, build_model_report_result):
            result = builder([inside], assembly.rows, now=boundary, **kwargs)
            row = (result if isinstance(result, list) else result.rows)[0]
            assert (row.completions, row.explicit_accepts, row.explicit_rejects) == (
                1,
                expected,
                expected,
            )


@pytest.mark.parametrize("path", ["model-outcomes", "accepted-work-lifecycle"])
def test_report_http_ambiguity_ignores_unrelated_identity_count(
    client, monkeypatch, tmp_path, path
):
    from sediment_api.config import settings
    from sediment_api.services import operational_reports
    from sediment_export import accepted_work_lifecycle

    boundary = datetime.now(UTC)
    store = client.app.state.fact_store
    _, outside, _ = _population(store, boundary, org_id="testorg")
    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(operational_reports, "_SUPPORTING_FACT_LIMIT", 2)
    monkeypatch.setattr(accepted_work_lifecycle, "_SUPPORTING_FACT_LIMIT", 2)
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    params = {
        key: getattr(scope, key).isoformat()
        for key in ("cohort_start", "cohort_end", "as_of")
    }

    def get():
        return client.get(
            f"/v1/reports/{path}",
            params=params,
            headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
        )

    response = get()
    assert response.status_code == 200
    report = response.json()["report"]
    assert (
        report["rows"][0]["explicit_accepts"]
        if path == "model-outcomes"
        else report["accepted_work"]["accepted_calls"]
    ) == 0
    store.store_inference_call(
        outside.model_copy(
            update={"inference_call_id": "third", "model_call_id": "third-provider"}
        )
    )
    response = get()
    assert response.status_code == 200
    report = response.json()["report"]
    assert (
        report["rows"][0]["explicit_accepts"]
        if path == "model-outcomes"
        else report["accepted_work"]["accepted_calls"]
    ) == 0
    store.quarantine_fact(
        "testorg", FactTable.INFERENCE_CALLS, "third", reason="budget control"
    )
    assert get().status_code == 200


def test_model_cli_ambiguity_ignores_unrelated_identity_count(
    postgres_store, monkeypatch, tmp_path, capsys
):
    import json
    from contextlib import nullcontext

    from sediment_cli.reports import _common, model_report
    from sediment_export import outcome_report

    _, outside, decisions = _population(postgres_store, datetime.now(UTC))
    monkeypatch.setattr(
        _common,
        "one_shot_fact_store",
        lambda *a, **kw: nullcontext(postgres_store),
    )
    generate = outcome_report.generate_operational_model_report
    monkeypatch.setattr(
        outcome_report,
        "generate_operational_model_report",
        lambda *a, **kw: generate(*a, supporting_fact_limit=2, **kw),
    )
    args = [
        "--org",
        "acme",
        "--json",
        "--since-days",
        "30",
        "--mirror-path",
        str(tmp_path / "mirrors"),
    ]
    assert model_report.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"][0]["explicit_accepts"] == 0
    postgres_store.store_inference_call(
        outside.model_copy(
            update={"inference_call_id": "third", "model_call_id": "third-provider"}
        )
    )
    assert model_report.main(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["rows"][0]["explicit_accepts"] == 0
    assert captured.err == ""

    from sediment_core import store as store_module

    monkeypatch.setattr(outcome_report, "generate_operational_model_report", generate)
    monkeypatch.setattr(store_module, "COMPOSITE_FILTER_KEY_LIMIT", 1)
    postgres_store.store_decision(
        decisions[0].model_copy(
            update={"decision_id": "other-decision", "call_ref_id": "other-call"}
        )
    )
    assert model_report.main(args) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Call reference filter exceeds 1 keys" in captured.err


@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize(
    "case",
    [
        "unique",
        "historical",
        "three",
        "wrong-session",
        "future",
        "boundary",
        "quarantined",
        "released",
        "foreign",
        "missing",
    ],
)
def test_scoped_report_witnesses_match_complete_identity_oracle(
    postgres_store, postgres_engine, tmp_path, monkeypatch, case, seed
):
    from sediment_core.store import _FactSnapshot
    from sqlalchemy import event

    boundary = datetime(2026, 9, 1, tzinfo=UTC)
    _, outside, decisions = _population(
        postgres_store,
        boundary,
        case="older-only" if case == "wrong-session" else "tool-tool",
        same_session=case != "wrong-session",
        outside_at=(
            boundary + timedelta(microseconds=1)
            if case == "future"
            else boundary
            if case == "boundary"
            else None
        ),
        outside_org="foreign" if case == "foreign" else None,
        decision_key=(
            "inside-provider"
            if case == "unique"
            else "absent"
            if case == "missing"
            else "shared"
        ),
        decision_kind="model_call" if case == "unique" else "tool_call",
        seed=seed,
    )
    if case == "three":
        postgres_store.store_inference_call(
            outside.model_copy(
                update={"inference_call_id": "third", "model_call_id": "third"}
            )
        )
    if case in {"quarantined", "released"}:
        postgres_store.quarantine_fact(
            "acme", FactTable.INFERENCE_CALLS, outside.inference_call_id, reason="test"
        )
        if case == "released":
            postgres_store.release_fact(
                "acme",
                FactTable.INFERENCE_CALLS,
                outside.inference_call_id,
                reason="test",
            )
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    complete = _FactSnapshot.read_inference_call_identities
    indexed = _FactSnapshot.read_inference_call_identity_witnesses
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    def witnesses(snapshot, org_id, *, call_refs, captured_through):
        assert call_refs == {decision.call_ref for decision in decisions}
        assert captured_through == boundary
        event.listen(postgres_engine, "before_cursor_execute", capture)
        try:
            return indexed(
                snapshot, org_id, call_refs=call_refs, captured_through=captured_through
            )
        finally:
            event.remove(postgres_engine, "before_cursor_execute", capture)

    def forbidden(*args, **kwargs):
        pytest.fail("scoped report read the complete organization identity population")

    def reports():
        return (
            generate_operational_model_report(postgres_store, mirrors, "acme", scope),
            generate_accepted_work_lifecycle_report(
                postgres_store, mirrors, "acme", scope=scope
            ),
        )

    with monkeypatch.context() as patch:
        patch.setattr(_FactSnapshot, "read_inference_call_identities", forbidden)
        patch.setattr(
            _FactSnapshot, "read_inference_call_identity_witnesses", witnesses
        )
        actual = reports()
    assert statements
    assert all(
        name not in statement
        for statement in statements
        for name in ("input_messages", "output_messages", ".raw")
    )

    def oracle(snapshot, org_id, *, call_refs, captured_through):
        return complete(snapshot, org_id, captured_through=captured_through, limit=10)

    with monkeypatch.context() as patch:
        patch.setattr(_FactSnapshot, "read_inference_call_identity_witnesses", oracle)
        assert reports() == actual


@pytest.mark.parametrize("path", ["model-outcomes", "accepted-work-lifecycle"])
def test_report_http_refuses_complete_operation_above_identifier_budget(
    client, monkeypatch, tmp_path, path
):
    from sediment_api.config import settings
    from sediment_core import store as store_module

    boundary = datetime.now(UTC)
    store = client.app.state.fact_store
    _, _, decisions = _population(store, boundary, org_id="testorg")
    store.store_decision(
        decisions[0].model_copy(
            update={"decision_id": "other-decision", "call_ref_id": "other-call"}
        )
    )
    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    monkeypatch.setattr(store_module, "COMPOSITE_FILTER_KEY_LIMIT", 1)
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    response = client.get(
        f"/v1/reports/{path}",
        params={
            key: getattr(scope, key).isoformat()
            for key in ("cohort_start", "cohort_end", "as_of")
        },
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "report evidence exceeds the fixed limit"}


@pytest.mark.parametrize("include_decisions", [True, False])
def test_keyless_or_absent_decisions_need_no_org_identity_read(
    postgres_store, tmp_path, monkeypatch, include_decisions
):
    from sediment_api.services import operational_reports
    from sediment_export import accepted_work_lifecycle

    boundary = datetime.now(UTC)
    _, outside, _ = _population(
        postgres_store, boundary, decision_key=None, include_decisions=include_decisions
    )
    postgres_store.store_inference_call(
        outside.model_copy(
            update={"inference_call_id": "third", "model_call_id": "third-provider"}
        )
    )
    for module in (operational_reports, accepted_work_lifecycle):
        monkeypatch.setattr(module, "_SUPPORTING_FACT_LIMIT", 2)
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    row = generate_operational_model_report(
        postgres_store, mirrors, "acme", scope
    ).result.rows[0]
    assert (row.completions, row.explicit_accepts) == (1, 0)
    lifecycle = generate_accepted_work_lifecycle_report(
        postgres_store, mirrors, "acme", scope=scope
    )
    assert lifecycle.accepted_work.accepted_calls == 0
    assert lifecycle.accepted_work.skips.get("missing_decision_call_ref", 0) == (
        2 if include_decisions else 0
    )


def test_operational_canonical_assembly_uses_complete_identity_witnesses(
    postgres_store, tmp_path
):
    import subprocess

    from sediment_core import ForgeProvider, Push, SessionCommitObservation

    boundary = datetime.now(UTC)
    inside, outside, _ = _population(postgres_store, boundary)
    work = tmp_path / "work"
    work.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=work, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    (work / "a.py").write_text("def answer(): return 42\n")
    git("add", "a.py")
    git("commit", "-q", "-m", "answer")
    head = git("rev-parse", "HEAD")
    push = Push(
        org_id="acme",
        provider=ForgeProvider.GITHUB,
        repo="acme/repo",
        clone_url=str(work),
        ref="refs/heads/main",
        before_sha=None,
        after_sha=head,
        captured_at=inside.observed_at + timedelta(seconds=5),
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
    )
    mirrors = MirrorManager(tmp_path / "mirrors")
    mirrors.ensure(push)
    postgres_store.store_push(push)
    postgres_store.store_session_commit_observation(
        SessionCommitObservation(
            org_id="acme",
            session_id=inside.session_id,
            repo=push.repo,
            commit_sha=head,
            captured_at=push.captured_at,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
    )
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    report = generate_operational_model_report(postgres_store, mirrors, "acme", scope)
    [artifact] = report.attributed_completions
    assert artifact.decisions == []
    assert report.result.rows[0].explicit_accepts == 0
    postgres_store.quarantine_fact(
        "acme", FactTable.INFERENCE_CALLS, outside.inference_call_id, reason="control"
    )
    unique = generate_operational_model_report(postgres_store, mirrors, "acme", scope)
    assert len(unique.attributed_completions[0].decisions) == 2
    assert unique.result.rows[0].explicit_accepts == 1


def test_history_keeps_sessions_without_calls_out_of_model_attachment(
    postgres_store, tmp_path, caplog
):
    boundary = datetime(2026, 10, 1, tzinfo=UTC)
    _, _, decisions = _population(postgres_store, boundary, outside_org="other")
    mirrors = MirrorManager(tmp_path / "mirrors")
    baseline = generate_model_report_result(
        postgres_store, mirrors, "acme", now=boundary
    )
    for index, (session, accepted, call_id) in enumerate(
        [("mixed", True, "shared"), ("mixed", False, None), ("rejected", False, None)]
    ):
        assert postgres_store.store_decision(
            decisions[0].model_copy(
                update={
                    "decision_id": f"unattached-{index}",
                    "session_id": session,
                    "verdict_kind": DecisionVerdictKind(
                        "explicit_accept" if accepted else "explicit_reject"
                    ),
                    "call_ref_kind": call_id and "tool_call",
                    "call_ref_id": call_id,
                }
            )
        )

    assert postgres_store.store_decision(
        decisions[0].model_copy(
            update={
                "org_id": "other",
                "decision_id": "foreign",
                "session_id": "foreign",
            }
        )
    )
    caplog.clear()
    history = generate_model_report_result(
        postgres_store, mirrors, "acme", now=boundary
    )
    assert history.rows == baseline.rows
    assert history.abandonment == replace(
        baseline.abandonment,
        derivation_skipped={
            "session_commit_unobserved": 2,
            "no_accepted_decision": 1,
        },
    )
    assert "decision attachment declined" not in caplog.text

    postgres_store.quarantine_fact(
        "acme", FactTable.DEVELOPER_DECISIONS, "unattached-0", reason="control"
    )
    after = generate_model_report_result(postgres_store, mirrors, "acme", now=boundary)
    assert (
        after.abandonment.provenance.quarantine_revision
        == postgres_store.quarantine_revision("acme")
    )
    assert after.abandonment.derivation_skipped == {
        "session_commit_unobserved": 1,
        "no_accepted_decision": 2,
    }


def test_history_decision_limit_only_charges_sessions_with_visible_calls(
    postgres_store, tmp_path
):
    from sediment_core.store import OperationalReportLimitExceeded
    from sediment_export import outcome_report

    boundary = datetime(2026, 10, 1, tzinfo=UTC)
    _, _, decisions = _population(postgres_store, boundary, outside_org="other")
    mirrors = MirrorManager(tmp_path / "mirrors")

    def history():
        return outcome_report.generate_operational_model_report(
            postgres_store, mirrors, "acme", None, now=boundary, supporting_fact_limit=2
        ).result

    for index in range(3):
        assert postgres_store.store_decision(
            decisions[0].model_copy(
                update={"decision_id": f"d-{index}", "session_id": f"other-{index}"}
            )
        )
    report = history()
    assert report.abandonment.derivation_skipped == {"session_commit_unobserved": 4}
    assert report.rows[0].explicit_accepts == 1

    assert postgres_store.store_decision(
        decisions[0].model_copy(update={"decision_id": "extra", "call_ref_id": "other"})
    )
    with pytest.raises(OperationalReportLimitExceeded, match="Developer decision"):
        history()


def test_history_report_ambiguity_sees_visible_call_with_future_observed_at(
    postgres_store, tmp_path
):
    from sediment_derive import Provenance
    from sediment_derive.attribution import AttributionSource
    from sediment_derive.repository_identity import RepositoryIdentity
    from sediment_derive.survival import EditRetention
    from sediment_export.attributed_completions import AttributedCompletion
    from sediment_export.outcome_report import scope_model_report_evidence

    boundary = datetime(2026, 10, 1, tzinfo=UTC)
    inside, outside, decisions = _population(
        postgres_store,
        boundary,
        outside_at=boundary + timedelta(minutes=5),
    )
    # Re-seed `outside` with captured_at <= boundary but observed_at > boundary
    # (gateway clock skew) — unscoped report must still treat the ref as ambiguous.
    postgres_store.quarantine_fact(
        "acme", FactTable.INFERENCE_CALLS, outside.inference_call_id, reason="swap"
    )
    skewed = outside.model_copy(
        update={
            "inference_call_id": "skewed",
            "model_call_id": "skewed-provider",
            "observed_at": boundary + timedelta(minutes=5),
            "captured_at": boundary - timedelta(seconds=1),
        }
    )
    assert postgres_store.store_inference_call(skewed)
    mirrors = MirrorManager(tmp_path / "mirrors")
    history = generate_model_report_result(
        postgres_store, mirrors, "acme", now=boundary
    )
    assert history.rows[0].completions == 1
    assert history.rows[0].explicit_accepts == 0
    assert history.rows[0].explicit_rejects == 0

    # scope_model_report_evidence must drop EditRetention for decisions after as_of.
    late_decision = decisions[0].model_copy(
        update={
            "decision_id": "d-late",
            "verdict_kind": DecisionVerdictKind.IMPLICIT_APPLY,
            "captured_at": boundary + timedelta(hours=1),
        }
    )
    row = AttributedCompletion(
        org_id="acme",
        session_id=inside.session_id,
        inference_call_id=inside.inference_call_id,
        repo="acme/repo",
        commit_sha="a" * 40,
        file_path="a.py",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        decisions=[late_decision],
        edit_retentions=(EditRetention("d-late", 0.9, "edit_observation", ("obs-1",)),),
        ci_outcomes=[],
        provenance=Provenance("6", 0),
        split="train",
        repository_identity=RepositoryIdentity("github", "github.com", "1"),
        source_push_id="push-1",
    )
    scope = OperationalReportScope.trailing_days(30, as_of=boundary)
    _, scoped_rows = scope_model_report_evidence([inside], [row], scope)
    assert scoped_rows[0].decisions == []
    assert scoped_rows[0].edit_retentions == ()
