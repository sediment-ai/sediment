# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Per-model outcome report tests.

``build_model_report`` is a pure aggregation over ``InferenceCall``/``AttributedCompletion``
facts — no store, no mirrors, no real git needed (unlike ``test_attributed_completions.py``,
which exercises ``assemble_attributed_completions`` itself against real git fixtures).
Fixtures here build ``AttributedCompletion``/``InferenceCall``/``DeveloperDecision``/
``CIOutcome`` directly, per AGENTS.md's "never mock a model" rule — these are
real Pydantic/dataclass instances, just hand-assembled rather than derived.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sediment_core import (
    AgentHarness,
    CIOutcome,
    CIProvider,
    CIResult,
    DeveloperDecision,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InteractionMode,
    SessionCommitObservation,
    TextPart,
    ToolCallPart,
)
from sediment_derive.ci_resolution import CIProvenance, CommitVerdictPolicy
from sediment_derive import (
    MirrorManager,
    Provenance,
    RecoverySample,
    RepositoryIdentity,
    SessionAbandonment,
)
from sediment_derive.attribution import AttributionSource
from sediment_derive.attribution_share import (
    AttributionShareAlert,
    AttributionShareAlertKind,
    RepoAttributionShare,
)
from sediment_derive.recovery import RecoveryResult
from sediment_derive.repository_identity import build_repository_context
from sediment_derive.stats import wilson_score_interval
from sediment_derive.survival import EditFate, Fate, FateResult
from sediment_export import AttributedCompletion, AttributedCompletionPolicy
from sediment_export.attributed_completions import AbandonmentSummary
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    UNNAMED_WORKFLOW_LABEL,
    CIGrain,
    ModelOutcomeReport,
    _BoundedModelEvidence,
    _HistoricalModelEvidence,
    build_model_report,
    build_model_report_result,
    generate_operational_model_report,
    scope_model_report_evidence,
)
from sediment_export.recovery import (
    DiffSizeStats,
    RecoveryDiffSizeDistribution,
    RecoveryYieldReport,
    build_recovery_yield_report,
)

ORG = "acme-corp"
REPO = "acme-corp/backend-service"
NOW = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)
WORKFLOW_CI = "CI"
WORKFLOW_LINT = "Lint"
WORKFLOW_TESTS = "Tests"


def _repo_id(repo: str = REPO) -> str:
    if repo == REPO:
        return "101"
    return str(int(hashlib.sha1(repo.encode()).hexdigest()[:8], 16) + 1)


def _repo_identity_kwargs(repo: str = REPO) -> dict[str, str]:
    return {
        "repository_provider": "github",
        "repository_host": "github.com",
        "repository_id": _repo_id(repo),
    }


def _repo_identity(repo: str = REPO) -> RepositoryIdentity:
    return RepositoryIdentity(
        provider="github",
        host="github.com",
        repository_id=_repo_id(repo),
    )


def test_model_report_scope_keeps_late_linked_evidence_through_as_of() -> None:
    inside = _inference_call("inside", "model-a", observed_at=NOW)
    outside = _inference_call(
        "outside", "model-a", observed_at=NOW - timedelta(days=40)
    )
    before_as_of = _ci_outcome(CIResult.PASSED).model_copy(
        update={"captured_at": NOW + timedelta(days=2)}
    )
    after_as_of = _ci_outcome(CIResult.FAILED, run_id="after-as-of").model_copy(
        update={"captured_at": NOW + timedelta(days=8)}
    )
    rows = [
        _attributed_completion(
            "inside",
            decisions=[
                _decision(accepted=True, explicit=True).model_copy(
                    update={"captured_at": NOW + timedelta(days=8)}
                )
            ],
            ci_outcomes=[before_as_of, after_as_of],
        ),
        _attributed_completion("outside", commit_sha=_sha("outside")),
    ]
    scope = OperationalReportScope(
        NOW - timedelta(days=30),
        NOW + timedelta(days=1),
        NOW + timedelta(days=7),
    )

    completions, attributed = scope_model_report_evidence(
        [outside, inside], rows, scope
    )

    assert [call.inference_call_id for call in completions] == ["inside"]
    assert [row.inference_call_id for row in attributed] == ["inside"]
    assert attributed[0].ci_outcomes == [before_as_of]
    assert attributed[0].decisions == []


def test_model_report_scope_excludes_abandonment_derived_after_as_of() -> None:
    call = _inference_call("inside", "model-a", observed_at=NOW)
    row = _abandoned_attributed_completion("inside")
    assert row.abandonment is not None
    row = replace(
        row,
        abandonment=replace(row.abandonment, as_of=NOW + timedelta(days=8)),
    )
    scope = OperationalReportScope(
        NOW - timedelta(days=1),
        NOW + timedelta(days=1),
        NOW + timedelta(days=7),
    )

    _completions, attributed = scope_model_report_evidence([call], [row], scope)

    assert attributed == []


def test_late_call_neither_counts_nor_makes_a_visible_alias_ambiguous():
    visible = _inference_call(
        "visible", "model-a", observed_at=NOW - timedelta(hours=1)
    ).model_copy(update={"model_call_id": "model-1", "captured_at": NOW})
    late = visible.model_copy(
        update={"inference_call_id": "late", "captured_at": NOW + timedelta(seconds=1)}
    )
    decision = _decision(accepted=True, explicit=True, call_id="model-1").model_copy(
        update={"captured_at": NOW}
    )
    scope = OperationalReportScope.trailing_days(1, as_of=NOW)
    assert scope_model_report_evidence([late, visible], [], scope) == ([visible], [])
    for bounds in (dict(scope=scope), dict(now=NOW)):
        [row] = build_model_report([late, visible], [], decisions=[decision], **bounds)
        assert (row.completions, row.explicit_accepts) == (1, 1)


def test_operational_cohort_excludes_late_calls_before_limit(postgres_store, tmp_path):
    scope = OperationalReportScope.trailing_days(1, as_of=NOW, max_inference_calls=1)
    for name, delay in (("visible", 0), ("late", 1)):
        postgres_store.store_inference_call(
            _inference_call(
                name, "model-a", observed_at=NOW - timedelta(hours=1)
            ).model_copy(update={"captured_at": NOW + timedelta(seconds=delay)})
        )
    report = generate_operational_model_report(
        postgres_store, MirrorManager(tmp_path / "mirrors"), ORG, scope, now=NOW
    )
    assert [call.inference_call_id for call in report.completions] == ["visible"]
    assert report.result.rows[0].completions == 1


def test_model_report_result_uses_explicit_scope() -> None:
    calls = [
        _inference_call("inside", "model-a", observed_at=NOW),
        _inference_call("outside", "model-a", observed_at=NOW - timedelta(days=40)),
    ]
    scope = OperationalReportScope(
        NOW - timedelta(days=30),
        NOW + timedelta(days=1),
        NOW + timedelta(days=7),
    )

    result = build_model_report_result(calls, [], scope=scope)

    assert len(result.rows) == 1
    assert result.rows[0].model == "model-a"
    assert result.rows[0].completions == 1


@pytest.mark.parametrize(
    "scope", [None, OperationalReportScope.trailing_days(1, as_of=NOW)]
)
def test_model_report_rejects_detached_summary(scope) -> None:
    summary = AbandonmentSummary(abandoned_sessions=1, negative_completions=1)
    with pytest.raises(TypeError, match="unexpected keyword argument 'abandonment'"):
        build_model_report_result([], [], scope=scope, abandonment=summary)


def test_model_evidence_rejects_incompatible_scope(postgres_store) -> None:
    scope = OperationalReportScope.trailing_days(1, as_of=NOW)
    context = build_repository_context([], [], ORG, as_of=NOW)
    with postgres_store.read_snapshot() as snapshot:
        source = dict(
            snapshot=snapshot,
            org_id=ORG,
            context=context,
            policy=AttributedCompletionPolicy(),
            supporting_fact_limit=10,
        )
        with pytest.raises(TypeError, match="unexpected keyword argument 'scope'"):
            _HistoricalModelEvidence(**source, scope=scope)
        with pytest.raises(ValueError, match="requires an operational scope"):
            _BoundedModelEvidence(**source, scope=None)
        with pytest.raises(ValueError, match="boundary"):
            _BoundedModelEvidence(
                **source, scope=replace(scope, as_of=NOW + timedelta(seconds=1))
            )
        foreign = dict(source, org_id="other")
        with pytest.raises(ValueError, match="organization"):
            _HistoricalModelEvidence(**foreign)
        with pytest.raises(ValueError, match="organization"):
            _BoundedModelEvidence(**foreign, scope=scope)


