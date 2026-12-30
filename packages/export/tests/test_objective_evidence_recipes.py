# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public contracts for ADR 0011 objective-specific evidence recipes."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime

import pytest

from sediment_core import (
    AgentHarness,
    CIOutcome,
    CIProvider,
    CIResult,
    DeveloperDecision,
    EditObservation,
    InteractionMode,
    VendorRetentionObservation,
)
from sediment_derive import Provenance, RecoverySample, RepositoryIdentity
from sediment_derive.attribution import AttributionSource
from sediment_derive.ci_resolution import (
    CIResolutionPolicy,
    CommitVerdictPolicy,
    CIProvenance,
)
from sediment_derive.recovery import RECOVERY_SKIP_REASONS
from sediment_derive.survival import EditRetention, derive_edit_retention_result
from sediment_derive.survival_scoring import four_gram_containment
from sediment_export import (
    DPOPolicy,
    SFTPolicy,
    LabelConfidencePolicy,
    project_dpo,
    project_recovery,
    project_sft,
    write_jsonl,
)
from sediment_export.dataset_diagnostics import build_dataset_diagnostics
from sediment_export.diff_sft import DIFF_SFT_SKIP_REASONS
from sediment_export.dpo import DPO_SKIP_REASONS, to_export_rows as dpo_to_export_rows
from sediment_export.label_confidence import resolve_confidence
from sediment_export.recovery import (
    RECOVERY_PROJECTION_SKIP_REASONS,
    to_export_rows as recovery_to_export_rows,
)
from sediment_export.sft import SFT_SKIP_REASONS, to_export_rows as sft_to_export_rows
from sediment_export.attributed_completions import AttributedCompletion

from export_factories import inference_call, message

ORG = "acme-corp"
REPO = "acme-corp/service"
REPO_IDENTITY = {
    "repository_provider": "github",
    "repository_host": "github.com",
    "repository_id": "101",
}
IDENTITY = RepositoryIdentity(provider="github", host="github.com", repository_id="101")
SHA = "a" * 40
PROMPT = [message("user", "repair the parser")]


def _call(call_id: str):
    return inference_call(
        call_id,
        org_id=ORG,
        session_id=f"session-{call_id}",
        input_messages=PROMPT,
        output=f"response {call_id}",
    )


def _decision(
    accepted: bool,
    *,
    explicit: bool = True,
) -> DeveloperDecision:
    return DeveloperDecision(
        decision_id=f"decision-{accepted}-{explicit}",
        org_id=ORG,
        session_id="session",
        user_id="developer",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="parser.py",
        verdict_kind=(
            ("explicit_accept" if accepted else "explicit_reject")
            if explicit
            else ("implicit_apply" if accepted else "policy_deny")
        ),
        interaction_mode=InteractionMode.AGENT,
        occurred_at=datetime(2026, 8, 21, tzinfo=UTC),
    )


def _ci(
    result: CIResult,
    *,
    run_id: str,
    run_attempt: int | None = None,
    workflow: str = "ci",
) -> CIOutcome:
    return CIOutcome(
        outcome_id=f"outcome-{run_id}-{run_attempt}-{result.value}",
        org_id=ORG,
        provider=CIProvider.GITHUB_ACTIONS,
        run_id=run_id,
        run_attempt=run_attempt,
        repo=REPO,
        commit_sha=SHA,
        branch="main",
        result=result,
        workflow_id=workflow,
        workflow_name=workflow.upper(),
        workflow_path=f".github/workflows/{workflow}.yml",
        **REPO_IDENTITY,
    )


def _attributed(
    call_id: str,
    *,
    decisions: list[DeveloperDecision] | None = None,
    outcomes: list[CIOutcome] | None = None,
) -> AttributedCompletion:
    return AttributedCompletion(
        org_id=ORG,
        session_id=f"session-{call_id}",
        inference_call_id=call_id,
        repo=REPO,
        commit_sha=SHA,
        file_path="parser.py",
        similarity_score=1.0,
        attribution_source=AttributionSource.SESSION_COMMIT_OBSERVATION,
        decisions=decisions or [],
        ci_outcomes=outcomes or [],
        provenance=Provenance(policy_version="3", quarantine_revision=0),
        split="train",
        repository_identity=IDENTITY,
    )


