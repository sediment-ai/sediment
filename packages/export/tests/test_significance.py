# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for two-proportion z-test, compare_models, and bootstrap median difference."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, replace
from itertools import product
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from sediment_derive.ci_resolution import CIProvenance, CommitVerdictPolicy
from sediment_derive.repository_identity import (
    CommitKey,
    RepositoryIdentity,
    RepositoryKey,
)
from sediment_export.outcome_report import (
    CIGrain,
    ModelCommitEvidence,
    ModelOutcomeReport,
    ModelOutcomeReportResult,
)
from sediment_export.significance import (
    SMALL_N_THRESHOLD,
    CommitOverlap,
    InsufficientReason,
    bootstrap_median_difference,
    cohens_h,
    compare_models,
    compare_report_models,
    paired_commit_comparison,
    two_proportion_z_test,
)


def _report(
    model: str,
    *,
    completions: int,
    attributed: int,
    attributed_commits: int,
    ci_linked: int,
    ci_passed: int,
) -> ModelOutcomeReport:
    return ModelOutcomeReport(
        model=model,
        since_days=None,
        completions=completions,
        attributed_inference_calls=attributed,
        attribution_rate=attributed / completions if completions else None,
        attribution_rate_ci=None,
        attributed_commits=attributed_commits,
        ci_linked=ci_linked,
        ci_passed=ci_passed,
        ci_pass_rate=ci_passed / ci_linked if ci_linked else None,
        ci_pass_rate_ci=None,
        explicit_accepts=0,
        explicit_rejects=0,
        mean_similarity=None,
        provenance=CIProvenance("7", 0, commit_verdict=CommitVerdictPolicy()),
        grain=CIGrain.COMMIT,
    )


def _commit(number: int, repository_id: str = "101") -> CommitKey:
    return CommitKey(
        RepositoryKey(
            "acme", RepositoryIdentity("github", "github.com", repository_id)
        ),
        f"{number:040x}",
    )


def _compare(
    attributed_a: dict[CommitKey, int],
    attributed_b: dict[CommitKey, int],
    ci_a: dict[CommitKey, bool],
    ci_b: dict[CommitKey, bool],
    *,
    completions: int = 100,
    unresolved_b: int = 0,
):
    """Build rows from the same commits as their evidence."""
    pairs = []
    for model, attributed, ci, unresolved in (
        ("model-a", attributed_a, ci_a, 0),
        ("model-b", attributed_b, ci_b, unresolved_b),
    ):
        calls = {
            key: frozenset(f"{model}-{key.commit_sha}-{i}" for i in range(count))
            for key, count in attributed.items()
        }
        pairs.append(
            (
                _report(
                    model,
                    completions=completions,
                    attributed=sum(attributed.values()) + unresolved,
                    attributed_commits=len(calls),
                    ci_linked=len(ci),
                    ci_passed=sum(ci.values()),
                ),
                ModelCommitEvidence(
                    calls, ci, frozenset(f"unknown-{i}" for i in range(unresolved))
                ),
            )
        )
    (report_a, evidence_a), (report_b, evidence_b) = pairs
    return compare_models(report_a, report_b, evidence_a, evidence_b)


def _paired(both: int, a_only: int, b_only: int, neither: int, **options):
    outcomes = (
        [(True, True)] * both
        + [(True, False)] * a_only
        + [(False, True)] * b_only
        + [(False, False)] * neither
    )
    return paired_commit_comparison(
        {_commit(i): a for i, (a, _) in enumerate(outcomes)},
        {_commit(i): b for i, (_, b) in enumerate(outcomes)},
        **options,
    )