def _sha(seed: str) -> str:
    """A valid full-length commit sha, deterministic per seed name."""
    return hashlib.sha1(seed.encode()).hexdigest()


def _inference_call(
    inference_call_id: str,
    model: str | None,
    *,
    observed_at: datetime = NOW,
    session_id: str = "sess-1",
) -> InferenceCall:
    return InferenceCall(
        inference_call_id=inference_call_id,
        org_id=ORG,
        session_id=session_id,
        user_id="dev",
        gateway_provider=GatewayProvider.LITELLM,
        model=model,
        input_messages=[
            InferenceMessage(role="user", parts=[TextPart(content="do it")])
        ],
        output_messages=[
            InferenceMessage(role="assistant", parts=[TextPart(content="done")])
        ],
        observed_at=observed_at,
        captured_at=observed_at,
    )


def _decision(
    *,
    accepted: bool,
    explicit: bool,
    agent_harness: AgentHarness = AgentHarness.CLAUDE_CODE,
    session_id: str = "sess-1",
    call_id: str | None = None,
) -> DeveloperDecision:
    return DeveloperDecision(
        org_id=ORG,
        session_id=session_id,
        user_id="dev",
        agent_harness=agent_harness,
        file_path="a.py",
        verdict_kind=(
            ("explicit_accept" if accepted else "explicit_reject")
            if explicit
            else ("implicit_apply" if accepted else "policy_deny")
        ),
        interaction_mode=InteractionMode.AGENT,
        call_ref_kind=call_id and ("tool_call" if call_id == "tool" else "model_call"),
        call_ref_id=call_id,
        occurred_at=NOW,
    )


def _ci_outcome(
    result: CIResult,
    *,
    commit_sha: str = _sha("sha1"),
    repo: str = REPO,
    workflow_name: str = WORKFLOW_CI,
    run_id: str | None = None,
    run_attempt: int | None = None,
) -> CIOutcome:
    return CIOutcome(
        org_id=ORG,
        provider=CIProvider.GITHUB_ACTIONS,
        run_id=run_id or f"run/{commit_sha}/{workflow_name}/{result}",
        run_attempt=run_attempt,
        repo=repo,
        commit_sha=commit_sha,
        branch="main",
        result=result,
        workflow_name=workflow_name,
        run_url=f"run/{commit_sha}",
        captured_at=NOW,
        **_repo_identity_kwargs(repo),
    )


def _attributed_completion(
    inference_call_id: str,
    *,
    score: float = 0.9,
    decisions: list[DeveloperDecision] | None = None,
    ci_outcomes: list[CIOutcome] | None = None,
    commit_sha: str = _sha("sha1"),
    repo: str = REPO,
    observed: bool = True,
    session_id: str = "sess-1",
) -> AttributedCompletion:
    return AttributedCompletion(
        org_id=ORG,
        session_id=session_id,
        inference_call_id=inference_call_id,
        repo=repo,
        commit_sha=commit_sha,
        file_path="a.py",
        similarity_score=score,
        attribution_source=AttributionSource.GIT_NOTES,
        decisions=decisions or [],
        ci_outcomes=ci_outcomes or [],
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        split="train",
        repository_identity=_repo_identity(repo),
        session_commit_observations=(
            SessionCommitObservation(
                observation_id=f"observation/{repo}/{commit_sha}",
                org_id=ORG,
                repo=repo,
                commit_sha=commit_sha,
                session_id=session_id,
                captured_at=NOW,
                **_repo_identity_kwargs(repo),
            ),
        )
        if observed
        else (),
    )


def _abandoned_attributed_completion(inference_call_id: str) -> AttributedCompletion:
    return AttributedCompletion(
        org_id=ORG,
        session_id="sess-1",
        inference_call_id=inference_call_id,
        repo=None,
        commit_sha=None,
        file_path=None,
        similarity_score=None,
        attribution_source=None,
        decisions=[_decision(accepted=True, explicit=True)],
        ci_outcomes=[],
        provenance=Provenance(policy_version="3", quarantine_revision=0),
        split="train",
        abandonment=SessionAbandonment(
            org_id=ORG,
            session_id="sess-1",
            accepted_decisions=1,
            explicit_accepted_decisions=1,
            last_decision_at=NOW,
            as_of=NOW,
            provenance=Provenance(policy_version="2", quarantine_revision=0),
        ),
    )


def _fate(
    observation_id: str,
    call_id: str,
    fate: EditFate,
    *,
    external_lines_added: int | None = None,
    external_lines_removed: int | None = None,
) -> Fate:
    return Fate(
        observation_id=observation_id,
        org_id=ORG,
        agent_harness=AgentHarness.CLAUDE_CODE,
        session_id="sess-1",
        call_ref_kind=call_id and ("tool_call" if call_id == "tool" else "model_call"),
        call_ref_id=call_id,
        score={
            EditFate.DELETED: 0.0,
            EditFate.PARTIALLY_MODIFIED: 0.5,
            EditFate.UNMODIFIED: 1.0,
        }[fate],
        fate=fate,
        external_lines_added=external_lines_added,
        external_lines_removed=external_lines_removed,
        provenance=Provenance(policy_version="1", quarantine_revision=3),
    )


@pytest.mark.parametrize("builder", [build_model_report, build_model_report_result])
@pytest.mark.parametrize("explicit", [True, False])
def test_direct_model_decisions_and_fates_need_no_attribution(builder, explicit):
    call = _inference_call("call", "model-a").model_copy(
        update={
            "output_messages": [
                InferenceMessage(
                    role="assistant",
                    parts=[ToolCallPart(id="tool", name="Edit", arguments={})],
                )
            ]
        }
    )
    decisions = [
        _decision(accepted=accepted, explicit=explicit, call_id="tool").model_copy(
            update={"captured_at": NOW}
        )
        for accepted in (True, False)
    ]
    fate_result = FateResult(
        fates=[
            _fate("observation", "tool", EditFate.UNMODIFIED, external_lines_added=1)
        ]
    )
    expected = None
    for population in (decisions, list(reversed(decisions)), decisions * 2):
        report = builder(
            [call], [], now=NOW, decisions=population, fate_result=fate_result
        )
        row = report[0] if isinstance(report, list) else report.rows[0]
        assert row.explicit_accepts == row.explicit_rejects == int(explicit)
        assert row.explicit_rejects_by_agent_harness == (
            {"claude-code": 1} if explicit else {}
        )
        assert row.fates == {"unmodified": 1}
        assert row.explicit_accept_fates == ({"unmodified": 1} if explicit else {})
        assert row.fates_with_external_changes == {"unmodified": 1}
        assert row.attributed_inference_calls == row.ci_linked == row.ci_passed == 0
        assert row.provenance.policy_version == "7"
        if expected is not None:
            assert report == expected
        expected = report


@pytest.mark.parametrize("builder", [build_model_report, build_model_report_result])
@pytest.mark.parametrize(
    "case,reason",
    [
        ("ambiguous", "ambiguous_decision_call_ref"),
        ("wrong-org", "unmatched_decision_call_ref"),
        ("wrong-session", "unmatched_decision_call_ref"),
        ("unmatched", "unmatched_decision_call_ref"),
        ("keyless", "missing_decision_call_ref"),
        ("late", None),
    ],
)
def test_direct_model_decision_attachment_preserves_scope_and_losses(
    builder, case, reason, caplog
):
    call = _inference_call("inside", "model-a").model_copy(
        update={
            "model_call_id": "gateway",
            "observed_at": NOW - timedelta(hours=1),
            "captured_at": NOW - timedelta(hours=1),
        }
    )
    decision = _decision(accepted=True, explicit=True, call_id="gateway").model_copy(
        update={"captured_at": NOW}
    )
    calls = [call]
    if case == "ambiguous":
        # Uniqueness precedes the report cohort.
        calls.append(
            _inference_call(
                "outside",
                "model-b",
                observed_at=NOW - timedelta(days=40),
            ).model_copy(update={"model_call_id": "gateway"})
        )
    else:
        update = {
            "wrong-org": {"org_id": "other-org"},
            "wrong-session": {"session_id": "other-session"},
            "unmatched": {"call_ref_id": "other"},
            "keyless": {"call_ref_kind": None, "call_ref_id": None},
            "late": {"captured_at": NOW + timedelta(microseconds=1)},
        }[case]
        decision = decision.model_copy(update=update)
    scope = OperationalReportScope(NOW - timedelta(days=1), NOW, NOW)
    for population in (calls, list(reversed(calls))):
        report = builder(population, [], scope=scope, decisions=[decision])
        rows = report if isinstance(report, list) else report.rows
        assert [row.model for row in rows] == ["model-a"]
        assert rows[0].explicit_accepts == 0
    if reason is not None:
        assert f"reason={reason}" in caplog.text