def test_dpo_human_is_default_and_records_both_human_label_sources() -> None:
    chosen = _attributed("chosen", decisions=[_decision(True)])
    rejected = _attributed("rejected", decisions=[_decision(False)])

    projection = project_dpo(
        [rejected, chosen],
        {"chosen": _call("chosen"), "rejected": _call("rejected")},
    )

    [row] = projection.rows
    assert row.metadata.recipe_id == "dpo_human"
    assert row.metadata.recipe_version == 2
    assert row.metadata.chosen_label_source == "explicit_accept"
    assert row.metadata.rejected_label_source == "explicit_reject"
    body = dpo_to_export_rows([row])[0].body
    assert body["metadata"]["recipe_version"] == 2
    assert "classification" not in body["metadata"]


def test_dpo_human_never_mixes_a_human_label_with_a_ci_label() -> None:
    human_chosen = _attributed("human", decisions=[_decision(True)])
    ci_rejected = _attributed("ci", outcomes=[_ci(CIResult.FAILED, run_id="failed")])

    projection = project_dpo(
        [human_chosen, ci_rejected],
        {"human": _call("human"), "ci": _call("ci")},
    )

    assert projection.rows == []
    assert projection.skipped["no_label_source"] == 1
    assert set(projection.skipped) <= set(DPO_SKIP_REASONS)


def test_dpo_outcome_requires_clean_pass_and_clean_failure() -> None:
    chosen = _attributed("chosen", outcomes=[_ci(CIResult.PASSED, run_id="passed")])
    rejected = _attributed("rejected", outcomes=[_ci(CIResult.FAILED, run_id="failed")])

    projection = project_dpo(
        [chosen, rejected],
        {"chosen": _call("chosen"), "rejected": _call("rejected")},
        DPOPolicy(recipe_id="dpo_outcome"),
    )

    [row] = projection.rows
    assert row.metadata.recipe_id == "dpo_outcome"
    assert row.metadata.recipe_version == 2
    assert row.metadata.chosen_label_source == "resolved_ci_pass"
    assert row.metadata.rejected_label_source == "resolved_ci_fail"


def test_dpo_outcome_excludes_a_suspected_flake_and_counts_it() -> None:
    flaky = _attributed(
        "flaky",
        outcomes=[
            _ci(CIResult.FAILED, run_id="flaky", run_attempt=1),
            _ci(CIResult.PASSED, run_id="flaky", run_attempt=2),
        ],
    )
    failed = _attributed("failed", outcomes=[_ci(CIResult.FAILED, run_id="failed")])

    projection = project_dpo(
        [flaky, failed],
        {"flaky": _call("flaky"), "failed": _call("failed")},
        DPOPolicy(recipe_id="dpo_outcome"),
    )

    assert projection.rows == []
    assert projection.skipped["unreliable_ci_resolution"] == 1


def test_sft_curated_is_default_and_ci_pass_alone_cannot_create_eligibility() -> None:
    passed = _attributed("passed", outcomes=[_ci(CIResult.PASSED, run_id="passed")])

    projection = project_sft([passed], {"passed": _call("passed")})

    assert projection.rows == []
    assert projection.skipped["no_eligibility_source"] == 1


def test_sft_curated_records_explicit_accept_and_strong_retention_sources() -> None:
    accepted = _attributed("accepted", decisions=[_decision(True)])
    applied = _decision(True, explicit=False)
    retained = replace(
        _attributed("retained", decisions=[applied]),
        edit_retentions=(
            EditRetention(applied.decision_id, 0.9, "edit_observation", ("fact",)),
        ),
    )
    calls = {"accepted": _call("accepted"), "retained": _call("retained")}

    projection = project_sft([retained, accepted], calls)

    assert [row.metadata.eligibility_source for row in projection.rows] == [
        "explicit_accept",
        "edit_retention",
    ]
    assert all(row.metadata.recipe_id == "sft_curated" for row in projection.rows)
    assert all(row.metadata.recipe_version == 1 for row in projection.rows)


