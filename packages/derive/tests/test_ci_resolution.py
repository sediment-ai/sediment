# SPDX-License-Identifier: AGPL-3.0-or-later
"""Attempt-aware CI resolution tests over immutable ``CIOutcome`` facts."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import get_type_hints

import pytest

from sediment_core import (
    AttestationSource,
    BranchName,
    CIOutcome,
    CIProvider,
    CIResult,
    CommitSha,
    ForgeProvider,
    NonEmptyId,
    OrgId,
    RequiredRepoSlug,
    WorkflowName,
)
from sediment_derive import (
    build_repository_context,
    derive_ci_resolution_result,
)
from sediment_derive.ci_resolution import (
    CIResolution,
    CommitVerdictPolicy,
    CIProvenance,
    CIResolutionPolicy,
    WorkflowCIResolution,
)
from sediment_derive.repository_identity import repository_identity_evidence_of

ORG = "acme-corp"
REPO = "acme-corp/backend-service"
OTHER_REPO = "acme-corp/frontend-service"
SHA = "a" * 40
BASE = datetime(2026, 8, 21, 0, 0, tzinfo=UTC)


def _outcome(
    result: CIResult,
    *,
    outcome_id: str,
    run_id: str = "run-1",
    run_attempt: int | None = None,
    repo: str = REPO,
    commit_sha: str = SHA,
    workflow_id: str | None = "workflow-1",
    workflow_name: str = "CI",
    workflow_path: str | None = ".github/workflows/ci.yml",
    minutes: int = 0,
) -> CIOutcome:
    return CIOutcome(
        outcome_id=outcome_id,
        org_id=ORG,
        provider=CIProvider.GITHUB_ACTIONS,
        run_id=run_id,
        run_attempt=run_attempt,
        repo=repo,
        repository_provider=ForgeProvider.GITHUB,
        repository_host="github.com",
        repository_id="101" if repo == REPO else "202",
        commit_sha=commit_sha,
        branch="main",
        result=result,
        workflow_id=workflow_id,
        workflow_name=workflow_name,
        workflow_path=workflow_path,
        provider_result=str(result),
        captured_at=BASE + timedelta(minutes=minutes),
    )


def _context(outcomes: list[CIOutcome]):
    return build_repository_context(
        [repository_identity_evidence_of(item) for item in outcomes],
        (),
        ORG,
        as_of=max((item.captured_at for item in outcomes), default=BASE),
    )


def _only(outcomes: list[CIOutcome], policy: CIResolutionPolicy | None = None):
    result = derive_ci_resolution_result(
        outcomes, policy, repository_context=_context(outcomes)
    )
    assert len(result.resolutions) == 1
    return result, result.resolutions[0]


def test_single_attempt_without_provider_attempt_keeps_the_observed_verdict() -> None:
    result, resolution = _only(
        [_outcome(CIResult.PASSED, outcome_id="single", run_attempt=None)]
    )

    assert result.skipped == {}
    assert resolution.verdict == CIResult.PASSED
    assert resolution.reliability == 1.0
    assert resolution.suspected_flake is False
    assert resolution.source_outcome_ids == ("single",)
    assert resolution.verdict_outcome_ids == ("single",)
    assert resolution.non_verdict_outcome_ids == ()


def test_numbered_fail_then_pass_uses_attempt_order_not_fact_metadata() -> None:
    failed = _outcome(
        CIResult.FAILED,
        outcome_id="z-generated-first",
        run_attempt=1,
        minutes=20,
    )
    passed = _outcome(
        CIResult.PASSED,
        outcome_id="a-generated-last",
        run_attempt=2,
        minutes=0,
    )

    _, resolution = _only([passed, failed])

    assert resolution.verdict == CIResult.PASSED
    assert resolution.reliability == 0.0
    assert resolution.suspected_flake is True
    assert resolution.verdict_outcome_ids == (passed.outcome_id,)
    assert set(resolution.source_outcome_ids) == {
        failed.outcome_id,
        passed.outcome_id,
    }


def test_numbered_pass_then_fail_resolves_to_the_failed_retry() -> None:
    passed = _outcome(CIResult.PASSED, outcome_id="passed", run_attempt=1)
    failed = _outcome(CIResult.FAILED, outcome_id="failed", run_attempt=2)

    _, resolution = _only([failed, passed])

    assert resolution.verdict == CIResult.FAILED
    assert resolution.reliability == 0.0
    assert resolution.suspected_flake is True
    assert resolution.verdict_outcome_ids == (failed.outcome_id,)


def test_null_attempt_sorts_as_attempt_zero_before_numbered_attempts() -> None:
    unnumbered = _outcome(CIResult.FAILED, outcome_id="null", run_attempt=None)
    numbered = _outcome(CIResult.PASSED, outcome_id="one", run_attempt=1)

    _, resolution = _only([numbered, unnumbered])

    assert resolution.verdict == CIResult.PASSED
    assert resolution.suspected_flake is True


@pytest.mark.parametrize(
    "non_verdict",
    [
        CIResult.ERROR,
        CIResult.TIMED_OUT,
        CIResult.CANCELLED,
        CIResult.SKIPPED,
        CIResult.NEUTRAL,
        CIResult.UNKNOWN,
    ],
)
def test_non_verdict_only_history_never_creates_a_label(
    non_verdict: CIResult,
) -> None:
    outcome = _outcome(non_verdict, outcome_id=str(non_verdict))

    result, resolution = _only([outcome])

    assert result.skipped == {}
    assert resolution.verdict is None
    assert resolution.reliability is None
    assert resolution.suspected_flake is False
    assert resolution.verdict_outcome_ids == ()
    assert resolution.non_verdict_outcome_ids == (outcome.outcome_id,)


def test_non_verdict_evidence_is_preserved_without_changing_reliability() -> None:
    failed = _outcome(CIResult.FAILED, outcome_id="failed", run_attempt=1)
    error = _outcome(CIResult.ERROR, outcome_id="error", run_attempt=2)
    passed = _outcome(CIResult.PASSED, outcome_id="passed", run_attempt=3)

    _, resolution = _only([passed, error, failed])

    assert resolution.verdict == CIResult.PASSED
    assert resolution.reliability == 0.0
    assert resolution.non_verdict_outcome_ids == (error.outcome_id,)


def test_separate_non_verdict_workflow_adjusts_aggregate_reliability() -> None:
    policy = CIResolutionPolicy(non_verdict_reliability=0.25)
    outcomes = [
        _outcome(CIResult.PASSED, outcome_id="tests", run_id="run-tests"),
        _outcome(
            CIResult.TIMED_OUT,
            outcome_id="lint-timeout",
            run_id="run-lint",
            workflow_id="workflow-2",
            workflow_name="Lint",
            workflow_path=".github/workflows/lint.yml",
        ),
    ]

    _, resolution = _only(outcomes, policy)

    assert resolution.verdict == CIResult.PASSED
    assert resolution.reliability == 0.25
    assert (
        next(
            workflow
            for workflow in resolution.workflow_resolutions
            if workflow.run_id == "run-lint"
        ).reliability
        == 0.25
    )


def test_resolution_identity_fields_use_validated_domain_types() -> None:
    resolution = get_type_hints(CIResolution, include_extras=True)
    workflow = get_type_hints(WorkflowCIResolution, include_extras=True)

    assert resolution["org_id"] == OrgId
    assert resolution["repo"] == RequiredRepoSlug
    assert resolution["commit_sha"] == CommitSha
    assert resolution["source_outcome_ids"] == tuple[NonEmptyId, ...]
    assert workflow["run_id"] == NonEmptyId
    assert workflow["workflow_id"] == NonEmptyId | None
    assert workflow["workflow_name"] == WorkflowName
    assert workflow["workflow_path"] == WorkflowName | None
    assert workflow["branch"] == BranchName


def test_conflicting_run_identity_is_skipped_and_counted() -> None:
    outcomes = [
        _outcome(CIResult.FAILED, outcome_id="one", run_attempt=1),
        _outcome(
            CIResult.PASSED,
            outcome_id="two",
            run_attempt=2,
            repo=OTHER_REPO,
        ),
    ]

    result = derive_ci_resolution_result(
        outcomes, repository_context=_context(outcomes)
    )

    assert result.resolutions == []
    assert result.skipped == {"conflicting_run_identity": 1}


def test_conflicting_workflow_verdicts_return_no_aggregate_verdict() -> None:
    outcomes = [
        _outcome(CIResult.PASSED, outcome_id="lint", run_id="run-lint"),
        _outcome(
            CIResult.FAILED,
            outcome_id="tests",
            run_id="run-tests",
            workflow_id="workflow-2",
            workflow_name="Tests",
            workflow_path=".github/workflows/tests.yml",
        ),
    ]

    result, resolution = _only(outcomes)

    assert result.skipped == {"ambiguous_workflow_verdicts": 1}
    assert resolution.verdict is None
    assert resolution.reliability is None
    assert resolution.verdict_outcome_ids == ("lint", "tests")


def test_agreeing_workflows_use_the_weakest_lineage_reliability() -> None:
    outcomes = [
        _outcome(
            CIResult.FAILED,
            outcome_id="lint-1",
            run_id="run-lint",
            run_attempt=1,
        ),
        _outcome(
            CIResult.PASSED,
            outcome_id="lint-2",
            run_id="run-lint",
            run_attempt=2,
        ),
        _outcome(
            CIResult.PASSED,
            outcome_id="tests",
            run_id="run-tests",
            workflow_id="workflow-2",
            workflow_name="Tests",
            workflow_path=".github/workflows/tests.yml",
        ),
    ]

    _, resolution = _only(outcomes)

    assert resolution.verdict == CIResult.PASSED
    assert resolution.reliability == 0.0
    assert resolution.suspected_flake is True


def test_same_commit_sha_in_two_repositories_resolves_in_isolation() -> None:
    outcomes = [
        _outcome(CIResult.PASSED, outcome_id="backend"),
        _outcome(
            CIResult.FAILED,
            outcome_id="frontend",
            run_id="run-2",
            repo=OTHER_REPO,
        ),
    ]

    result = derive_ci_resolution_result(
        outcomes, repository_context=_context(outcomes)
    )

    assert [(row.repo, row.verdict) for row in result.resolutions] == [
        (REPO, CIResult.PASSED),
        (OTHER_REPO, CIResult.FAILED),
    ]


def test_resolution_provenance_uses_the_resolution_policy() -> None:
    policy = CIResolutionPolicy(
        clean_reliability=0.9,
        suspected_flake_reliability=0.2,
        policy_version="7",
    )

    _, resolution = _only([_outcome(CIResult.PASSED, outcome_id="passed")], policy)

    assert resolution.reliability == 0.9
    assert resolution.provenance == CIProvenance(
        commit_verdict=policy.commit_verdict,
        policy_version="7",
        quarantine_revision=0,
        policy_digest=policy.digest,
    )


def test_resolution_is_identical_across_repeated_and_shuffled_runs() -> None:
    outcomes = [
        _outcome(CIResult.FAILED, outcome_id="failed", run_attempt=1),
        _outcome(CIResult.ERROR, outcome_id="error", run_attempt=2),
        _outcome(CIResult.PASSED, outcome_id="passed", run_attempt=3),
        _outcome(
            CIResult.PASSED,
            outcome_id="tests",
            run_id="run-tests",
            workflow_id="workflow-2",
            workflow_name="Tests",
            workflow_path=".github/workflows/tests.yml",
        ),
    ]
    shuffled = list(outcomes)
    random.Random(543).shuffle(shuffled)

    first = derive_ci_resolution_result(outcomes, repository_context=_context(outcomes))
    repeated = derive_ci_resolution_result(
        outcomes, repository_context=_context(outcomes)
    )
    reordered = derive_ci_resolution_result(
        shuffled, repository_context=_context(shuffled)
    )

    assert first == repeated == reordered


@pytest.mark.parametrize("mode", ["unanimous_only", "any_failed_fails"])
def test_workflow_votes_preserve_both_sources_and_neutral_attempts(mode):
    policy = CIResolutionPolicy(commit_verdict=CommitVerdictPolicy(mode))
    red = _outcome(CIResult.FAILED, outcome_id="red", run_attempt=1).model_copy(
        update={"attestation": AttestationSource.FORGE}
    )
    duplicate = red.model_copy(
        update={
            "outcome_id": "second",
            "attestation": AttestationSource.CI,
            "occurred_at": BASE,
        }
    )
    cancelled = _outcome(CIResult.CANCELLED, outcome_id="stopped", run_attempt=2)
    lint = _outcome(
        CIResult.PASSED, outcome_id="lint", run_id="lint", workflow_id="lint"
    )
    result, resolution = _only([cancelled, duplicate, lint, red], policy)
    assert resolution.verdict == (
        CIResult.FAILED if mode == "any_failed_fails" else None
    )
    assert resolution.provenance.commit_verdict == policy.commit_verdict
    assert resolution.provenance.policy_digest == policy.digest
    assert (policy.digest == CIResolutionPolicy().digest) == (mode == "unanimous_only")
    assert result.commit_skips == (
        {"ambiguous_workflow_verdicts": 1} if mode == "unanimous_only" else {}
    )
    assert not result.run_skips and not result.outcome_skips
    [tests] = [w for w in resolution.workflow_resolutions if w.run_id == red.run_id]
    assert tests.verdict == CIResult.FAILED and tests.verdict_occurred_at == BASE
    assert tests.source_outcome_ids == ("red", "second", "stopped")
    assert tests.non_verdict_outcome_ids == ("stopped",)
    assert len(resolution.verdict_outcome_ids) == 2
    assert {AttestationSource.CI, AttestationSource.FORGE} <= set(tests.attestations)
    assert _only([cancelled], policy)[1].verdict is None
    conflict = duplicate.model_copy(update={"result": CIResult.PASSED})
    disputed, clean = _only([red, conflict, lint], policy)
    assert disputed.run_skips == {"conflicting_run_identity": 1}
    assert not disputed.commit_skips
    assert clean.source_outcome_ids == ("lint",)


def test_different_instances_are_independent_but_one_disputed_definition_cannot_vote():
    policy = CIResolutionPolicy(commit_verdict=CommitVerdictPolicy("any_failed_fails"))
    red = _outcome(CIResult.FAILED, outcome_id="red")
    green = _outcome(CIResult.PASSED, outcome_id="green", run_id="other")
    assert _only([red, green], policy)[1].verdict is None
    sibling = green.model_copy(
        update={"ci_instance_host": "ci.example.com", "run_id": red.run_id}
    )
    _, resolution = _only([red, sibling], policy)
    assert resolution.verdict == CIResult.FAILED
    assert len(resolution.workflow_resolutions) == 2


def test_ci_losses_have_disjoint_units():
    facts = [
        _outcome(CIResult.PASSED, outcome_id="missing", run_id="absent").model_copy(
            update={"repo": None}
        ),
        _outcome(CIResult.PASSED, outcome_id="claims", run_id="conflict"),
        _outcome(CIResult.FAILED, outcome_id="denies", run_id="conflict"),
        _outcome(CIResult.PASSED, outcome_id="lint", run_id="lint", workflow_id="lint"),
        _outcome(CIResult.FAILED, outcome_id="tests", run_id="tests"),
    ]
    result, _ = _only(facts)
    assert result.by_unit() == {
        "source_outcomes": {"repository_identity_absent": 1},
        "runs": {"conflicting_run_identity": 1},
        "commits": {"ambiguous_workflow_verdicts": 1},
    }


@pytest.mark.parametrize("dated", ["signed", "reported"])
def test_receipts_of_one_attempt_complete_each_other(dated):
    signed = _outcome(CIResult.FAILED, outcome_id="signed", run_attempt=1).model_copy(
        update={"attestation": AttestationSource.FORGE}
    )
    reported = signed.model_copy(
        update={
            "outcome_id": "reported",
            "attestation": AttestationSource.CI,
            "workflow_id": None,
            "workflow_name": "",
            "workflow_path": None,
        }
    )
    rows = [
        row.model_copy(update={"occurred_at": BASE}) if row.outcome_id == dated else row
        for row in (signed, reported)
    ]
    for order in (rows, rows[::-1]):
        result, resolution = _only(order)
        assert not result.skipped
        [workflow] = resolution.workflow_resolutions
        assert workflow.verdict_outcome_id == dated
        assert (
            workflow.workflow_id,
            workflow.workflow_name,
            workflow.workflow_path,
        ) == (signed.workflow_id, signed.workflow_name, signed.workflow_path)


@pytest.mark.parametrize("field", ["workflow_id", "workflow_name", "workflow_path"])
def test_workflow_metadata_conflicts_within_or_across_attempts(field):
    lint = _outcome(CIResult.PASSED, outcome_id="lint", run_id="lint")
    first = _outcome(CIResult.PASSED, outcome_id="first", run_attempt=1)
    absent = "" if field == "workflow_name" else None
    rows = {
        # Three receipts: an incomplete one between the two that disagree.
        "receipts": [
            first,
            first.model_copy(update={"outcome_id": "gap", field: absent}),
            first.model_copy(update={"outcome_id": "other", field: "different"}),
        ],
        "retry": [
            first,
            first.model_copy(
                update={"outcome_id": "retry", "run_attempt": 2, field: absent}
            ),
        ],
    }
    for facts in rows.values():
        for order in (facts, facts[::-1]):
            result, _ = _only([lint, *order])
            assert result.run_skips == {"conflicting_run_identity": 1}


def test_same_workflow_conflicting_run_blocks_commit_verdict_even_with_clean_sibling_run():
    policy = CIResolutionPolicy(commit_verdict=CommitVerdictPolicy("any_failed_fails"))
    disputed_a = _outcome(CIResult.FAILED, outcome_id="r1-a", run_id="r1").model_copy(
        update={"attestation": AttestationSource.FORGE}
    )
    disputed_b = disputed_a.model_copy(
        update={
            "outcome_id": "r1-b",
            "result": CIResult.PASSED,
            "attestation": AttestationSource.CI,
        }
    )
    clean_same_workflow = _outcome(CIResult.PASSED, outcome_id="r2", run_id="r2")
    result, resolution = _only([disputed_a, disputed_b, clean_same_workflow], policy)
    assert resolution.verdict is None
    assert result.run_skips == {"conflicting_run_identity": 1}
    assert result.commit_skips == {"ambiguous_workflow_verdicts": 1}


def test_name_only_opposing_runs_decline_under_any_failed_fails():
    policy = CIResolutionPolicy(commit_verdict=CommitVerdictPolicy("any_failed_fails"))
    passed = _outcome(
        CIResult.PASSED,
        outcome_id="p",
        run_id="r1",
        workflow_id=None,
        workflow_path=None,
    )
    failed = _outcome(
        CIResult.FAILED,
        outcome_id="f",
        run_id="r2",
        workflow_id=None,
        workflow_path=None,
    )
    result, resolution = _only([passed, failed], policy)
    assert resolution.verdict is None
    assert result.commit_skips == {"ambiguous_workflow_verdicts": 1}


def test_verified_source_ranks_ahead_of_dated_self_asserted_client():
    forge_undated = _outcome(
        CIResult.PASSED, outcome_id="z-forge", run_id="r1", run_attempt=1
    ).model_copy(update={"attestation": AttestationSource.FORGE, "occurred_at": None})
    client_dated = forge_undated.model_copy(
        update={
            "outcome_id": "a-client",
            "attestation": AttestationSource.CLIENT,
            "occurred_at": BASE,
        }
    )
    _, resolution = _only([client_dated, forge_undated])
    [wf] = resolution.workflow_resolutions
    assert wf.verdict_outcome_id == "z-forge"
    assert wf.verdict_occurred_at is None

    # Among verified sources (FORGE vs CI), dated beats undated and FORGE wins ties.
    ci_dated = forge_undated.model_copy(
        update={
            "outcome_id": "b-ci",
            "attestation": AttestationSource.CI,
            "occurred_at": BASE,
        }
    )
    _, res_ci_dated = _only([forge_undated, ci_dated])
    assert res_ci_dated.workflow_resolutions[0].verdict_outcome_id == "b-ci"
    assert res_ci_dated.workflow_resolutions[0].verdict_occurred_at == BASE

    forge_dated = forge_undated.model_copy(update={"occurred_at": BASE})
    _, res_tie = _only([ci_dated, forge_dated])
    assert res_tie.workflow_resolutions[0].verdict_outcome_id == "z-forge"


def test_same_attempt_disagreeing_occurred_at_is_a_run_conflict():
    first = _outcome(CIResult.PASSED, outcome_id="o1", run_attempt=1).model_copy(
        update={"attestation": AttestationSource.FORGE, "occurred_at": BASE}
    )
    second = first.model_copy(
        update={
            "outcome_id": "o2",
            "attestation": AttestationSource.CI,
            "occurred_at": BASE + timedelta(seconds=1),
        }
    )
    result = derive_ci_resolution_result([first, second])
    assert result.resolutions == []
    assert result.run_skips == {"conflicting_run_identity": 1}


def test_any_failed_fails_does_not_let_unrelated_flaky_pass_poison_clean_failure():
    policy = CIResolutionPolicy(commit_verdict=CommitVerdictPolicy("any_failed_fails"))
    clean_fail = _outcome(
        CIResult.FAILED,
        outcome_id="t1",
        run_id="rt",
        workflow_id="tests",
        run_attempt=1,
    )
    flaky_lint_fail = _outcome(
        CIResult.FAILED, outcome_id="l1", run_id="rl", workflow_id="lint", run_attempt=1
    )
    flaky_lint_pass = _outcome(
        CIResult.PASSED, outcome_id="l2", run_id="rl", workflow_id="lint", run_attempt=2
    )
    _, resolution = _only([clean_fail, flaky_lint_fail, flaky_lint_pass], policy)
    assert resolution.verdict == CIResult.FAILED
    assert resolution.reliability == 1.0
    assert resolution.suspected_flake is False


def test_duplicate_outcome_objects_and_provenance_validation():
    fact = _outcome(CIResult.PASSED, outcome_id="dup-1")
    _, resolution = _only([fact, fact])
    assert resolution.source_outcome_ids == ("dup-1",)
    assert "commit_verdict=unanimous_only@1" in str(resolution.provenance)
    with pytest.raises(ValueError, match="commit_verdict"):
        CIProvenance("4", 0, commit_verdict="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown commit verdict mode"):
        CommitVerdictPolicy("invalid")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "changes, runs",
    [
        ({"run_attempt": 2}, 1),
        ({"run_id": "another", "workflow_id": "lint"}, 2),
        ({"run_id": "another", "commit_sha": "f" * 40}, 2),
        ({"attestation": AttestationSource.CI}, 1),
    ],
)
def test_incompatible_outcome_copies_decline_every_claimed_run(changes, runs):
    first = _outcome(CIResult.FAILED, outcome_id="shared", run_attempt=1)
    second = first.model_copy(update={"result": CIResult.PASSED, **changes})
    for facts in ([first, second, first], [second, first, second]):
        for mode in ("unanimous_only", "any_failed_fails"):
            policy = CIResolutionPolicy(commit_verdict=CommitVerdictPolicy(mode))
            result = derive_ci_resolution_result(facts, policy)
            assert result.run_skips == {"conflicting_run_identity": runs}
            assert not result.resolutions
            assert not result.outcomes_by_commit


def test_future_duplicate_does_not_poison_visible_outcome():
    row = _outcome(CIResult.PASSED, outcome_id="shared")
    later = row.model_copy(
        update={"run_attempt": 2, "captured_at": BASE + timedelta(days=1)}
    )
    result = derive_ci_resolution_result(
        [later, row], repository_context=_context([row])
    )
    [resolution] = result.resolutions
    assert resolution.verdict == CIResult.PASSED and not result.skipped


def test_diagnostic_fold_releases_disputes_and_attempts(monkeypatch):
    import weakref
    from sediment_derive import ci_resolution

    monkeypatch.setattr(ci_resolution, "INFERENCE_REPORT_ROW_LIMIT", 3)

    class Cursor:
        def stream_ci_attempts(self, org_id, as_of):
            for i in range(100):
                for result in (CIResult.PASSED, CIResult.FAILED):
                    yield _outcome(
                        result,
                        outcome_id=f"{i}-{result}",
                        run_id=f"run-{i}",
                        commit_sha=f"{i:040x}",
                    )
            # A long run occupies one workflow key, even with many retries.
            first = None
            for attempt in range(1, 1001):
                row = _outcome(
                    CIResult.PASSED,
                    outcome_id=str(attempt),
                    commit_sha="e" * 40,
                    run_attempt=attempt,
                )
                if attempt == 1:
                    first = weakref.ref(row)
                yield row
                if attempt == 900:
                    assert first() is None

    counts = ci_resolution.report_ci_counts(Cursor(), ORG, BASE)
    assert counts.by_unit() == {"runs": {"conflicting_run_identity": 100}}


def test_diagnostic_fold_keeps_future_disputes_and_bounds_fanout(monkeypatch):
    from sediment_core import OperationalReportLimitExceeded
    from sediment_derive import ci_resolution

    class Cursor:
        def stream_ci_attempts(self, org_id, as_of):
            for i in range(3):
                yield _outcome(
                    CIResult.PASSED,
                    outcome_id=str(i),
                    run_attempt=i + 1,
                    commit_sha=f"{i:040x}",
                )
            yield _outcome(
                CIResult.FAILED,
                outcome_id="clean",
                run_id="sibling",
                commit_sha=f"{2:040x}",
            )

    cursor = Cursor()
    expected = derive_ci_resolution_result(cursor.stream_ci_attempts(ORG, BASE))
    actual = ci_resolution.report_ci_counts(cursor, ORG, BASE)
    assert actual.by_unit() == expected.by_unit()
    assert actual.commit_skips == {"ambiguous_workflow_verdicts": 1}
    monkeypatch.setattr(ci_resolution, "INFERENCE_REPORT_ROW_LIMIT", 2)
    with pytest.raises(OperationalReportLimitExceeded):
        ci_resolution.report_ci_counts(cursor, ORG, BASE)