def test_direct_model_decisions_are_authoritative_over_artifact_fanout():
    call = _inference_call("call", "model-a").model_copy(
        update={"model_call_id": "model-1"}
    )
    accept = _decision(accepted=True, explicit=True, call_id="model-1").model_copy(
        update={"captured_at": NOW}
    )
    reject = _decision(accepted=False, explicit=True, call_id="model-1")
    artifacts = [
        _attributed_completion("call", decisions=[accept, reject]),
        replace(
            _attributed_completion("call", decisions=[accept, reject]), file_path="b.py"
        ),
    ]
    [row] = build_model_report([call], artifacts, now=NOW, decisions=[accept, accept])
    assert row.explicit_accepts == 1
    assert row.explicit_rejects == 0
    [empty] = build_model_report([call], artifacts, now=NOW, decisions=[])
    assert empty.explicit_accepts == empty.explicit_rejects == 0


@pytest.mark.parametrize("builder", [build_model_report, build_model_report_result])
def test_direct_model_decision_as_of_does_not_move_the_call_cohort(builder):
    call = _inference_call(
        "call", "model-a", observed_at=NOW - timedelta(days=25)
    ).model_copy(update={"model_call_id": "model-1"})
    decision = _decision(accepted=True, explicit=True, call_id="model-1").model_copy(
        update={"captured_at": NOW}
    )
    scope = OperationalReportScope(
        NOW - timedelta(days=30), NOW - timedelta(days=20), NOW
    )

    report = builder([call], [], scope=scope, decisions=[decision])

    [row] = report if isinstance(report, list) else report.rows
    assert row.completions == row.explicit_accepts == 1
    assert row.since_days == 10


def test_model_report_counts_joined_fates_once_per_observation() -> None:
    accepted = _decision(accepted=True, explicit=True, call_id="call-accepted")
    implicit = _decision(accepted=True, explicit=False, call_id="call-implicit")
    model_a = _inference_call("a", "model-a")
    model_b = _inference_call("b", "model-b")
    # Repeated Attributed-completion attachment for model A must not multiply
    # one Edit observation.
    attributed = [
        _attributed_completion("a", decisions=[accepted]),
        _attributed_completion("a", decisions=[accepted], commit_sha=_sha("other")),
        _attributed_completion("b", decisions=[implicit]),
    ]
    fate_result = FateResult(
        fates=[
            _fate("o-accepted", "call-accepted", EditFate.DELETED),
            _fate(
                "o-implicit",
                "call-implicit",
                EditFate.PARTIALLY_MODIFIED,
                external_lines_removed=2,
            ),
            _fate("o-unmatched", "call-unmatched", EditFate.UNMODIFIED),
        ],
        skipped=Counter({"invalid_score": 2}),
        provenance=Provenance(policy_version="1", quarantine_revision=3),
    )

    rows = build_model_report(
        [model_b, model_a], attributed, now=NOW, fate_result=fate_result
    )

    assert rows[0].model == "model-a"
    assert rows[0].fates == {"deleted": 1}
    assert rows[0].explicit_accept_fates == {"deleted": 1}
    assert rows[0].fates_with_external_changes == {}
    assert rows[1].model == "model-b"
    assert rows[1].fates == {"partially_modified": 1}
    assert rows[1].explicit_accept_fates == {}
    assert rows[1].fates_with_external_changes == {"partially_modified": 1}


def test_model_report_result_carries_global_fate_diagnostics() -> None:
    provenance = Provenance(policy_version="1", quarantine_revision=4)
    fate_result = FateResult(
        skipped=Counter({"scorer_error": 1}), provenance=provenance
    )

    result = build_model_report_result([], [], now=NOW, fate_result=fate_result)

    assert result.fate_skipped == {"scorer_error": 1}
    assert result.fate_provenance == provenance


def test_model_report_fate_counts_are_independent_of_input_order() -> None:
    decision = _decision(accepted=True, explicit=True, call_id="call-1")
    completions = [_inference_call("b", "model-b"), _inference_call("a", "model-a")]
    attributed = [
        _attributed_completion("b", decisions=[decision]),
        _attributed_completion("a", decisions=[decision]),
    ]
    fate_result = FateResult(
        fates=[_fate("o-1", "call-1", EditFate.UNMODIFIED)],
        provenance=Provenance(policy_version="1", quarantine_revision=0),
    )

    assert build_model_report(
        completions, attributed, now=NOW, fate_result=fate_result
    ) == build_model_report(
        list(reversed(completions)),
        list(reversed(attributed)),
        now=NOW,
        fate_result=fate_result,
    )


def test_abandonment_does_not_inflate_attribution_or_similarity_metrics() -> None:
    completions = [
        _inference_call("c-attributed", "model-a"),
        _inference_call("c-abandoned", "model-a"),
    ]
    attributed = _attributed_completion("c-attributed", score=0.75)
    abandoned = _abandoned_attributed_completion("c-abandoned")

    [row] = build_model_report(completions, [attributed, abandoned], now=NOW)

    assert row.attributed_inference_calls == 1
    assert row.attribution_rate == 0.5
    assert row.mean_similarity == 0.75


def test_model_report_accepts_inference_call_facts() -> None:
    labeled = _attributed_completion("v2-call")

    [row] = build_model_report(
        [_inference_call("v2-call", "model-v2")], [labeled], now=NOW
    )

    assert row.model == "model-v2"
    assert row.completions == 1
    assert row.attributed_inference_calls == 1
    assert (
        build_model_report([_inference_call("model-absent", None)], [], now=NOW) == []
    )


def test_model_report_result_carries_attribution_share_and_alerts() -> None:
    share = RepoAttributionShare(
        org_id=ORG,
        repo=REPO,
        window_start=NOW - timedelta(days=30),
        window_end=NOW,
        agent_plausible_commits=4,
        git_notes_attributed=0,
        jaccard_attributed=3,
        unattributed=1,
        git_notes_share=0.0,
        git_notes_share_ci=(0.0, 0.4899),
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        repository_identity=_repo_identity(REPO),
    )
    alert = AttributionShareAlert(
        org_id=ORG,
        repo=REPO,
        kind=AttributionShareAlertKind.ZERO_SHARE_NONZERO_ACTIVITY,
        current=share,
        baseline=None,
        reason="4 agent-plausible commits with zero git-notes attribution",
        repository_identity=_repo_identity(REPO),
    )

    result = build_model_report_result(
        [],
        [],
        now=NOW,
        attribution_share=[share],
        attribution_alerts=[alert],
    )

    assert result.attribution_share == [share]
    assert result.attribution_alerts == [alert]


def _recovery_sample() -> RecoverySample:
    return RecoverySample(
        provider=CIProvider.GITHUB_ACTIONS,
        ci_instance_host="ci.example.com",
        workflow_id="tests",
        org_id=ORG,
        repo=REPO,
        branch="main",
        workflow_name="tests",
        workflow_path=".github/workflows/tests.yml",
        failed_commit_sha="a" * 40,
        fixed_commit_sha="b" * 40,
        failed_outcome_id="failed",
        fixed_outcome_id="fixed",
        recovery_diff="diff --git a/a.py b/a.py\n",
        failed_inference_call_ids=[],
        fixed_inference_call_ids=[],
        provenance=CIProvenance("6", 0, commit_verdict=CommitVerdictPolicy()),
        repository_identity=_repo_identity(REPO),
    )