def test_sft_curated_vetoes_explicit_reject_and_resolved_ci_failure() -> None:
    rejected = _attributed(
        "rejected",
        decisions=[_decision(True), _decision(False)],
    )
    failed = _attributed(
        "failed",
        decisions=[_decision(True)],
        outcomes=[_ci(CIResult.FAILED, run_id="failed")],
    )
    calls = {"rejected": _call("rejected"), "failed": _call("failed")}

    projection = project_sft([rejected, failed], calls)

    assert projection.rows == []
    assert projection.skipped["explicit_reject"] == 1
    assert projection.skipped["resolved_ci_failure"] == 1


def test_sft_curated_vetoes_a_failed_workflow_when_ci_is_ambiguous() -> None:
    ambiguous = _attributed(
        "ambiguous",
        decisions=[_decision(True)],
        outcomes=[
            _ci(CIResult.PASSED, run_id="tests-pass", workflow="tests"),
            _ci(CIResult.FAILED, run_id="lint-fail", workflow="lint"),
        ],
    )

    projection = project_sft([ambiguous], {"ambiguous": _call("ambiguous")})

    assert projection.rows == []
    assert projection.skipped["ambiguous_workflow_verdicts"] == 1
    assert projection.skipped["resolved_ci_failure"] == 1


def test_sft_verified_is_opt_in_and_requires_a_clean_resolved_pass() -> None:
    passed = _attributed("passed", outcomes=[_ci(CIResult.PASSED, run_id="passed")])
    non_verdict = _attributed(
        "cancelled", outcomes=[_ci(CIResult.CANCELLED, run_id="cancelled")]
    )

    projection = project_sft(
        [non_verdict, passed],
        {"passed": _call("passed"), "cancelled": _call("cancelled")},
        SFTPolicy(recipe_id="sft_verified"),
    )

    [row] = projection.rows
    assert row.metadata.recipe_id == "sft_verified"
    assert row.metadata.recipe_version == 1
    assert row.metadata.eligibility_source == "resolved_ci_pass"
    assert projection.skipped["no_eligibility_source"] == 1
    assert sft_to_export_rows([row])[0].body["metadata"]["eligibility_source"] == (
        "resolved_ci_pass"
    )


def test_recovery_rows_name_the_versioned_ci_recipe() -> None:
    sample = RecoverySample(
        provider=CIProvider.GITHUB_ACTIONS,
        ci_instance_host="ci.example.com",
        workflow_id="tests",
        org_id=ORG,
        repo=REPO,
        branch="main",
        workflow_name="CI",
        workflow_path=".github/workflows/ci.yml",
        failed_commit_sha="a" * 40,
        fixed_commit_sha="b" * 40,
        failed_outcome_id="failed",
        fixed_outcome_id="fixed",
        recovery_diff="diff --git a/a.py b/a.py\n",
        failed_inference_call_ids=[],
        fixed_inference_call_ids=[],
        provenance=CIProvenance("6", 0, commit_verdict=CommitVerdictPolicy()),
        repository_identity=IDENTITY,
    )

    [row] = project_recovery([sample], {}).rows

    assert row.recipe_id == "recovery_ci"
    assert row.recipe_version == 1
    body = recovery_to_export_rows([row])[0].body
    assert body["recipe_id"] == "recovery_ci"
    assert body["recipe_version"] == 1
    assert "classification" not in asdict(row)


def test_dataset_diagnostics_stratify_recipes_and_sources_instead_of_pooling() -> None:
    calls = {
        "human-chosen": _call("human-chosen"),
        "human-rejected": _call("human-rejected"),
        "ci-chosen": _call("ci-chosen"),
        "ci-rejected": _call("ci-rejected"),
        "accepted": _call("accepted"),
        "verified": _call("verified"),
    }
    human_pair = project_dpo(
        [
            _attributed("human-chosen", decisions=[_decision(True)]),
            _attributed("human-rejected", decisions=[_decision(False)]),
        ],
        calls,
    ).rows[0]
    outcome_pair = project_dpo(
        [
            _attributed("ci-chosen", outcomes=[_ci(CIResult.PASSED, run_id="pass")]),
            _attributed("ci-rejected", outcomes=[_ci(CIResult.FAILED, run_id="fail")]),
        ],
        calls,
        DPOPolicy(recipe_id="dpo_outcome"),
    ).rows[0]
    curated = project_sft(
        [_attributed("accepted", decisions=[_decision(True)])], calls
    ).rows[0]
    verified = project_sft(
        [_attributed("verified", outcomes=[_ci(CIResult.PASSED, run_id="verified")])],
        calls,
        SFTPolicy(recipe_id="sft_verified"),
    ).rows[0]

    report = build_dataset_diagnostics([human_pair, outcome_pair], [curated, verified])

    assert {
        (
            row.dataset,
            row.recipe_id,
            row.recipe_version,
            row.chosen_label_source,
            row.rejected_label_source,
            row.eligibility_source,
        )
        for row in report.model_balance
    } == {
        ("dpo", "dpo_human", 2, "explicit_accept", "explicit_reject", None),
        (
            "dpo",
            "dpo_outcome",
            2,
            "resolved_ci_pass",
            "resolved_ci_fail",
            None,
        ),
        ("sft", "sft_curated", 1, None, None, "explicit_accept"),
        ("sft", "sft_verified", 1, None, None, "resolved_ci_pass"),
    }