def test_real_difference_80_of_100_vs_50_of_100_matches_hand_computed_reference() -> (
    None
):
    result = two_proportion_z_test(80, 100, 50, 100)

    assert result.insufficient_data is False
    assert result.small_n is False
    assert result.proportion_a == 0.8
    assert result.proportion_b == 0.5
    assert math.isclose(result.difference, 0.3, rel_tol=1e-9)
    assert math.isclose(result.z_stat, 4.447495899966608, rel_tol=1e-9)
    assert math.isclose(result.p_value, 8.687711676946819e-06, rel_tol=1e-6)
    assert math.isclose(result.cohens_h, 0.643501108793284, rel_tol=1e-12)
    assert math.isclose(result.ci_low, 0.17450107106096127, rel_tol=1e-9)
    assert math.isclose(result.ci_high, 0.42549892893903885, rel_tol=1e-9)
    assert result.significant_at_alpha is True
    assert result.significant_after_bonferroni is True


def test_cohens_h_matches_hand_computed_reference() -> None:
    assert math.isclose(cohens_h(0.8, 0.5), 0.643501108793284, rel_tol=1e-12)
    with pytest.raises(ValueError, match="proportion_a"):
        cohens_h(-0.1, 0.5)
    with pytest.raises(ValueError, match="proportion_b"):
        cohens_h(0.5, 1.1)


def test_no_difference_50_of_100_vs_50_of_100_yields_large_p_and_ci_spans_zero() -> (
    None
):
    result = two_proportion_z_test(50, 100, 50, 100)

    assert result.insufficient_data is False
    assert result.difference == 0.0
    assert result.z_stat == 0.0
    assert result.p_value == 1.0
    assert math.isclose(result.ci_low, -0.13859038243496774, rel_tol=1e-9)
    assert math.isclose(result.ci_high, 0.13859038243496774, rel_tol=1e-9)
    assert result.significant_at_alpha is False
    assert result.significant_after_bonferroni is False


def test_small_n_flagged_without_crashing() -> None:
    result = two_proportion_z_test(1, 2, 2, 3)

    assert result.insufficient_data is False
    assert result.small_n is True
    assert result.proportion_a == 0.5
    assert math.isclose(result.proportion_b, 2 / 3, rel_tol=1e-9)

    at_threshold = two_proportion_z_test(15, SMALL_N_THRESHOLD, 15, SMALL_N_THRESHOLD)
    assert at_threshold.small_n is False
    below_threshold = two_proportion_z_test(
        15, SMALL_N_THRESHOLD - 1, 15, SMALL_N_THRESHOLD
    )
    assert below_threshold.small_n is True


@pytest.mark.parametrize(
    ("args", "proportions"),
    [
        ((0, 0, 10, 20), (None, 0.5)),
        ((0, 20, 0, 0), (0.0, None)),
        ((0, 0, 0, 0), (None, None)),
    ],
)
def test_no_trials_keeps_the_measured_arm_and_no_inference(args, proportions) -> None:
    result = two_proportion_z_test(*args)

    assert result.insufficient_data is True
    assert result.insufficient_reason is InsufficientReason.NO_TRIALS
    assert result.interval_unavailable_reason is InsufficientReason.NO_TRIALS
    assert result.small_n is True
    assert (result.proportion_a, result.proportion_b) == proportions
    assert (result.n_a, result.n_b) == (args[1], args[3])
    assert result.difference is result.cohens_h is result.z_stat is None
    assert result.p_value is result.ci_low is result.ci_high is None
    assert result.significant_at_alpha is False
    assert result.significant_after_bonferroni is False
    large_other = two_proportion_z_test(0, 0, 20, 40)
    assert large_other.small_n is True
    assert large_other.insufficient_reason is InsufficientReason.NO_TRIALS


@pytest.mark.parametrize("args", [(50, 50, 40, 40), (0, 50, 0, 40)])
def test_equal_boundary_rates_decline_undefined_pooled_test(args) -> None:
    result = two_proportion_z_test(*args)
    _assert_declined(result, InsufficientReason.ZERO_STANDARD_ERROR)
    assert result.proportion_a == result.proportion_b == args[0] / args[1]
    assert result.difference == result.cohens_h == 0.0
    assert (result.n_a, result.n_b) == (50, 40)


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [(90, 10, 1.1224297172982926e-29), (100, 0, 2.0884875837625446e-45)],
)
def test_two_sided_normal_tail_preserves_small_probabilities(a, b, expected):
    for left, right in ((a, b), (b, a)):
        result = two_proportion_z_test(left, 100, right, 100)
        assert result.p_value == pytest.approx(expected, rel=1e-12, abs=0)
        assert result.significant_after_bonferroni
        assert not result.insufficient_data
        if left in (0, 100):
            assert result.ci_low is result.ci_high is None
            assert (
                result.interval_unavailable_reason
                is InsufficientReason.ZERO_STANDARD_ERROR
            )