def test_two_model_exact_counts_rates_and_sort_order() -> None:
    # "gpt-4o": 2 completions, 1 attributed (1 attributed completion), CI-linked+passed,
    # one explicit accept.
    gpt_c1 = _inference_call("gpt-c1", "gpt-4o")
    gpt_c2 = _inference_call("gpt-c2", "gpt-4o")
    gpt_attributed_completion = _attributed_completion(
        "gpt-c1",
        score=0.8,
        decisions=[_decision(accepted=True, explicit=True)],
        ci_outcomes=[_ci_outcome(CIResult.PASSED)],
    )

    # "claude-sonnet-5": 3 completions, 2 attributed (2 attributed_completions), one
    # CI-linked-but-failed, one explicit reject, one implicit accept (must
    # not count).
    claude_c1 = _inference_call("claude-c1", "claude-sonnet-5")
    claude_c2 = _inference_call("claude-c2", "claude-sonnet-5")
    claude_c3 = _inference_call("claude-c3", "claude-sonnet-5")
    claude_attributed_completion_1 = _attributed_completion(
        "claude-c1",
        score=0.6,
        decisions=[_decision(accepted=False, explicit=True)],
        ci_outcomes=[_ci_outcome(CIResult.FAILED, commit_sha=_sha("sha2"))],
        commit_sha=_sha("sha2"),
    )
    claude_attributed_completion_2 = _attributed_completion(
        "claude-c2",
        score=0.4,
        decisions=[_decision(accepted=True, explicit=False)],  # implicit
        commit_sha=_sha("sha3"),
    )

    completions = [gpt_c1, gpt_c2, claude_c1, claude_c2, claude_c3]
    attributed_completions = [
        gpt_attributed_completion,
        claude_attributed_completion_1,
        claude_attributed_completion_2,
    ]

    rows = build_model_report(completions, attributed_completions, now=NOW)

    assert [r.model for r in rows] == ["claude-sonnet-5", "gpt-4o"]

    claude, gpt = rows

    assert claude == ModelOutcomeReport(
        model="claude-sonnet-5",
        since_days=None,
        completions=3,
        attributed_inference_calls=2,
        attribution_rate=2 / 3,
        attribution_rate_ci=wilson_score_interval(2, 3),
        ci_linked=1,
        ci_passed=0,
        ci_pass_rate=0.0,
        ci_pass_rate_ci=wilson_score_interval(0, 1),
        explicit_accepts=0,
        explicit_rejects=1,
        mean_similarity=(0.6 + 0.4) / 2,
        provenance=CIProvenance("7", 0, commit_verdict=CommitVerdictPolicy()),
        grain=CIGrain.COMMIT,
        attributed_commits=2,
        ci_failures_by_workflow={WORKFLOW_CI: 1},
        explicit_rejects_by_agent_harness={"claude-code": 1},
        session_commit_observation_ids=tuple(
            sorted(f"observation/{REPO}/{_sha(sha)}" for sha in ("sha2", "sha3"))
        ),
    )
    assert gpt == ModelOutcomeReport(
        model="gpt-4o",
        since_days=None,
        completions=2,
        attributed_inference_calls=1,
        attribution_rate=0.5,
        attribution_rate_ci=wilson_score_interval(1, 2),
        ci_linked=1,
        ci_passed=1,
        ci_pass_rate=1.0,
        ci_pass_rate_ci=wilson_score_interval(1, 1),
        explicit_accepts=1,
        explicit_rejects=0,
        mean_similarity=0.8,
        provenance=CIProvenance("7", 0, commit_verdict=CommitVerdictPolicy()),
        grain=CIGrain.COMMIT,
        attributed_commits=1,
        session_commit_observation_ids=(f"observation/{REPO}/{_sha('sha1')}",),
    )


# ── since_days windows both numerator and denominator ───────────────────────


def test_since_days_window_excludes_old_completions_from_both_sides() -> None:
    recent = _inference_call("recent", "gpt-4o", observed_at=NOW - timedelta(days=1))
    old = _inference_call(
        "old", "gpt-4o", observed_at=NOW - timedelta(days=40), session_id="sess-2"
    )
    recent_attributed_completion = _attributed_completion("recent", score=1.0)
    old_attributed_completion = _attributed_completion(
        "old", score=0.5, commit_sha=_sha("sha-old")
    )

    rows = build_model_report(
        [recent, old],
        [recent_attributed_completion, old_attributed_completion],
        since_days=7,
        now=NOW,
    )

    assert len(rows) == 1
    row = rows[0]
    # The old completion is dropped from the denominator (completions) AND
    # its attributed completion from the numerator (attributed_inference_calls) — not just one.
    assert row.completions == 1
    assert row.attributed_inference_calls == 1
    assert row.mean_similarity == 1.0  # only the recent attributed completion's score


def test_since_days_window_can_exclude_a_model_entirely() -> None:
    old = _inference_call("old", "gpt-4o", observed_at=NOW - timedelta(days=40))
    rows = build_model_report([old], [], since_days=7, now=NOW)
    assert rows == []


# ── zero-division safety ────────────────────────────────────────────────────


def test_zero_attributions_yields_zero_rates_never_crashes() -> None:
    completion = _inference_call("c1", "gpt-4o")
    rows = build_model_report([completion], [], now=NOW)

    assert len(rows) == 1
    row = rows[0]
    assert row.completions == 1
    assert row.attributed_inference_calls == 0
    # One call without a commit measures zero. No CI trial measures nothing.
    assert row.attribution_rate == 0.0
    assert row.attribution_rate_ci == wilson_score_interval(0, 1)
    assert row.attributed_commits == 0
    assert row.ci_linked == 0
    assert row.ci_passed == 0
    assert row.ci_pass_rate is None
    assert row.ci_pass_rate_ci is None
    assert row.explicit_accepts == 0
    assert row.explicit_rejects == 0
    assert row.ci_failures_by_workflow == {}
    assert row.explicit_rejects_by_agent_harness == {}
    assert row.mean_similarity is None


def test_no_completions_or_attributed_completions_yields_empty_report() -> None:
    assert build_model_report([], []) == []


# ── Wilson score confidence intervals ──────────────────────────────────────


def test_wilson_score_interval_matches_hand_checked_reference_case() -> None:
    # Hand-checked 95% Wilson score interval for k=8 successes out of n=10
    # trials, using z=1.9599639845400534. math.isclose (not exact equality)
    # since the last bit of a sqrt/NormalDist computation can legitimately
    # differ by 1 ULP across platforms/library versions.
    lower, upper = wilson_score_interval(8, 10)
    assert math.isclose(lower, 0.4901624715366419, rel_tol=1e-9)
    assert math.isclose(upper, 0.9433178485456246, rel_tol=1e-9)


def test_wilson_score_interval_one_hundred_percent_small_n_is_not_wald() -> None:
    lower, upper = wilson_score_interval(3, 3)

    assert lower < 1.0
    assert upper <= 1.0
    assert (lower, upper) != (1.0, 1.0)


def test_repeated_calls_keep_attribution_rate_but_withhold_its_interval() -> None:
    completions = [_inference_call(f"c{i}", "gpt-4o") for i in range(10)]
    attributed_completions = [
        _attributed_completion(f"c{i}", ci_outcomes=[_ci_outcome(CIResult.PASSED)])
        for i in range(8)
    ]

    [row] = build_model_report(completions, attributed_completions, now=NOW)

    assert row.attribution_rate == 0.8
    assert row.attributed_commits == 1
    assert row.attribution_rate_ci is None
    assert row.attribution_rate_ci_unavailable_reason == "repeated_commit_calls"
    assert row.ci_pass_rate == 1.0
    assert row.ci_pass_rate_ci == wilson_score_interval(1, 1)


# ── implicit signals never inflate accept/reject columns ───────────────────


def test_implicit_only_decision_does_not_inflate_accept_reject_columns() -> None:
    completion = _inference_call("c1", "gpt-4o")
    attributed_completion = _attributed_completion(
        "c1",
        decisions=[
            _decision(accepted=True, explicit=False),
            _decision(accepted=False, explicit=False),
        ],
    )

    rows = build_model_report([completion], [attributed_completion], now=NOW)

    assert len(rows) == 1
    row = rows[0]
    assert row.explicit_accepts == 0
    assert row.explicit_rejects == 0
    # The attributed completion itself still counts toward attribution — only the acceptance
    # columns are blind to implicit-only decisions.
    assert row.attributed_inference_calls == 1


def test_mixed_explicit_and_implicit_decisions_count_only_explicit() -> None:
    completion = _inference_call("c1", "gpt-4o")
    attributed_completion = _attributed_completion(
        "c1",
        decisions=[
            _decision(accepted=True, explicit=True),
            _decision(accepted=True, explicit=False),
            _decision(accepted=False, explicit=True),
        ],
    )

    rows = build_model_report([completion], [attributed_completion], now=NOW)

    row = rows[0]
    assert row.explicit_accepts == 1
    assert row.explicit_rejects == 1


def test_explicit_rejects_break_down_by_agent_harness_and_ignore_implicit() -> None:
    completion = _inference_call("c1", "gpt-4o")
    attributed_completion = _attributed_completion(
        "c1",
        decisions=[
            _decision(
                accepted=False,
                explicit=True,
                agent_harness=AgentHarness.CLAUDE_CODE,
            ),
            _decision(
                accepted=False,
                explicit=True,
                agent_harness=AgentHarness.COPILOT,
            ),
            _decision(
                accepted=False,
                explicit=False,
                agent_harness=AgentHarness.CODEX,
            ),
            _decision(
                accepted=True,
                explicit=True,
                agent_harness=AgentHarness.CODEX,
            ),
        ],
    )

    [row] = build_model_report([completion], [attributed_completion], now=NOW)

    assert row.explicit_rejects == 2
    assert row.explicit_rejects_by_agent_harness == {
        "claude-code": 1,
        "copilot": 1,
    }