def test_recipe_skip_vocabularies_are_closed_and_unique() -> None:
    for vocabulary in (
        DPO_SKIP_REASONS,
        SFT_SKIP_REASONS,
        DIFF_SFT_SKIP_REASONS,
        RECOVERY_SKIP_REASONS,
        RECOVERY_PROJECTION_SKIP_REASONS,
    ):
        assert len(vocabulary) == len(set(vocabulary))

    assert "no_label_source" in DPO_SKIP_REASONS
    assert "no_eligibility_source" in SFT_SKIP_REASONS
    assert "file_diff_unavailable" in DIFF_SFT_SKIP_REASONS
    assert "ambiguous_workflow_verdicts" not in RECOVERY_SKIP_REASONS
    assert {
        "workflow_conflict",
        "source_time_conflict",
    } <= set(RECOVERY_SKIP_REASONS)
    assert RECOVERY_PROJECTION_SKIP_REASONS == (
        "non_finite_number",
        "unrepresentable_unicode",
        "inference_call_not_found",
        "attribution_evidence_absent",
    )


def test_dpo_recipe_jsonl_is_byte_deterministic_under_shuffled_input(tmp_path) -> None:
    cases = {
        "human": (
            [
                _attributed("chosen", decisions=[_decision(True)]),
                _attributed("rejected", decisions=[_decision(False)]),
            ],
            DPOPolicy(),
        ),
        "outcome": (
            [
                _attributed("chosen", outcomes=[_ci(CIResult.PASSED, run_id="pass")]),
                _attributed("rejected", outcomes=[_ci(CIResult.FAILED, run_id="fail")]),
            ],
            DPOPolicy(recipe_id="dpo_outcome"),
        ),
    }
    calls = {"chosen": _call("chosen"), "rejected": _call("rejected")}

    for name, (inputs, policy) in cases.items():
        first = project_dpo(inputs, calls, policy)
        repeated = project_dpo(inputs, calls, policy)
        shuffled = project_dpo(list(reversed(inputs)), calls, policy)
        assert first == repeated == shuffled
        paths = [tmp_path / f"{name}-{suffix}.jsonl" for suffix in range(3)]
        for projection, path in zip((first, repeated, shuffled), paths, strict=True):
            write_jsonl(dpo_to_export_rows(projection.rows), path, split_enabled=False)
        assert len({path.read_bytes() for path in paths}) == 1


def test_sft_recipe_jsonl_is_byte_deterministic_under_shuffled_input(tmp_path) -> None:
    cases = {
        "curated": (
            [
                _attributed("a", decisions=[_decision(True)]),
                _attributed("b", decisions=[_decision(True)]),
            ],
            SFTPolicy(),
        ),
        "verified": (
            [
                _attributed("a", outcomes=[_ci(CIResult.PASSED, run_id="a")]),
                _attributed("b", outcomes=[_ci(CIResult.PASSED, run_id="b")]),
            ],
            SFTPolicy(recipe_id="sft_verified"),
        ),
    }
    calls = {"a": _call("a"), "b": _call("b")}

    for name, (inputs, policy) in cases.items():
        first = project_sft(inputs, calls, policy)
        repeated = project_sft(inputs, calls, policy)
        shuffled = project_sft(list(reversed(inputs)), calls, policy)
        assert first == repeated == shuffled
        paths = [tmp_path / f"{name}-{suffix}.jsonl" for suffix in range(3)]
        for projection, path in zip((first, repeated, shuffled), paths, strict=True):
            write_jsonl(sft_to_export_rows(projection.rows), path, split_enabled=False)
        assert len({path.read_bytes() for path in paths}) == 1


