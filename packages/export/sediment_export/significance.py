# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stdlib-only two-arm comparisons for operational model and compute reports.

Model comparisons run a two-proportion z-test over CI pass rate and Attribution
rate, using pooled SE for the z-statistic/p-value and unpooled SE for the
confidence interval. Compute-report duration comparisons run a fixed-seed
percentile bootstrap over median differences.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist

from .outcome_report import ModelOutcomeReport

_STANDARD_NORMAL = NormalDist()
DEFAULT_ALPHA = 0.05
COMPARE_TEST_FAMILY_SIZE = 2
SMALL_N_THRESHOLD = 30
DEFAULT_BOOTSTRAP_ITERATIONS = 2_000
DEFAULT_BOOTSTRAP_SEED = 151
_INSUFFICIENT_PLACEHOLDER = 0.0


@dataclass(frozen=True)
class ProportionComparison:
    """One metric's two-proportion z-test between model A and model B."""

    proportion_a: float
    proportion_b: float
    difference: float
    cohens_h: float
    ci_low: float
    ci_high: float
    z_stat: float
    p_value: float
    alpha: float
    bonferroni_alpha: float
    significant_at_alpha: bool
    significant_after_bonferroni: bool
    n_a: int
    n_b: int
    insufficient_data: bool
    small_n: bool


@dataclass(frozen=True)
class ModelComparison:
    """Two-arm model comparison over CI pass rate and Attribution rate."""

    model_a: str
    model_b: str
    alpha: float
    bonferroni_alpha: float
    comparison_family_size: int
    ci_pass_rate: ProportionComparison
    attribution_rate: ProportionComparison


@dataclass(frozen=True)
class MedianDifference:
    """Fixed-seed bootstrap interval for ``median(b) - median(a)``."""

    n_a: int
    n_b: int
    median_a: float | None
    median_b: float | None
    difference: float | None
    ci_low: float | None
    ci_high: float | None
    confidence: float
    bootstrap_iterations: int
    seed: int
    small_n: bool
    insufficient_data: bool


def cohens_h(proportion_a: float, proportion_b: float) -> float:
    """Cohen's h standardized effect size for two proportions."""
    if not 0 <= proportion_a <= 1:
        raise ValueError("proportion_a must be between 0 and 1")
    if not 0 <= proportion_b <= 1:
        raise ValueError("proportion_b must be between 0 and 1")
    return 2 * math.asin(math.sqrt(proportion_a)) - 2 * math.asin(
        math.sqrt(proportion_b)
    )


def two_proportion_z_test(
    successes_a: int,
    n_a: int,
    successes_b: int,
    n_b: int,
    *,
    confidence: float = 0.95,
    alpha: float = DEFAULT_ALPHA,
    comparison_family_size: int = 1,
    small_n_threshold: int = SMALL_N_THRESHOLD,
) -> ProportionComparison:
    """Run a two-proportion z-test with pooled SE for p and unpooled SE for CI."""
    if not 0 < alpha < 1:
        raise ValueError("alpha must be between 0 and 1")
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    if comparison_family_size <= 0:
        raise ValueError("comparison_family_size must be positive")
    bonferroni_alpha = alpha / comparison_family_size

    if n_a <= 0 or n_b <= 0:
        return ProportionComparison(
            proportion_a=_INSUFFICIENT_PLACEHOLDER,
            proportion_b=_INSUFFICIENT_PLACEHOLDER,
            difference=_INSUFFICIENT_PLACEHOLDER,
            cohens_h=_INSUFFICIENT_PLACEHOLDER,
            ci_low=_INSUFFICIENT_PLACEHOLDER,
            ci_high=_INSUFFICIENT_PLACEHOLDER,
            z_stat=_INSUFFICIENT_PLACEHOLDER,
            p_value=_INSUFFICIENT_PLACEHOLDER,
            alpha=alpha,
            bonferroni_alpha=bonferroni_alpha,
            significant_at_alpha=False,
            significant_after_bonferroni=False,
            n_a=n_a,
            n_b=n_b,
            insufficient_data=True,
            small_n=False,
        )

    p_a = successes_a / n_a
    p_b = successes_b / n_b
    difference = p_a - p_b
    pooled_p = (successes_a + successes_b) / (n_a + n_b)
    se_pooled = math.sqrt(pooled_p * (1 - pooled_p) * (1 / n_a + 1 / n_b))
    if se_pooled == 0:
        z_stat = 0.0
        p_value = 1.0
    else:
        z_stat = difference / se_pooled
        p_value = 2 * (1 - _STANDARD_NORMAL.cdf(abs(z_stat)))

    se_unpooled = math.sqrt(p_a * (1 - p_a) / n_a + p_b * (1 - p_b) / n_b)
    z_crit = _STANDARD_NORMAL.inv_cdf(1 - (1 - confidence) / 2)
    return ProportionComparison(
        proportion_a=p_a,
        proportion_b=p_b,
        difference=difference,
        cohens_h=cohens_h(p_a, p_b),
        ci_low=difference - z_crit * se_unpooled,
        ci_high=difference + z_crit * se_unpooled,
        z_stat=z_stat,
        p_value=p_value,
        alpha=alpha,
        bonferroni_alpha=bonferroni_alpha,
        significant_at_alpha=p_value < alpha,
        significant_after_bonferroni=p_value < bonferroni_alpha,
        n_a=n_a,
        n_b=n_b,
        insufficient_data=False,
        small_n=(n_a < small_n_threshold or n_b < small_n_threshold),
    )