# ── CI: any-passed, non-empty-linked ────────────────────────────────────────


def test_ci_linked_uses_numbered_retry_verdict_instead_of_any_pass() -> None:
    completion = _inference_call("c1", "gpt-4o")
    attributed_completion = _attributed_completion(
        "c1",
        ci_outcomes=[
            _ci_outcome(
                CIResult.FAILED,
                commit_sha=_sha("sha1"),
                run_id="run/retry",
                run_attempt=1,
            ),
            _ci_outcome(
                CIResult.PASSED,
                commit_sha=_sha("sha1"),
                run_id="run/retry",
                run_attempt=2,
            ),
        ],
    )

    rows = build_model_report([completion], [attributed_completion], now=NOW)
    row = rows[0]
    assert row.ci_linked == 1
    assert row.ci_passed == 1
    assert row.ci_failures_by_workflow == {}
    assert row.ci_pass_rate == 1.0


@pytest.mark.parametrize(
    "result",
    [
        CIResult.ERROR,
        CIResult.TIMED_OUT,
        CIResult.CANCELLED,
        CIResult.SKIPPED,
        CIResult.NEUTRAL,
        CIResult.UNKNOWN,
    ],
)
def test_ci_pass_rate_excludes_non_verdict_outcomes(result: CIResult) -> None:
    completion = _inference_call("c1", "gpt-4o")
    attributed_completion = _attributed_completion(
        "c1",
        ci_outcomes=[_ci_outcome(result)],
    )

    [row] = build_model_report([completion], [attributed_completion], now=NOW)

    assert row.ci_linked == 0
    assert row.ci_passed == 0
    assert row.ci_pass_rate is None


def test_ambiguous_workflows_do_not_create_report_failures() -> None:
    model_a = _inference_call("a1", "model-a")
    model_b = _inference_call("b1", "model-b", session_id="sess-2")
    attributed_completions = [
        _attributed_completion(
            "a1",
            ci_outcomes=[
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha-a"),
                    workflow_name=WORKFLOW_LINT,
                ),
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha-a"),
                    workflow_name=WORKFLOW_TESTS,
                ),
                _ci_outcome(
                    CIResult.PASSED,
                    commit_sha=_sha("sha-a"),
                    workflow_name=WORKFLOW_CI,
                ),
            ],
            commit_sha=_sha("sha-a"),
        ),
        _attributed_completion(
            "b1",
            session_id="sess-2",
            ci_outcomes=[
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha-b"),
                    workflow_name=WORKFLOW_TESTS,
                )
            ],
            commit_sha=_sha("sha-b"),
        ),
    ]

    rows = build_model_report([model_b, model_a], attributed_completions, now=NOW)

    assert {r.model: r.ci_failures_by_workflow for r in rows} == {
        "model-a": {},
        "model-b": {WORKFLOW_TESTS: 1},
    }


def test_row_for_model_empty_fallback_uses_ci_provenance() -> None:
    from sediment_export.outcome_report import row_for_model

    fallback = row_for_model([], "missing-model", None)
    assert isinstance(fallback.provenance, CIProvenance)
    assert fallback.provenance == CIProvenance(
        "7", 0, commit_verdict=CommitVerdictPolicy()
    )
    assert fallback.completions == 0
    assert fallback.attribution_rate is None
    assert fallback.attribution_rate_ci is None
    assert fallback.attribution_rate_ci_unavailable_reason == "no_trials"
    assert fallback.ci_pass_rate is None
    assert fallback.ci_pass_rate_ci is None
    assert fallback.mean_similarity is None


def test_one_failed_ci_run_on_a_multi_file_commit_counts_once() -> None:
    # Assembly attaches the same CIOutcome to every attributed completion of its
    # commit (the (repo, commit_sha) join): a 3-file commit failing Lint
    # once must report Lint=1, not Lint=3 — mirrors
    # test_one_decision_on_a_multi_file_completion_counts_once's dedup
    # precedent, but keyed on outcome_id instead of decision_id.
    failed_lint = _ci_outcome(
        CIResult.FAILED, commit_sha=_sha("sha1"), workflow_name=WORKFLOW_LINT
    )
    completion = _inference_call("c-1", model="model-a")
    attributed_completions = [
        _attributed_completion(
            "c-1", ci_outcomes=[failed_lint], commit_sha=_sha("sha1")
        ),
        _attributed_completion(
            "c-1", ci_outcomes=[failed_lint], commit_sha=_sha("sha1")
        ),
        _attributed_completion(
            "c-1", ci_outcomes=[failed_lint], commit_sha=_sha("sha1")
        ),
    ]
    [row] = build_model_report([completion], attributed_completions, now=NOW)
    assert row.ci_failures_by_workflow == {WORKFLOW_LINT: 1}


def test_two_distinct_failed_runs_on_the_same_workflow_both_count() -> None:
    # Two different commits, both failing Lint, are two real runs — the
    # outcome_id dedup must not collapse distinct CIOutcomes that merely
    # share a workflow_name.
    completion = _inference_call("c-1", model="model-a")
    attributed_completions = [
        _attributed_completion(
            "c-1",
            ci_outcomes=[
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha1"),
                    workflow_name=WORKFLOW_LINT,
                )
            ],
            commit_sha=_sha("sha1"),
        ),
        _attributed_completion(
            "c-1",
            ci_outcomes=[
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha2"),
                    workflow_name=WORKFLOW_LINT,
                )
            ],
            commit_sha=_sha("sha2"),
        ),
    ]
    [row] = build_model_report([completion], attributed_completions, now=NOW)
    assert row.ci_failures_by_workflow == {WORKFLOW_LINT: 2}


def test_failed_ci_run_without_a_workflow_name_counts_as_unnamed() -> None:
    # A generic /ingest/ci sender may omit workflow_name, leaving the model
    # default "". Keying the breakdown on that prints an unlabeled row
    # ("=3" in the table, {"": 3} in the JSON), so the report labels the
    # absence instead.
    failed_unnamed = _ci_outcome(
        CIResult.FAILED, commit_sha=_sha("sha1"), workflow_name=""
    )
    completion = _inference_call("c-1", model="model-a")
    attributed_completions = [
        _attributed_completion(
            "c-1", ci_outcomes=[failed_unnamed], commit_sha=_sha("sha1")
        ),
    ]
    [row] = build_model_report([completion], attributed_completions, now=NOW)
    assert row.ci_failures_by_workflow == {UNNAMED_WORKFLOW_LABEL: 1}


def test_named_and_unnamed_ci_failures_are_counted_separately() -> None:
    # Labeling an absent name must not relabel a named run, and one named
    # plus one unnamed failure stay two entries rather than merging.
    completion = _inference_call("c-1", model="model-a")
    attributed_completions = [
        _attributed_completion(
            "c-1",
            ci_outcomes=[
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha1"),
                    workflow_name=WORKFLOW_LINT,
                )
            ],
            commit_sha=_sha("sha1"),
        ),
        _attributed_completion(
            "c-1",
            ci_outcomes=[
                _ci_outcome(
                    CIResult.FAILED,
                    commit_sha=_sha("sha2"),
                    workflow_name="",
                )
            ],
            commit_sha=_sha("sha2"),
        ),
    ]
    [row] = build_model_report([completion], attributed_completions, now=NOW)
    assert row.ci_failures_by_workflow == {
        UNNAMED_WORKFLOW_LABEL: 1,
        WORKFLOW_LINT: 1,
    }


def test_attributed_completion_with_no_ci_outcomes_is_not_ci_linked() -> None:
    completion = _inference_call("c1", "gpt-4o")
    attributed_completion = _attributed_completion("c1", ci_outcomes=[])

    rows = build_model_report([completion], [attributed_completion], now=NOW)
    row = rows[0]
    assert row.ci_linked == 0
    assert row.ci_pass_rate is None


# ── CI grain: a multi-file commit's CI outcome must count once ─────────────