def test_unknown_deletion_and_vendor_score_cannot_admit_curated_sft():
    applied = _decision(True, explicit=False).model_copy(
        update={"call_ref_kind": "tool_call", "call_ref_id": "edit"}
    )
    item = EditObservation(
        org_id=ORG,
        session_id=applied.session_id,
        agent_harness=applied.agent_harness,
        file_path="parser.py",
        call_ref_kind="tool_call",
        call_ref_id="edit",
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        operation="delete",
        applied_text="",
        removed_text="line",
        observed_file_text="",
    )
    evidence = derive_edit_retention_result([applied], [item], four_gram_containment)
    assert evidence.skipped == {"unknown_edit": 1}
    vendor = EditRetention(applied.decision_id, 1.0, "vendor_retention", ("vendor",))
    for scores in (tuple(evidence.derived.values()), (vendor,)):
        row = replace(_attributed("edit", decisions=[applied]), edit_retentions=scores)
        projection = project_sft([row], {"edit": _call("edit")})
        assert not projection.rows
        assert projection.skipped["no_eligibility_source"] == 1


def test_dropped_trailing_part_cannot_admit_curated_sft():
    applied = _decision(True, explicit=False).model_copy(
        update={"call_ref_kind": "tool_call", "call_ref_id": "edit"}
    )
    when = datetime(2026, 1, 1, tzinfo=UTC)
    parts = [
        EditObservation(
            org_id=ORG,
            session_id=applied.session_id,
            agent_harness=applied.agent_harness,
            file_path=applied.file_path,
            call_ref_kind="tool_call",
            call_ref_id="edit",
            tool_name="MultiEdit",
            operation="replace",
            occurred_at=when,
            observed_at=when,
            edit_part_index=index,
            source_event_id=f"sediment:read:v1:{'c' * 32}:2:present",
            applied_text=text,
            observed_file_text="alpha beta",
        )
        for index, text in enumerate(("alpha", "beta"))
    ]
    for visible in (parts, parts[:1]):
        evidence = derive_edit_retention_result(
            [applied], visible, four_gram_containment
        )
        row = replace(
            _attributed("edit", decisions=[applied]),
            edit_retentions=tuple(evidence.derived.values()),
        )
        projection = project_sft([row], {"edit": _call("edit")})
        assert len(projection.rows) == int(len(visible) == 2)


def _edit_part(index: int, applied_text: str, **changes) -> EditObservation:
    """One MultiEdit part whose text is gone from the file."""
    values = dict(
        org_id=ORG,
        session_id="session",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="parser.py",
        call_ref_kind="tool_call",
        call_ref_id="edit",
        tool_name="MultiEdit",
        operation="replace",
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
        edit_part_index=index,
        source_event_id=f"sediment:read:v1:{'c' * 32}:2:present",
        applied_text=applied_text,
        observed_file_text="zzz\n",
    )
    return EditObservation(**{**values, **changes})


_UNKNOWN_DELETION = _edit_part(1, "", operation="delete", removed_text="line\n")
_FULLY_REVERTED = VendorRetentionObservation(
    org_id=ORG,
    session_id="session",
    agent_harness=AgentHarness.CLAUDE_CODE,
    file_path="parser.py",
    call_ref_kind="tool_call",
    call_ref_id="edit",
    metric_kind="no_revert",
    score=0.0,
)


