# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for two-proportion z-test, compare_models, and bootstrap median difference."""

from __future__ import annotations

import math

import pytest
from sediment_derive import Provenance
from sediment_export.outcome_report import CIGrain, ModelOutcomeReport
from sediment_export.significance import (
    bootstrap_median_difference,
    cohens_h,
    compare_models,
    two_proportion_z_test,
)
from sediment_export.significance import SMALL_N_THRESHOLD


def _report(
    model: str,
    *,
    completions: int,
    attributed: int,
    ci_linked: int,
    ci_passed: int,
) -> ModelOutcomeReport:
    return ModelOutcomeReport(
        model=model,
        since_days=None,
        completions=completions,
        attributed_inference_calls=attributed,
        attribution_rate=attributed / completions if completions else 0.0,
        attribution_rate_ci=(0.0, 0.0),
        ci_linked=ci_linked,
        ci_passed=ci_passed,
        ci_pass_rate=ci_passed / ci_linked if ci_linked else 0.0,
        ci_pass_rate_ci=(0.0, 0.0),
        explicit_accepts=0,
        explicit_rejects=0,
        mean_similarity=0.0,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        grain=CIGrain.COMMIT,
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


def test_zero_denominator_returns_insufficient_data_placeholders() -> None:
    for args in ((0, 0, 10, 20), (10, 20, 0, 0), (0, 0, 0, 0)):
        result = two_proportion_z_test(*args)
        assert result.insufficient_data is True
        assert result.proportion_a == 0.0
        assert result.proportion_b == 0.0
        assert result.difference == 0.0
        assert result.z_stat == 0.0
        assert result.p_value == 0.0
        assert result.significant_at_alpha is False
        assert result.significant_after_bonferroni is False


def test_degenerate_pooled_se_returns_zero_z_and_unit_p() -> None:
    for args in ((50, 50, 40, 40), (0, 50, 0, 40)):
        result = two_proportion_z_test(*args)
        assert result.insufficient_data is False
        assert result.difference == 0.0
        assert result.z_stat == 0.0
        assert result.p_value == 1.0


def test_bonferroni_adjustment_separates_raw_only_from_corrected() -> None:
    result = two_proportion_z_test(33, 100, 20, 100, comparison_family_size=2)
    assert result.alpha == 0.05
    assert result.bonferroni_alpha == 0.025
    assert result.significant_at_alpha is True
    assert result.significant_after_bonferroni is False


def test_compare_models_wires_both_metrics_and_is_deterministic() -> None:
    report_a = _report(
        "model-a", completions=100, attributed=80, ci_linked=80, ci_passed=64
    )
    report_b = _report(
        "model-b", completions=100, attributed=50, ci_linked=50, ci_passed=25
    )

    first = compare_models(report_a, report_b)
    second = compare_models(report_a, report_b)

    assert first == second
    assert first.model_a == "model-a"
    assert first.model_b == "model-b"
    assert first.comparison_family_size == 2
    assert first.bonferroni_alpha == 0.025
    assert first.ci_pass_rate == two_proportion_z_test(
        64, 80, 25, 50, comparison_family_size=2
    )
    assert first.attribution_rate == two_proportion_z_test(
        80, 100, 50, 100, comparison_family_size=2
    )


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
    assert insufficient.difference is None
    assert insufficient.ci_low is None
    assert insufficient.ci_high is None

    with pytest.raises(ValueError, match="finite"):
        bootstrap_median_difference([float("nan"), 1.0], [2.0, 3.0])