def test_multi_file_commit_ci_outcome_counts_once_under_commit_grain() -> None:
    # Assembly attaches the same outcome list to every attributed completion of a
    # commit: a 3-file commit with one CI run must report ci_linked == 1,
    # not 3 — CIGrain.COMMIT is the default, so no explicit policy needed.
    completion = _inference_call("c1", "gpt-4o")
    outcome = _ci_outcome(CIResult.PASSED, commit_sha=_sha("sha1"))
    attributed_completions = [
        _attributed_completion("c1", ci_outcomes=[outcome], commit_sha=_sha("sha1")),
        _attributed_completion("c1", ci_outcomes=[outcome], commit_sha=_sha("sha1")),
        _attributed_completion("c1", ci_outcomes=[outcome], commit_sha=_sha("sha1")),
    ]

    rows = build_model_report([completion], attributed_completions, now=NOW)
    row = rows[0]
    assert row.ci_linked == 1
    assert row.ci_passed == 1
    assert row.ci_pass_rate == 1.0


def test_commit_grain_does_not_over_collapse_distinct_commits() -> None:
    # Two different commits must still be counted separately under
    # CIGrain.COMMIT — the dedup is by commit_sha, not a blanket collapse.
    completion = _inference_call("c1", "gpt-4o")
    attributed_completions = [
        _attributed_completion(
            "c1",
            ci_outcomes=[_ci_outcome(CIResult.PASSED, commit_sha=_sha("sha1"))],
            commit_sha=_sha("sha1"),
        ),
        _attributed_completion(
            "c1",
            ci_outcomes=[_ci_outcome(CIResult.FAILED, commit_sha=_sha("sha2"))],
            commit_sha=_sha("sha2"),
        ),
    ]

    rows = build_model_report([completion], attributed_completions, now=NOW)
    row = rows[0]
    assert row.ci_linked == 2
    assert row.ci_passed == 1
    assert row.ci_pass_rate == 0.5


def test_same_sha_in_two_repos_counts_as_two_commits() -> None:
    # Forks share commit SHAs, so the commit-grain dedup keys on
    # (repo, commit_sha) — the ci join's own key, never sha alone. The same
    # sha in two repos is two distinct CI trials, and the passed one must
    # not be clobbered by the failed one in either input order.
    fork = "acme-corp/backend-fork"
    completion = _inference_call("c1", "gpt-4o")
    t_pass = _attributed_completion("c1", ci_outcomes=[_ci_outcome(CIResult.PASSED)])
    t_fail = _attributed_completion(
        "c1", ci_outcomes=[_ci_outcome(CIResult.FAILED, repo=fork)], repo=fork
    )

    for attributed_completions in ([t_pass, t_fail], [t_fail, t_pass]):
        row = build_model_report([completion], attributed_completions, now=NOW)[0]
        assert row.ci_linked == 2
        assert row.ci_passed == 1
        assert row.ci_pass_rate == 0.5


def test_two_completions_on_one_commit_count_one_ci_trial() -> None:
    # The commit-grain dedup also collapses completion fan-out: two
    # completions attributed to the same commit share its single CI run,
    # so it is one trial, not two.
    completions = [_inference_call("c1", "gpt-4o"), _inference_call("c2", "gpt-4o")]
    outcome = _ci_outcome(CIResult.PASSED)
    attributed_completions = [
        _attributed_completion("c1", ci_outcomes=[outcome]),
        _attributed_completion("c2", ci_outcomes=[outcome]),
    ]

    row = build_model_report(completions, attributed_completions, now=NOW)[0]
    assert row.ci_linked == 1
    assert row.ci_passed == 1


# ── a attributed completion whose completion is missing is dropped, never guessed at ──────


def test_attributed_completion_with_unresolvable_inference_call_id_is_dropped() -> None:
    completion = _inference_call("c1", "gpt-4o")
    orphan_attributed_completion = _attributed_completion("does-not-exist")

    rows = build_model_report([completion], [orphan_attributed_completion], now=NOW)

    assert len(rows) == 1
    assert rows[0].attributed_inference_calls == 0


def test_one_decision_on_a_multi_file_completion_counts_once() -> None:
    # Assembly attaches the same decision to every attributed completion of its
    # completion (org-scope call_id join): a 3-file commit with one explicit
    # accept must report 1 accept, not 3.
    accept = _decision(accepted=True, explicit=True)
    completion = _inference_call("c-1", model="model-a")
    attributed_completions = [
        _attributed_completion("c-1", decisions=[accept], commit_sha=_sha("sha1")),
        _attributed_completion("c-1", decisions=[accept], commit_sha=_sha("sha1")),
        _attributed_completion("c-1", decisions=[accept], commit_sha=_sha("sha1")),
    ]
    [row] = build_model_report([completion], attributed_completions)
    assert row.explicit_accepts == 1
    assert row.explicit_rejects == 0


# ── recovery-pair yield ────────────────────────────────────────────────────


EMPTY_DIFF_SIZE_STATS = DiffSizeStats(
    count=0, min=None, median=None, p90=None, max=None, histogram={}
)


def test_recovery_yield_report_counts_failed_runs_pairs_and_skips() -> None:
    recovery = RecoveryResult(
        pairs=[_recovery_sample()],
        skipped=Counter({"mirror_absent": 2, "diff_oversized": 1}),
    )

    row = build_recovery_yield_report(
        [
            _ci_outcome(CIResult.FAILED, commit_sha="a" * 40),
            _ci_outcome(CIResult.FAILED, commit_sha="b" * 40),
            _ci_outcome(CIResult.PASSED, commit_sha="c" * 40),
            _ci_outcome(CIResult.CANCELLED, commit_sha="d" * 40),
        ],
        recovery,
    )

    assert row == RecoveryYieldReport(
        total_failed_ci_runs=2,
        recovery_pairs=1,
        recovery_yield_rate=0.5,
        skipped=Counter({"mirror_absent": 2, "diff_oversized": 1}),
        diff_size_distribution=RecoveryDiffSizeDistribution(
            max_recovery_diff_lines=200,
            kept=EMPTY_DIFF_SIZE_STATS,
            dropped=EMPTY_DIFF_SIZE_STATS,
        ),
    )


def test_recovery_yield_report_zero_failed_runs_has_zero_rate() -> None:
    row = build_recovery_yield_report([], RecoveryResult())

    assert row.total_failed_ci_runs == 0
    assert row.recovery_pairs == 0
    assert row.recovery_yield_rate == 0.0
    assert row.skipped == Counter()
    assert row.diff_size_distribution == RecoveryDiffSizeDistribution(
        max_recovery_diff_lines=200,
        kept=EMPTY_DIFF_SIZE_STATS,
        dropped=EMPTY_DIFF_SIZE_STATS,
    )


def test_recovery_yield_report_summarizes_diff_sizes_at_cap_boundary() -> None:
    recovery = RecoveryResult(
        pairs=[_recovery_sample(), _recovery_sample(), _recovery_sample()],
        skipped=Counter({"diff_oversized": 2}),
        max_recovery_diff_lines=10,
        kept_diff_line_counts=[2, 9, 10],
        dropped_diff_line_counts=[11, 30],
    )

    row = build_recovery_yield_report(
        [_ci_outcome(CIResult.FAILED, commit_sha=f"{n:040x}") for n in range(5)],
        recovery,
    )

    assert row.diff_size_distribution == RecoveryDiffSizeDistribution(
        max_recovery_diff_lines=10,
        kept=DiffSizeStats(
            count=3,
            min=2,
            median=9,
            p90=10,
            max=10,
            histogram={"1-5": 1, "6-10": 2},
        ),
        dropped=DiffSizeStats(
            count=2,
            min=11,
            median=20.5,
            p90=30,
            max=30,
            histogram={"11-25": 1, "26-50": 1},
        ),
    )


def test_inferred_commit_cannot_enter_factual_ci_counts_but_decision_remains():
    call = _inference_call("observation-gap", "model-a", observed_at=NOW)
    row = _attributed_completion(
        call.inference_call_id,
        decisions=[_decision(accepted=True, explicit=True)],
        observed=False,
        ci_outcomes=[_ci_outcome(CIResult.PASSED)],
    )
    result = build_model_report([call], [row], now=NOW)[0]
    assert result.ci_linked == 0
    assert result.ci_passed == 0
    assert result.explicit_accepts == 1
    assert result.session_commit_unobserved == 1