@pytest.mark.parametrize("args", [(2, 1, 1, 2), (1, 2, -1, 2), (0, -1, 1, 2)])
def test_impossible_counts_are_rejected(args) -> None:
    with pytest.raises(ValueError, match="successes"):
        two_proportion_z_test(*args)


@pytest.mark.parametrize(
    ("args", "z_stat", "p_value", "interval"),
    [
        # statsmodels 0.15.0: proportions_ztest and the Wald interval from
        # confint_proportions_2indep.
        (
            (33, 100, 20, 100),
            2.0828680009133076,
            0.03726325708596969,
            (0.009004960574140408, 0.2509950394258596),
        ),
        (
            (7, 40, 18, 35),
            -3.1096049358628908,
            0.0018733772679604555,
            (-0.5424650878218398, -0.1361063407495887),
        ),
        (
            (0, 40, 6, 35),
            -2.7300945311597404,
            0.006331616694821337,
            (-0.29628780036559077, -0.04656934249155209),
        ),
    ],
)
def test_disjoint_populations_match_statsmodels(args, z_stat, p_value, interval):
    successes_a, n_a, successes_b, n_b = args
    offset = 1000
    comparison = _compare(
        {_commit(i): 1 for i in range(n_a)},
        {_commit(offset + i): 1 for i in range(n_b)},
        {_commit(i): i < successes_a for i in range(n_a)},
        {_commit(offset + i): i < successes_b for i in range(n_b)},
    )
    result = comparison.ci_pass_rate

    assert result == two_proportion_z_test(*args, comparison_family_size=2)
    assert result.z_stat == pytest.approx(z_stat, rel=1e-9)
    assert result.p_value == pytest.approx(p_value, rel=1e-9)
    assert (result.ci_low, result.ci_high) == pytest.approx(interval, rel=1e-9)
    assert comparison.ci_commits == CommitOverlap(n_a, n_b, 0)
    assert (
        comparison.ci_pass_rate_paired.insufficient_reason
        is InsufficientReason.NO_SHARED_COMMITS
    )


def test_bonferroni_adjustment_separates_raw_only_from_corrected() -> None:
    result = two_proportion_z_test(33, 100, 20, 100, comparison_family_size=2)
    assert result.alpha == 0.05
    assert result.bonferroni_alpha == 0.025
    assert result.significant_at_alpha is True
    assert result.significant_after_bonferroni is False


def test_compare_models_wires_both_metrics_and_is_deterministic() -> None:
    def build():
        return _compare(
            {_commit(i): 1 for i in range(80)},
            {_commit(100 + i): 1 for i in range(50)},
            {_commit(i): i < 64 for i in range(80)},
            {_commit(100 + i): i < 25 for i in range(50)},
        )

    first = build()

    assert first == build()
    assert (first.model_a, first.model_b) == ("model-a", "model-b")
    assert first.comparison_family_size == 2
    assert first.bonferroni_alpha == 0.025
    assert first.attributed_commits == first.ci_commits == CommitOverlap(80, 50, 0)
    assert first.ci_pass_rate == two_proportion_z_test(
        64, 80, 25, 50, comparison_family_size=2
    )
    assert first.attribution_rate == two_proportion_z_test(
        80, 100, 50, 100, comparison_family_size=2
    )