def compare_models(
    report_a: ModelOutcomeReport,
    report_b: ModelOutcomeReport,
    *,
    confidence: float = 0.95,
    alpha: float = DEFAULT_ALPHA,
    comparison_family_size: int = COMPARE_TEST_FAMILY_SIZE,
) -> ModelComparison:
    """Compare two model report rows on CI pass rate and Attribution rate."""
    return ModelComparison(
        model_a=report_a.model,
        model_b=report_b.model,
        alpha=alpha,
        bonferroni_alpha=alpha / comparison_family_size,
        comparison_family_size=comparison_family_size,
        ci_pass_rate=two_proportion_z_test(
            report_a.ci_passed,
            report_a.ci_linked,
            report_b.ci_passed,
            report_b.ci_linked,
            confidence=confidence,
            alpha=alpha,
            comparison_family_size=comparison_family_size,
        ),
        attribution_rate=two_proportion_z_test(
            report_a.attributed_inference_calls,
            report_a.completions,
            report_b.attributed_inference_calls,
            report_b.completions,
            confidence=confidence,
            alpha=alpha,
            comparison_family_size=comparison_family_size,
        ),
    )


def bootstrap_median_difference(
    values_a: Sequence[float],
    values_b: Sequence[float],
    *,
    confidence: float = 0.95,
    small_n_threshold: int = SMALL_N_THRESHOLD,
    bootstrap_iterations: int = DEFAULT_BOOTSTRAP_ITERATIONS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> MedianDifference:
    """Estimate ``median(b) - median(a)`` with a fixed-seed bootstrap interval."""
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    if bootstrap_iterations < 2:
        raise ValueError("bootstrap_iterations must be at least 2")
    a = sorted(float(value) for value in values_a)
    b = sorted(float(value) for value in values_b)
    if not all(math.isfinite(value) for value in (*a, *b)):
        raise ValueError("bootstrap_median_difference values must be finite")
    median_a = statistics.median(a) if a else None
    median_b = statistics.median(b) if b else None
    small_n = min(len(a), len(b)) < small_n_threshold
    if len(a) < 2 or len(b) < 2:
        return MedianDifference(
            n_a=len(a),
            n_b=len(b),
            median_a=median_a,
            median_b=median_b,
            difference=None,
            ci_low=None,
            ci_high=None,
            confidence=confidence,
            bootstrap_iterations=bootstrap_iterations,
            seed=seed,
            small_n=small_n,
            insufficient_data=True,
        )
    rng = random.Random(seed)
    differences = sorted(
        statistics.median(rng.choices(b, k=len(b)))
        - statistics.median(rng.choices(a, k=len(a)))
        for _ in range(bootstrap_iterations)
    )
    tail = (1 - confidence) / 2
    return MedianDifference(
        n_a=len(a),
        n_b=len(b),
        median_a=median_a,
        median_b=median_b,
        difference=median_b - median_a,
        ci_low=_percentile(differences, tail),
        ci_high=_percentile(differences, 1 - tail),
        confidence=confidence,
        bootstrap_iterations=bootstrap_iterations,
        seed=seed,
        small_n=small_n,
        insufficient_data=False,
    )


def _percentile(sorted_values: list[float], quantile: float) -> float:
    if not sorted_values:
        raise ValueError("sorted_values must not be empty")
    if not 0 <= quantile <= 1:
        raise ValueError("quantile must be between 0 and 1")
    position = quantile * (len(sorted_values) - 1)
    lower_idx = math.floor(position)
    upper_idx = math.ceil(position)
    if lower_idx == upper_idx:
        return sorted_values[lower_idx]
    fraction = position - lower_idx
    return (
        sorted_values[lower_idx] * (1 - fraction) + sorted_values[upper_idx] * fraction
    )