@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "late",
        "wrong_org",
        "wrong_repo",
        "wrong_commit",
        "wrong_session",
        "absent",
    ],
)
def test_all_public_model_outcome_builders_enforce_qualified_observation_boundary(case):
    call = _inference_call("call", "model")
    row = _attributed_completion(
        "call",
        ci_outcomes=[_ci_outcome(CIResult.PASSED)],
        decisions=[_decision(accepted=True, explicit=True)],
    )
    fact = row.session_commit_observations[0]
    changes = {
        "late": {"captured_at": NOW + timedelta(microseconds=1)},
        "wrong_org": {"org_id": "other"},
        "wrong_repo": {
            "repo": "other/repo",
            "repository_id": _repo_id("other/repo"),
        },
        "wrong_commit": {"commit_sha": "b" * 40},
        "wrong_session": {"session_id": "other"},
    }
    row = replace(
        row,
        session_commit_observations=()
        if case == "absent"
        else (fact.model_copy(update=changes.get(case, {})),),
    )
    rows = [row, replace(row, file_path="second.py")]
    expected = int(case == "matching")
    report = build_model_report_result([call], rows, now=NOW)
    assert report.rows[0].ci_passed == expected
    assert report.rows[0].session_commit_unobserved == 1 - expected
    assert report.rows[0].explicit_accepts == 1
    assert report == build_model_report_result([call], list(reversed(rows)), now=NOW)


@pytest.mark.parametrize("observed", [False, True])
def test_factual_intermediates_gate_before_grain_and_comparison(observed):
    from sediment_export.outcome_report import model_report_inputs
    from sediment_export.significance import compare_report_models

    calls = [_inference_call(name, name) for name in ("model-a", "model-b")]
    rows = [
        _attributed_completion(
            call.inference_call_id,
            observed=observed,
            commit_sha=_sha(call.inference_call_id),
            ci_outcomes=[_ci_outcome(result, commit_sha=_sha(call.inference_call_id))],
            decisions=[_decision(accepted=True, explicit=True)],
        )
        for call, result in zip(calls, (CIResult.PASSED, CIResult.FAILED), strict=True)
    ]
    rows += [replace(row, file_path="second.py") for row in rows]
    results = []
    for population in (rows, list(reversed(rows))):
        _, inputs = model_report_inputs(calls, population, None, NOW)
        assert sum(bool(row.ci_outcomes) for row in inputs) == 4 * observed
        report = build_model_report_result(calls, population, now=NOW)
        assert [row.ci_linked for row in report.rows] == [int(observed)] * 2
        assert [row.session_commit_unobserved for row in report.rows] == [
            int(not observed)
        ] * 2
        assert report.rows[1].ci_failures_by_workflow == ({"CI": 1} if observed else {})
        # These public comparisons receive already-qualified populations.
        comparison = compare_report_models(
            report, "model-a", "model-b", None
        ).ci_pass_rate
        assert comparison.n_a == comparison.n_b == int(observed)
        results.append(report)
    assert results[0] == results[1]


@pytest.mark.parametrize(
    "evidence_lag", [timedelta(), timedelta(hours=12), timedelta(days=7)]
)
def test_explicit_model_cohort_remains_authoritative_in_every_panel(evidence_lag):
    start, end = NOW - timedelta(hours=1), NOW + timedelta(hours=1)
    as_of = end + evidence_lag
    scope = OperationalReportScope(start, end, as_of)
    calls = [
        _inference_call("start", "model-a", observed_at=start),
        _inference_call("inside", "model-a"),
        _inference_call(
            "before", "outside", observed_at=start - timedelta(microseconds=1)
        ),
        _inference_call("end", "outside", observed_at=end),
    ]
    passed = CIOutcome.model_validate(
        {
            **_ci_outcome(CIResult.PASSED).model_dump(),
            "captured_at": as_of,
        }
    )
    late_failed = CIOutcome.model_validate(
        {
            **_ci_outcome(CIResult.FAILED, run_id="late").model_dump(),
            "captured_at": as_of + timedelta(microseconds=1),
        }
    )
    observed = _attributed_completion("start", ci_outcomes=[passed, late_failed])
    observed = replace(
        observed,
        session_commit_observations=(
            SessionCommitObservation.model_validate(
                {
                    **observed.session_commit_observations[0].model_dump(),
                    "captured_at": as_of,
                }
            ),
        ),
    )
    missing = _attributed_completion(
        "inside", observed=False, commit_sha=_sha("missing")
    )
    population = [observed, missing]
    expected = None
    for call_order, row_order in (
        (calls, population),
        (list(reversed(calls)), list(reversed(population))),
    ):
        result = build_model_report_result(call_order, row_order, scope=scope)
        if expected is not None:
            assert result == expected
        expected = result
        [row] = result.rows
        assert row.model == "model-a"
        assert row.completions == row.attributed_inference_calls == 2
        assert row.since_days == 1
        assert row.ci_linked == row.ci_passed == row.session_commit_unobserved == 1
        assert row.ci_failures_by_workflow == {}


@pytest.mark.parametrize("late_evidence", ["call", "ci", "decision"])
def test_model_report_fold_boundary_excludes_late_calls_ci_and_decisions(late_evidence):
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/London")
    boundary = datetime(2026, 10, 25, 1, 30, tzinfo=zone, fold=0)
    late = datetime(2026, 10, 25, 1, 15, tzinfo=zone, fold=1)
    call = _inference_call("inference", "model-a", observed_at=boundary)
    future = _inference_call("future", "future-model", observed_at=late)
    ci = CIOutcome.model_validate(
        {**_ci_outcome(CIResult.PASSED).model_dump(), "captured_at": late}
    )
    decision = DeveloperDecision.model_validate(
        {
            **_decision(accepted=True, explicit=True, call_id="inference").model_dump(),
            "captured_at": late,
            "occurred_at": late,
        }
    )
    call = InferenceCall.model_validate(
        {**call.model_dump(), "model_call_id": "inference"}
    )
    artifact = _attributed_completion("inference", ci_outcomes=[ci])
    result = build_model_report_result(
        [call, future] if late_evidence == "call" else [call],
        [artifact] if late_evidence == "ci" else [],
        decisions=[decision] if late_evidence == "decision" else [],
        now=boundary,
    )
    [row] = result.rows
    assert row.model == "model-a"
    assert row.completions == 1
    assert row.ci_linked == row.explicit_accepts == 0


@pytest.mark.parametrize("fold", [0, 1])
def test_operational_report_compares_boundary_instants(postgres_store, tmp_path, fold):
    from zoneinfo import ZoneInfo

    boundary = datetime(
        2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/London"), fold=fold
    )
    scope = OperationalReportScope.trailing_days(1, as_of=boundary)
    mirrors = MirrorManager(tmp_path / "mirrors")
    report = generate_operational_model_report(
        postgres_store, mirrors, ORG, scope, now=boundary.astimezone(UTC)
    )
    assert report.repository_context.as_of == boundary.astimezone(UTC)

    with pytest.raises(ValueError, match="scope and report boundary differ"):
        generate_operational_model_report(
            postgres_store, mirrors, ORG, scope, now=boundary.replace(fold=1 - fold)
        )


@pytest.mark.parametrize("boundary_kind", ["cohort", "evidence"])
def test_scoped_model_report_preserves_earlier_fold_instants(boundary_kind):
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/London")
    early = datetime(2026, 10, 25, 1, 30, tzinfo=zone, fold=0)
    late = datetime(2026, 10, 25, 1, 15, tzinfo=zone, fold=1)
    scope = OperationalReportScope(
        early - timedelta(days=1),
        late
        if boundary_kind == "cohort"
        else early.astimezone(UTC) + timedelta(minutes=1),
        late,
    )
    call = _inference_call("inference", "model-a", observed_at=early)
    ci = CIOutcome.model_validate(
        {**_ci_outcome(CIResult.PASSED).model_dump(), "captured_at": early}
    )
    decision = DeveloperDecision.model_validate(
        {
            **_decision(accepted=True, explicit=True).model_dump(),
            "captured_at": early,
            "occurred_at": early,
        }
    )
    artifact = _attributed_completion(
        "inference", ci_outcomes=[ci], decisions=[decision]
    )
    result = build_model_report_result([call], [artifact], scope=scope)
    [row] = result.rows
    assert row.completions == row.ci_linked == row.explicit_accepts == 1


def test_scoped_model_report_counts_the_same_lagged_ci_population():
    scope = OperationalReportScope(
        NOW - timedelta(hours=1), NOW + timedelta(hours=1), NOW + timedelta(days=7)
    )
    calls = [_inference_call("left", "model-a"), _inference_call("right", "model-b")]
    artifacts = [
        _attributed_completion(
            identifier,
            repo=repo,
            commit_sha=_sha(identifier),
            ci_outcomes=[
                _ci_outcome(
                    result,
                    repo=repo,
                    commit_sha=_sha(identifier),
                    run_id=f"{repo}/{identifier}",
                )
            ],
        )
        for repo in (REPO, "acme-corp/other")
        for identifier, result in (
            ("left", CIResult.PASSED),
            ("right", CIResult.FAILED),
        )
    ]
    report = build_model_report_result(calls, artifacts, scope=scope)
    left, right = report.rows
    assert left.ci_linked == 2
    assert left.ci_passed == 2
    assert right.ci_linked == 2
    assert right.ci_passed == 0