def _assert_declined(result, reason: InsufficientReason) -> None:
    assert result.insufficient_data is True
    assert result.insufficient_reason is reason
    assert result.interval_unavailable_reason is reason
    assert result.p_value is result.z_stat is result.ci_low is result.ci_high is None
    assert result.significant_at_alpha is False
    assert result.significant_after_bonferroni is False


def test_partial_overlap_declines_independence_without_dropping_commits() -> None:
    # The full populations differ sharply: 40/40 against 10/40.
    result = _compare(
        {_commit(i): 1 for i in range(40)},
        {_commit(30 + i): 1 for i in range(40)},
        {_commit(i): True for i in range(40)},
        {_commit(30 + i): i < 10 for i in range(40)},
    )

    assert result.attributed_commits == result.ci_commits == CommitOverlap(40, 40, 10)
    _assert_declined(result.ci_pass_rate, InsufficientReason.SHARED_COMMITS)
    assert (result.ci_pass_rate.n_a, result.ci_pass_rate.n_b) == (40, 40)
    assert result.ci_pass_rate.proportion_a == 1.0
    assert result.ci_pass_rate.proportion_b == 0.25
    assert result.ci_pass_rate.difference == 0.75
    _assert_declined(result.attribution_rate, InsufficientReason.SHARED_COMMITS)
    paired = result.ci_pass_rate_paired
    assert paired.matched_commits == 10
    assert (paired.excluded_a_only, paired.excluded_b_only) == (30, 30)
    assert paired.successes_both == 10
    assert paired.p_value is None
    assert paired.insufficient_reason is InsufficientReason.NO_DISCORDANT_PAIRS


def test_equal_shas_in_two_repositories_are_different_commits() -> None:
    result = _compare(
        {_commit(1): 1},
        {_commit(1, "202"): 1},
        {_commit(1): True},
        {_commit(1, "202"): False},
    )

    assert result.attributed_commits == result.ci_commits == CommitOverlap(1, 1, 0)
    assert result.ci_pass_rate.p_value is not None
    assert result.attribution_rate.p_value is not None


def test_repeated_or_unresolved_calls_decline_only_the_attribution_test() -> None:
    ci = {_commit(1): True}, {_commit(2): False}
    repeated = _compare({_commit(1): 5}, {_commit(2): 1}, *ci)
    unresolved = _compare({_commit(1): 1}, {_commit(2): 1}, *ci, unresolved_b=1)

    _assert_declined(
        repeated.attribution_rate, InsufficientReason.REPEATED_COMMIT_CALLS
    )
    assert repeated.attribution_rate.proportion_a == 0.05
    assert repeated.attributed_commits == CommitOverlap(1, 1, 0)
    _assert_declined(
        unresolved.attribution_rate, InsufficientReason.COMMIT_IDENTITY_UNRESOLVED
    )
    assert repeated.ci_pass_rate == unresolved.ci_pass_rate
    assert repeated.ci_pass_rate.p_value is not None


@pytest.mark.parametrize(
    ("a_only", "b_only", "p_value"),
    [
        # scipy 1.18.1 binomtest(b, b + c, 0.5) and statsmodels 0.15.0
        # mcnemar(exact=True) agree on each value.
        (1, 0, 1.0),
        (5, 0, 0.0625),
        (6, 0, 0.03125),
        (10, 2, 0.03857421875),
        (3, 12, 0.03515625),
        (4, 4, 1.0),
        (59, 121, 4.434449263755162e-06),
        (700, 600, 0.006015793861044926),
    ],
)
def test_paired_comparison_matches_scipy_and_statsmodels(a_only, b_only, p_value):
    result = _paired(7, a_only, b_only, 9)

    assert result.p_value == pytest.approx(p_value, rel=1e-9)
    matched = 16 + a_only + b_only
    assert result.matched_commits == matched
    assert result.difference == pytest.approx((a_only - b_only) / matched)
    assert result.grain is CIGrain.COMMIT
    assert result.insufficient_reason is None