@pytest.mark.parametrize(
    ("parts", "vendor"),
    [
        ([], [_FULLY_REVERTED]),
        ([_edit_part(0, "alpha beta gamma"), _UNKNOWN_DELETION], []),
        ([_edit_part(0, "alpha beta gamma")], []),
        (
            [
                _edit_part(0, "alpha beta gamma", source_event_id=None),
                _edit_part(1, "delta epsilon", source_event_id=None),
            ],
            [],
        ),
        ([_edit_part(0, "zzz\n"), _UNKNOWN_DELETION], [_FULLY_REVERTED]),
    ],
    ids=["vendor", "unknown-part", "missing-part", "no-reading-id", "lowest-wins"],
)
def test_incomplete_retention_lowers_confidence_without_granting_eligibility(
    parts, vendor
):
    applied = _decision(True, explicit=False).model_copy(
        update={"call_ref_kind": "tool_call", "call_ref_id": "edit"}
    )
    evidence = derive_edit_retention_result(
        [applied], parts, four_gram_containment, vendor
    )
    assert not evidence.derived
    row = replace(
        _attributed(
            "edit", decisions=[applied], outcomes=[_ci(CIResult.PASSED, run_id="1")]
        ),
        edit_retentions=tuple(evidence.attached().values()),
    )
    assert resolve_confidence(row) == pytest.approx(0.6 * 0.9 * 1.1)
    calls = {"edit": _call("edit")}
    verified = project_sft([row], calls, SFTPolicy(recipe_id="sft_verified"))
    assert not verified.rows
    assert verified.skipped["below_confidence_floor"] == 1
    assert project_sft([row], calls).skipped["no_eligibility_source"] == 1


def test_known_part_with_a_perfect_score_cannot_admit_curated_sft():
    applied = _decision(True, explicit=False).model_copy(
        update={"call_ref_kind": "tool_call", "call_ref_id": "edit"}
    )
    evidence = derive_edit_retention_result(
        [applied], [_edit_part(0, "zzz\n"), _UNKNOWN_DELETION], four_gram_containment
    )
    [score] = evidence.attached().values()
    assert (score.edit_retention_score, score.retention_source) == (
        1.0,
        "partial_edit_observation",
    )
    row = replace(_attributed("edit", decisions=[applied]), edit_retentions=(score,))
    projection = project_sft([row], {"edit": _call("edit")})
    assert projection.skipped["no_eligibility_source"] == 1


def test_explicit_any_failure_labels_dpo_without_changing_sft_veto():
    mixed = _attributed(
        "rejected",
        decisions=[_decision(True)],
        outcomes=[
            _ci(CIResult.PASSED, run_id="lint", workflow="lint"),
            _ci(CIResult.FAILED, run_id="tests", workflow="tests"),
        ],
    )
    chosen = _attributed("chosen", outcomes=[_ci(CIResult.PASSED, run_id="ok")])
    calls = {name: _call(name) for name in ("chosen", "rejected")}
    for mode, count in (("unanimous_only", 0), ("any_failed_fails", 1)):
        confidence = LabelConfidencePolicy(
            ci_resolution=CIResolutionPolicy(commit_verdict=CommitVerdictPolicy(mode))
        )
        sft = project_sft([mixed], calls, SFTPolicy(label_confidence=confidence))
        assert not sft.rows and sft.skipped["resolved_ci_failure"] == 1
        dpo = project_dpo(
            [mixed, chosen],
            calls,
            DPOPolicy(recipe_id="dpo_outcome", label_confidence=confidence),
        )
        assert len(dpo.rows) == count
        if count:
            assert dpo.rows[0].metadata.rejected_label_source == "resolved_ci_fail"
        # Default dpo_human preserves human labels regardless of commit verdict mode.
        human_rejected = _attributed("human-rej", decisions=[_decision(False)])
        human_dpo = project_dpo(
            [mixed, human_rejected],
            {**calls, "human-rej": _call("human-rej")},
            DPOPolicy(recipe_id="dpo_human", label_confidence=confidence),
        )
        assert len(human_dpo.rows) == 1
        assert human_dpo.rows[0].metadata.chosen_label_source == "explicit_accept"
        assert human_dpo.rows[0].metadata.rejected_label_source == "explicit_reject"
        # sft_verified rejects mixed commits under both modes (requires clean resolved pass).
        sft_ver = project_sft(
            [mixed],
            calls,
            SFTPolicy(recipe_id="sft_verified", label_confidence=confidence),
        )
        assert not sft_ver.rows


def test_label_confidence_settings_loads_commit_verdict_mode():
    from sediment_export.config import LabelConfidenceSettings

    default_policy = LabelConfidenceSettings().resolve()
    assert default_policy.ci_resolution.commit_verdict == CommitVerdictPolicy(
        "unanimous_only"
    )
    explicit_policy = LabelConfidenceSettings(
        commit_verdict="any_failed_fails"
    ).resolve()
    assert explicit_policy.ci_resolution.commit_verdict == CommitVerdictPolicy(
        "any_failed_fails"
    )