@pytest.mark.parametrize("scoped", [True, False])
def test_model_report_qualifies_inputs_once(monkeypatch, scoped):
    from unittest.mock import Mock

    from sediment_export import outcome_report

    qualify = Mock(wraps=outcome_report.model_report_inputs_result)
    monkeypatch.setattr(outcome_report, "model_report_inputs_result", qualify)
    scope = (
        OperationalReportScope.trailing_days(1, as_of=NOW + timedelta(hours=1))
        if scoped
        else None
    )
    result = build_model_report_result(
        iter([_inference_call("one", "model-a")]),
        iter([_attributed_completion("one")]),
        scope=scope,
        now=NOW,
    )
    qualify.assert_called_once()
    assert result.rows[0].attributed_inference_calls == 1


def test_repeated_calls_on_shared_commits_cannot_inflate_a_comparison() -> None:
    from sediment_export.significance import (
        CommitOverlap,
        InsufficientReason,
        compare_report_models,
    )

    def report(calls_per_commit: int):
        calls, rows = [], []
        # Both models contribute to "shared". Each also has one commit alone.
        for model, commits in (
            ("model-a", ("shared", "a")),
            ("model-b", ("shared", "b")),
        ):
            for commit in commits:
                for index in range(calls_per_commit):
                    call_id = f"{model}-{commit}-{index}"
                    calls.append(_inference_call(call_id, model))
                    rows.append(
                        _attributed_completion(
                            call_id,
                            commit_sha=_sha(commit),
                            ci_outcomes=[
                                _ci_outcome(CIResult.PASSED, commit_sha=_sha(commit))
                            ],
                        )
                    )
        return build_model_report_result(calls, rows, now=NOW)

    once, repeated = report(1), report(25)
    single = compare_report_models(once, "model-a", "model-b", None)
    inflated = compare_report_models(repeated, "model-a", "model-b", None)

    assert [row.attributed_inference_calls for row in repeated.rows] == [50, 50]
    assert [row.attributed_commits for row in repeated.rows] == [2, 2]
    assert inflated.attributed_commits == inflated.ci_commits == CommitOverlap(2, 2, 1)
    assert inflated.ci_pass_rate == single.ci_pass_rate
    assert inflated.ci_pass_rate_paired == single.ci_pass_rate_paired
    # One commit has one CI verdict, so a shared commit is always a tie.
    assert inflated.ci_pass_rate_paired.matched_commits == 1
    assert (
        inflated.ci_pass_rate_paired.insufficient_reason
        is InsufficientReason.NO_DISCORDANT_PAIRS
    )
    assert (
        inflated.attribution_rate.insufficient_reason
        is InsufficientReason.SHARED_COMMITS
    )


@pytest.mark.parametrize("explicit_context", [True, False])
def test_rejected_repository_edges_cannot_reenter_comparison(explicit_context):
    from sediment_derive.repository_identity import repository_identity_evidence_of
    from sediment_export.significance import compare_report_models

    calls = [_inference_call(str(i), "a" if i < 4 else "b") for i in range(8)]
    rows = [
        replace(
            _attributed_completion(str(i), commit_sha=_sha(str(i)), observed=False),
            attribution_source=AttributionSource.JACCARD,
            source_push_id="missing",
        )
        for i in range(5)
    ]
    context = None
    reason = "repository_identity_unresolved"
    if explicit_context:
        fact = _attributed_completion("0").session_commit_observations[0]
        context = build_repository_context(
            [repository_identity_evidence_of(fact)], [], ORG, as_of=NOW
        )
        reason = "repository_source_absent"
    result = build_model_report_result(calls, rows, now=NOW, repository_context=context)
    assert result.repository_skipped["attribution_edges"] == {reason: 5}
    assert [row.attributed_commits for row in result.rows] == [0, 0]
    assert [row.attribution_rate for row in result.rows] == [1, 0.25]
    for row in result.rows:
        assert row.attribution_rate_ci is None
        assert (
            row.attribution_rate_ci_unavailable_reason == "commit_identity_unresolved"
        )
    comparison = compare_report_models(result, "a", "b", None)
    assert (
        comparison.attribution_rate.insufficient_reason == "commit_identity_unresolved"
    )
    assert comparison.attribution_rate.p_value is None
    assert not comparison.attribution_rate.significant_at_alpha


def test_one_call_across_multiple_files_and_commits_is_one_independent_trial():
    calls = [_inference_call("a", "a"), _inference_call("b", "b")]
    row = _attributed_completion("a")
    result = build_model_report_result(
        calls,
        [
            row,
            replace(row, file_path="b.py"),
            _attributed_completion("a", commit_sha=_sha("other")),
        ],
        now=NOW,
    )
    first = result.rows[0]
    assert first.attributed_commits == 2
    assert first.attributed_inference_calls == 1
    assert first.attribution_rate_ci == wilson_score_interval(1, 1)
    assert first.attribution_rate_ci_unavailable_reason is None


def test_call_with_qualified_and_unresolved_edges_keeps_known_commit_only():
    from sediment_export.significance import compare_report_models

    calls = [_inference_call("a", "a"), _inference_call("b", "b")]
    valid = _attributed_completion("a")
    unresolved = _attributed_completion("a", repo="unknown/repo", observed=False)
    result = build_model_report_result(calls, [valid, unresolved], now=NOW)
    first = result.rows[0]
    assert first.attributed_commits == first.attributed_inference_calls == 1
    assert first.attribution_rate_ci is None
    comparison = compare_report_models(result, "a", "b", None)
    assert (
        comparison.attribution_rate.insufficient_reason == "commit_identity_unresolved"
    )
    assert comparison.attribution_rate.p_value is None


def test_abandoned_rows_do_not_trigger_unresolved_commit_identity() -> None:
    import json
    from dataclasses import asdict
    from pathlib import Path
    from jsonschema import Draft202012Validator
    from sediment_derive.abandonment import SessionAbandonment
    from sediment_export.significance import compare_report_models

    calls = [
        _inference_call("a-committed", "model-a"),
        _inference_call("a-abandoned", "model-a"),
        _inference_call("b-abandoned", "model-b"),
    ]
    abandonment = SessionAbandonment(
        org_id=ORG,
        session_id="sess-1",
        accepted_decisions=1,
        last_decision_at=NOW - timedelta(hours=2),
        as_of=NOW,
        explicit_accepted_decisions=1,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
    )
    rows = [
        _attributed_completion("a-committed", commit_sha=_sha("committed")),
        replace(
            _attributed_completion(
                "a-abandoned",
                observed=False,
                decisions=[_decision(accepted=True, explicit=True)],
            ),
            abandonment=abandonment,
            repo=None,
            commit_sha=None,
            file_path=None,
            similarity_score=None,
            attribution_source=None,
            repository_identity=None,
            source_push_id=None,
        ),
        replace(
            _attributed_completion(
                "b-abandoned",
                observed=False,
                decisions=[_decision(accepted=True, explicit=True)],
            ),
            abandonment=abandonment,
            repo=None,
            commit_sha=None,
            file_path=None,
            similarity_score=None,
            attribution_source=None,
            repository_identity=None,
            source_push_id=None,
        ),
    ]
    result = build_model_report_result(calls, rows, now=NOW)
    row_a, row_b = result.rows
    assert row_a.attributed_commits == 1
    assert row_a.attributed_inference_calls == 1
    assert row_a.attribution_rate_ci == wilson_score_interval(1, 2)
    assert row_a.attribution_rate_ci_unavailable_reason is None
    assert result.commit_evidence["model-a"].unresolved_call_ids == frozenset()
    assert row_b.attributed_commits == 0
    assert row_b.attributed_inference_calls == 0
    assert row_b.attribution_rate == 0.0
    assert row_b.mean_similarity is None
    assert result.commit_evidence["model-b"].unresolved_call_ids == frozenset()

    comparison = compare_report_models(result, "model-a", "model-b", None)
    assert comparison.attribution_rate.insufficient_reason is None
    assert comparison.attribution_rate.p_value is not None

    root = Path(__file__).resolve().parents[3]
    schema = json.loads(
        (root / "schemas/derived-artifacts/model-outcome-report/v1.json").read_text()
    )
    validator = Draft202012Validator(schema)
    for row in result.rows:
        validator.validate(json.loads(json.dumps(asdict(row))))