def test_paired_p_value_matches_enumerated_sign_assignments() -> None:
    for discordant in range(1, 11):
        for a_only in range(discordant + 1):
            extreme = abs(2 * a_only - discordant)
            assignments = list(product((-1, 1), repeat=discordant))
            expected = sum(abs(sum(signs)) >= extreme for signs in assignments)
            result = _paired(0, a_only, discordant - a_only, 0)
            assert result.p_value == expected / len(assignments)


def test_paired_ties_change_rates_and_never_the_p_value() -> None:
    without_ties = _paired(0, 9, 1, 0)
    with_ties = _paired(20, 9, 1, 30)

    assert with_ties.p_value == without_ties.p_value
    assert without_ties.difference == 0.8
    assert with_ties.difference == pytest.approx(8 / 60)
    assert (without_ties.small_n, with_ties.small_n) == (True, False)


def test_paired_bonferroni_separates_raw_from_corrected() -> None:
    result = _paired(0, 6, 0, 0, comparison_family_size=2)
    assert result.p_value == 0.03125
    assert result.significant_at_alpha is True
    assert result.significant_after_bonferroni is False


@pytest.mark.parametrize(("both", "neither", "rate"), [(5, 0, 1.0), (0, 5, 0.0)])
def test_paired_without_discordance_keeps_measured_rates(both, neither, rate) -> None:
    result = _paired(both, 0, 0, neither)

    assert result.insufficient_reason is InsufficientReason.NO_DISCORDANT_PAIRS
    assert result.insufficient_data is True
    assert result.p_value is None
    assert result.significant_at_alpha is False
    assert result.proportion_a == result.proportion_b == rate
    assert result.difference == 0.0


def test_paired_without_shared_commits_has_no_estimate() -> None:
    result = paired_commit_comparison({_commit(1): True}, {_commit(2): False})

    assert result.insufficient_reason is InsufficientReason.NO_SHARED_COMMITS
    assert result.matched_commits == 0
    assert (result.excluded_a_only, result.excluded_b_only) == (1, 1)
    assert result.proportion_a is result.proportion_b is result.difference is None
    assert result.p_value is None


def test_paired_comparison_validates_thresholds() -> None:
    with pytest.raises(ValueError, match="alpha"):
        paired_commit_comparison({}, {}, alpha=1.0)
    with pytest.raises(ValueError, match="comparison_family_size"):
        paired_commit_comparison({}, {}, comparison_family_size=0)


def test_absent_model_is_serialized_as_null_and_equal_models_are_rejected() -> None:
    result = ModelOutcomeReportResult(rows=[])
    payload = asdict(compare_report_models(result, "model-a", "model-b", 30))

    for metric in ("ci_pass_rate", "attribution_rate"):
        assert payload[metric]["p_value"] is None
        assert payload[metric]["proportion_a"] is None
        assert payload[metric]["insufficient_reason"] == "no_trials"
    with pytest.raises(ValueError, match="different"):
        compare_report_models(result, "model-a", "model-a", 30)


def test_bootstrap_median_difference_is_deterministic_and_order_independent() -> None:
    values_a = [100.0, 200.0, 300.0, 400.0, 500.0]
    values_b = [50.0, 100.0, 150.0, 200.0, 250.0]

    first = bootstrap_median_difference(values_a, values_b)
    reversed_order = bootstrap_median_difference(
        list(reversed(values_a)), list(reversed(values_b))
    )

    assert first == reversed_order
    assert first.insufficient_data is False
    assert first.small_n is True
    assert first.median_a == 300.0
    assert first.median_b == 150.0
    assert first.difference == -150.0
    assert first.ci_low is not None and first.ci_high is not None
    assert first.ci_low <= first.difference <= first.ci_high


def test_bootstrap_median_difference_handles_insufficient_and_invalid_inputs() -> None:
    insufficient = bootstrap_median_difference([100.0], [200.0, 300.0])
    assert insufficient.insufficient_data is True
    assert insufficient.insufficient_reason is InsufficientReason.FEWER_THAN_TWO_VALUES
    assert insufficient.difference is None
    assert insufficient.ci_low is None
    assert insufficient.ci_high is None

    with pytest.raises(ValueError, match="finite"):
        bootstrap_median_difference([float("nan"), 1.0], [2.0, 3.0])


def test_comparison_rejects_missing_or_inconsistent_evidence():
    row = _report(
        "a",
        completions=40,
        attributed=40,
        attributed_commits=40,
        ci_linked=40,
        ci_passed=40,
    )
    other = replace(row, model="b", ci_passed=10, ci_pass_rate=0.25)
    commits = [_commit(i) for i in range(40)]
    calls = {key: frozenset({f"a-{i}"}) for i, key in enumerate(commits)}
    verdicts = dict.fromkeys(commits, True)
    evidence = ModelCommitEvidence(calls, verdicts)
    other_commits = [_commit(i) for i in range(30, 70)]
    other_evidence = ModelCommitEvidence(
        {key: frozenset({f"b-{i}"}) for i, key in enumerate(other_commits)},
        {key: i < 10 for i, key in enumerate(other_commits)},
    )
    result = ModelOutcomeReportResult(
        rows=[row, other], commit_evidence={"a": evidence, "b": other_evidence}
    )
    comparison = compare_report_models(result, " a ", "b", None)
    assert comparison.model_a == "a"
    assert comparison.ci_commits == CommitOverlap(40, 40, 10)
    _assert_declined(comparison.ci_pass_rate, InsufficientReason.SHARED_COMMITS)
    for partial in ({}, {"a": evidence}):
        with pytest.raises(ValueError, match="commit evidence"):
            compare_report_models(
                replace(result, commit_evidence=partial), "a", "b", None
            )
    for invalid in (
        ModelCommitEvidence(),
        replace(evidence, ci_passed_by_commit={}),
        replace(evidence, ci_passed_by_commit=verdicts | {commits[0]: False}),
        replace(
            evidence, attributed_calls_by_commit=calls | {commits[0]: calls[commits[1]]}
        ),
        replace(evidence, ci_passed_by_commit=dict.fromkeys(other_commits, True)),
    ):
        with pytest.raises(ValueError, match="commit evidence"):
            compare_models(row, other, invalid, other_evidence)


@pytest.mark.parametrize("name", [" ", " a ", "a", "a\x00"])
def test_invalid_or_equivalent_model_selectors_are_rejected(name):
    with pytest.raises(ValueError, match="model"):
        compare_report_models(ModelOutcomeReportResult(rows=[]), "a", name, None)


def test_paired_comparison_rejects_non_bool_and_non_commit_key_inputs() -> None:
    key = _commit(1)
    with pytest.raises(ValueError, match="bool"):
        paired_commit_comparison({key: 2}, {key: 3})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="bool"):
        paired_commit_comparison({key: "passed"}, {key: True})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="CommitKey"):
        paired_commit_comparison({"not-a-key": True}, {key: True})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="comparison_family_size"):
        paired_commit_comparison({}, {}, comparison_family_size=float("nan"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="small_n_threshold"):
        paired_commit_comparison({}, {}, small_n_threshold=0)
    mixed = _paired(3, 0, 0, 2)
    assert mixed.proportion_a == mixed.proportion_b == pytest.approx(0.6)
    assert mixed.insufficient_reason is InsufficientReason.NO_DISCORDANT_PAIRS
    assert _paired(29, 0, 0, 0).small_n is True
    assert _paired(30, 0, 0, 0).small_n is False
    assert _paired(0, 1000, 1000, 0).p_value == 1.0


def test_comparison_validation_clipping_and_schema_contract() -> None:
    # Wald bounds clip to [-1, 1] and extreme confidence stays finite.
    clipped = two_proportion_z_test(29, 30, 1, 30)
    assert clipped.small_n is False
    assert clipped.ci_high == 1.0
    assert two_proportion_z_test(1, 30, 29, 30).ci_low == -1.0
    extreme = two_proportion_z_test(5, 10, 2, 10, confidence=1.0 - 1e-16)
    assert extreme.ci_low == -1.0 and extreme.ci_high == 1.0

    # Unequal opposite boundaries keep pooled p-value and withhold Wald CI.
    opposite = two_proportion_z_test(10, 10, 0, 20)
    assert opposite.insufficient_data is False
    assert opposite.insufficient_reason is None
    assert opposite.p_value is not None and opposite.p_value < 1e-6
    assert opposite.cohens_h == pytest.approx(math.pi)
    assert opposite.ci_low is opposite.ci_high is None
    assert (
        opposite.interval_unavailable_reason is InsufficientReason.ZERO_STANDARD_ERROR
    )

    for bad in (float("nan"), True, 0):
        with pytest.raises(ValueError, match="comparison_family_size"):
            two_proportion_z_test(1, 2, 1, 2, comparison_family_size=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="small_n_threshold"):
            two_proportion_z_test(1, 2, 1, 2, small_n_threshold=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="small_n_threshold"):
        bootstrap_median_difference([1.0, 2.0], [3.0, 4.0], small_n_threshold=0)
    with pytest.raises(ValueError, match="bootstrap_iterations"):
        bootstrap_median_difference(
            [1.0, 2.0],
            [3.0, 4.0],
            bootstrap_iterations=float("nan"),  # type: ignore[arg-type]
        )

    # compare_models validates parameters before computing bonferroni_alpha
    # and ModelCommitEvidence rejects key-type/string/bool/mutation bypasses.
    key = _commit(1)
    row_a = _report(
        "model-a",
        completions=1,
        attributed=1,
        attributed_commits=1,
        ci_linked=1,
        ci_passed=1,
    )
    row_b = _report(
        "model-b",
        completions=1,
        attributed=1,
        attributed_commits=1,
        ci_linked=1,
        ci_passed=0,
    )
    raw_calls = {key: frozenset({"call-a"})}
    raw_ci = {key: True}
    ev_a = ModelCommitEvidence(raw_calls, raw_ci)
    raw_calls[_commit(2)] = frozenset({"mutated"})
    raw_ci[_commit(2)] = False
    assert len(ev_a.attributed_calls_by_commit) == 1
    assert len(ev_a.ci_passed_by_commit) == 1

    ev_b = ModelCommitEvidence({_commit(2): frozenset({"call-b"})}, {_commit(2): False})
    with pytest.raises(ValueError, match="comparison_family_size"):
        compare_models(row_a, row_b, ev_a, ev_b, comparison_family_size=0)

    for bad_evidence in (
        ModelCommitEvidence({"sha": frozenset({"call-b"})}, {"sha": False}),  # type: ignore[dict-item]
        ModelCommitEvidence({_commit(2): "x"}, {_commit(2): False}),  # type: ignore[dict-item]
        ModelCommitEvidence({_commit(2): frozenset()}, {_commit(2): False}),
        ModelCommitEvidence({_commit(2): frozenset({""})}, {_commit(2): False}),
        ModelCommitEvidence({_commit(2): frozenset({"call-b"})}, {_commit(2): 0}),  # type: ignore[dict-item]
    ):
        with pytest.raises(ValueError, match="commit evidence"):
            compare_models(row_a, row_b, ev_a, bad_evidence)
    with pytest.raises(ValueError, match="commit evidence"):
        ev_a.validate_for(replace(row_a, completions=0))

    # Serialized ModelComparison matches published v1.json schema.
    root = Path(__file__).resolve().parents[3]
    schema = json.loads(
        (root / "schemas/derived-artifacts/model-comparison/v1.json").read_text()
    )
    validator = Draft202012Validator(schema)
    for comparison in (
        compare_models(row_a, row_b, ev_a, ev_b),
        _compare(
            {_commit(1): 2}, {_commit(2): 1}, {_commit(1): True}, {_commit(2): False}
        ),
        _compare(
            {_commit(1): 1}, {_commit(1): 1}, {_commit(1): True}, {_commit(1): True}
        ),
    ):
        validator.validate(json.loads(json.dumps(asdict(comparison))))
