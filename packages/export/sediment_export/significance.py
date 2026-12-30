# SPDX-License-Identifier: AGPL-3.0-or-later
"""Two-arm comparisons for operational model and compute reports.

Independent model comparisons run a two-proportion z-test over CI pass rate and
Attribution rate, using pooled SE for the z-statistic/p-value and unpooled SE
for the confidence interval. They keep their full population and decline
inference when commits break independence. The separate paired comparison runs
an exact McNemar test over the commits both models share. Compute-report
duration comparisons run a fixed-seed percentile bootstrap over median
differences.

An unavailable statistic is ``None`` with an ``InsufficientReason``, never zero.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from statistics import NormalDist
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError
from sediment_core import ModelName
from sediment_derive.repository_identity import CommitKey

from .outcome_report import (
    CIGrain,
    ModelCommitEvidence,
    ModelOutcomeReport,
    ModelOutcomeReportResult,
    NonNegativeInt,
    UnitRate,
    row_for_model,
)

PositiveInt = Annotated[int, Field(ge=1)]
OpenUnitFloat = Annotated[float, Field(gt=0.0, lt=1.0)]
SignedUnitRate = Annotated[float, Field(ge=-1.0, le=1.0)]

_MODEL_NAME = TypeAdapter(ModelName)
_STANDARD_NORMAL = NormalDist()
DEFAULT_ALPHA = 0.05
COMPARE_TEST_FAMILY_SIZE = 2
SMALL_N_THRESHOLD = 30
DEFAULT_BOOTSTRAP_ITERATIONS = 2_000
DEFAULT_BOOTSTRAP_SEED = 151


class InsufficientReason(StrEnum):
    """Why a comparison reports no inference."""

    NO_TRIALS = "no_trials"
    ZERO_STANDARD_ERROR = "zero_standard_error"
    COMMIT_IDENTITY_UNRESOLVED = "commit_identity_unresolved"
    SHARED_COMMITS = "shared_commits"
    REPEATED_COMMIT_CALLS = "repeated_commit_calls"
    NO_SHARED_COMMITS = "no_shared_commits"
    NO_DISCORDANT_PAIRS = "no_discordant_pairs"
    FEWER_THAN_TWO_VALUES = "fewer_than_two_values"


ProportionInsufficientReason = Literal[
    InsufficientReason.NO_TRIALS,
    InsufficientReason.ZERO_STANDARD_ERROR,
    InsufficientReason.COMMIT_IDENTITY_UNRESOLVED,
    InsufficientReason.SHARED_COMMITS,
    InsufficientReason.REPEATED_COMMIT_CALLS,
]
PairedInsufficientReason = Literal[
    InsufficientReason.NO_SHARED_COMMITS,
    InsufficientReason.NO_DISCORDANT_PAIRS,
]
BootstrapInsufficientReason = Literal[InsufficientReason.FEWER_THAN_TWO_VALUES]


@dataclass(frozen=True)
class ProportionComparison:
    """One metric's two-proportion z-test between model A and model B.

    ``insufficient_reason`` is set exactly when ``insufficient_data`` is true.
    Measured proportions survive a declined test. Opposite boundaries
    have a pooled test but no Wald interval. Equal boundaries have neither.
    ``interval_unavailable_reason`` covers both cases. Wald bounds are clipped
    to ``[-1.0, 1.0]``.
    """

    proportion_a: UnitRate | None
    proportion_b: UnitRate | None
    difference: SignedUnitRate | None
    cohens_h: float | None
    ci_low: SignedUnitRate | None
    ci_high: SignedUnitRate | None
    z_stat: float | None
    p_value: UnitRate | None
    alpha: OpenUnitFloat
    bonferroni_alpha: OpenUnitFloat
    significant_at_alpha: bool
    significant_after_bonferroni: bool
    n_a: NonNegativeInt
    n_b: NonNegativeInt
    insufficient_data: bool
    small_n: bool
    insufficient_reason: ProportionInsufficientReason | None = None
    interval_unavailable_reason: ProportionInsufficientReason | None = None


@dataclass(frozen=True)
class CommitOverlap:
    """Unique repository-qualified commits per model, and those in both."""

    commits_a: NonNegativeInt
    commits_b: NonNegativeInt
    shared_commits: NonNegativeInt


@dataclass(frozen=True)
class PairedCommitComparison:
    """Exact two-sided McNemar test over commits observed for both models.

    ``difference`` is ``proportion_a - proportion_b`` within the matched commits,
    a different population from the independent comparison. Ties (commits where
    both observations agree) count toward the proportions and not the p-value.
    """

    grain: CIGrain
    matched_commits: NonNegativeInt
    excluded_a_only: NonNegativeInt
    excluded_b_only: NonNegativeInt
    successes_both: NonNegativeInt
    successes_a_only: NonNegativeInt
    successes_b_only: NonNegativeInt
    successes_neither: NonNegativeInt
    proportion_a: UnitRate | None
    proportion_b: UnitRate | None
    difference: SignedUnitRate | None
    p_value: UnitRate | None
    alpha: OpenUnitFloat
    bonferroni_alpha: OpenUnitFloat
    significant_at_alpha: bool
    significant_after_bonferroni: bool
    small_n: bool
    insufficient_data: bool
    insufficient_reason: PairedInsufficientReason | None


@dataclass(frozen=True)
class ModelComparison:
    """Two-arm model comparison over CI pass rate and Attribution rate.

    A CI pass rate supports the independent test or the paired test, never both:
    one needs no shared commits and the other needs at least one. The Bonferroni
    family therefore stays at two.
    """

    model_a: ModelName
    model_b: ModelName
    alpha: OpenUnitFloat
    bonferroni_alpha: OpenUnitFloat
    comparison_family_size: PositiveInt
    attributed_commits: CommitOverlap
    ci_commits: CommitOverlap
    ci_pass_rate: ProportionComparison
    ci_pass_rate_paired: PairedCommitComparison
    attribution_rate: ProportionComparison


@dataclass(frozen=True)
class MedianDifference:
    """Fixed-seed bootstrap interval for ``median(b) - median(a)``."""

    n_a: NonNegativeInt
    n_b: NonNegativeInt
    median_a: float | None
    median_b: float | None
    difference: float | None
    ci_low: float | None
    ci_high: float | None
    confidence: OpenUnitFloat
    bootstrap_iterations: int
    seed: int
    small_n: bool
    insufficient_data: bool
    insufficient_reason: BootstrapInsufficientReason | None = None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_open_unit(value: object, name: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value < 1
    ):
        raise ValueError(f"{name} must be between 0 and 1")


def _validate_positive_int(value: object, name: str, *, minimum: int = 1) -> None:
    if not _is_int(value) or value < minimum:
        if minimum == 1:
            raise ValueError(f"{name} must be positive")
        raise ValueError(f"{name} must be at least {minimum}")


def cohens_h(proportion_a: float, proportion_b: float) -> float:
    """Cohen's h standardized effect size for two proportions."""
    if (
        isinstance(proportion_a, bool)
        or not isinstance(proportion_a, (int, float))
        or not 0 <= proportion_a <= 1
    ):
        raise ValueError("proportion_a must be between 0 and 1")
    if (
        isinstance(proportion_b, bool)
        or not isinstance(proportion_b, (int, float))
        or not 0 <= proportion_b <= 1
    ):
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
    """Run a two-proportion z-test with pooled SE for p and clipped unpooled Wald CI."""
    _validate_open_unit(alpha, "alpha")
    _validate_open_unit(confidence, "confidence")
    _validate_positive_int(comparison_family_size, "comparison_family_size")
    _validate_positive_int(small_n_threshold, "small_n_threshold")
    if (
        not _is_int(successes_a)
        or not _is_int(n_a)
        or not _is_int(successes_b)
        or not _is_int(n_b)
        or not 0 <= successes_a <= n_a
        or not 0 <= successes_b <= n_b
    ):
        raise ValueError("successes must be between 0 and the sample size")
    bonferroni_alpha = alpha / comparison_family_size

    if n_a == 0 or n_b == 0:
        return ProportionComparison(
            proportion_a=successes_a / n_a if n_a else None,
            proportion_b=successes_b / n_b if n_b else None,
            difference=None,
            cohens_h=None,
            ci_low=None,
            ci_high=None,
            z_stat=None,
            p_value=None,
            alpha=alpha,
            bonferroni_alpha=bonferroni_alpha,
            significant_at_alpha=False,
            significant_after_bonferroni=False,
            n_a=n_a,
            n_b=n_b,
            insufficient_data=True,
            small_n=n_a < small_n_threshold or n_b < small_n_threshold,
            insufficient_reason=InsufficientReason.NO_TRIALS,
            interval_unavailable_reason=InsufficientReason.NO_TRIALS,
        )

    p_a = successes_a / n_a
    p_b = successes_b / n_b
    difference = p_a - p_b
    pooled_p = (successes_a + successes_b) / (n_a + n_b)
    se_pooled = math.sqrt(pooled_p * (1 - pooled_p) * (1 / n_a + 1 / n_b))
    z_stat = difference / se_pooled if se_pooled else None
    p_value = math.erfc(abs(z_stat) / math.sqrt(2)) if z_stat is not None else None

    se_unpooled = math.sqrt(p_a * (1 - p_a) / n_a + p_b * (1 - p_b) / n_b)
    z_crit = -_STANDARD_NORMAL.inv_cdf((1 - confidence) / 2)
    return ProportionComparison(
        proportion_a=p_a,
        proportion_b=p_b,
        difference=difference,
        cohens_h=cohens_h(p_a, p_b),
        ci_low=max(-1.0, difference - z_crit * se_unpooled) if se_unpooled else None,
        ci_high=min(1.0, difference + z_crit * se_unpooled) if se_unpooled else None,
        z_stat=z_stat,
        p_value=p_value,
        alpha=alpha,
        bonferroni_alpha=bonferroni_alpha,
        significant_at_alpha=p_value is not None and p_value < alpha,
        significant_after_bonferroni=p_value is not None and p_value < bonferroni_alpha,
        n_a=n_a,
        n_b=n_b,
        insufficient_data=not se_pooled,
        insufficient_reason=None
        if se_pooled
        else InsufficientReason.ZERO_STANDARD_ERROR,
        small_n=(n_a < small_n_threshold or n_b < small_n_threshold),
        interval_unavailable_reason=(
            None if se_unpooled else InsufficientReason.ZERO_STANDARD_ERROR
        ),
    )


def paired_commit_comparison(
    observations_a: Mapping[CommitKey, bool],
    observations_b: Mapping[CommitKey, bool],
    *,
    alpha: float = DEFAULT_ALPHA,
    comparison_family_size: int = 1,
    small_n_threshold: int = SMALL_N_THRESHOLD,
) -> PairedCommitComparison:
    """Compare two binary observations of the same repository-qualified commits.

    With ``b`` and ``c`` discordant commits, the exact two-sided p-value is
    ``min(1, 2 * P(X <= min(b, c)))`` for ``X ~ Binomial(b + c, 1/2)``. One
    observation per commit is the only accepted input, so repeated calls cannot
    add pairs.
    """
    _validate_open_unit(alpha, "alpha")
    _validate_positive_int(comparison_family_size, "comparison_family_size")
    _validate_positive_int(small_n_threshold, "small_n_threshold")
    for mapping in (observations_a, observations_b):
        for key, verdict in mapping.items():
            if not isinstance(key, CommitKey):
                raise ValueError("observations must be keyed by CommitKey")
            if type(verdict) is not bool:
                raise ValueError("observation verdicts must be bool")
    bonferroni_alpha = alpha / comparison_family_size
    matched = observations_a.keys() & observations_b.keys()
    n = len(matched)
    both = sum(observations_a[key] and observations_b[key] for key in matched)
    a_only = sum(observations_a[key] and not observations_b[key] for key in matched)
    b_only = sum(observations_b[key] and not observations_a[key] for key in matched)

    reason: PairedInsufficientReason | None = None
    p_value = None
    if not n:
        reason = InsufficientReason.NO_SHARED_COMMITS
    elif not a_only + b_only:
        reason = InsufficientReason.NO_DISCORDANT_PAIRS
    else:
        p_value = _exact_mcnemar_p(a_only, b_only)
    return PairedCommitComparison(
        grain=CIGrain.COMMIT,
        matched_commits=n,
        excluded_a_only=len(observations_a) - n,
        excluded_b_only=len(observations_b) - n,
        successes_both=both,
        successes_a_only=a_only,
        successes_b_only=b_only,
        successes_neither=n - both - a_only - b_only,
        proportion_a=(both + a_only) / n if n else None,
        proportion_b=(both + b_only) / n if n else None,
        difference=(a_only - b_only) / n if n else None,
        p_value=p_value,
        alpha=alpha,
        bonferroni_alpha=bonferroni_alpha,
        significant_at_alpha=p_value is not None and p_value < alpha,
        significant_after_bonferroni=p_value is not None and p_value < bonferroni_alpha,
        small_n=n < small_n_threshold,
        insufficient_data=reason is not None,
        insufficient_reason=reason,
    )


def _exact_mcnemar_p(b: int, c: int) -> float:
    if b == c:
        return 1.0
    discordant = b + c
    # Exact integers: 2**discordant overflows a float at large counts.
    term = tail = 1
    for k in range(1, min(b, c) + 1):
        term = term * (discordant - k + 1) // k
        tail += term
    return min(1.0, 2 * tail / 2**discordant)


def _commit_overlap(
    commits_a: Mapping[CommitKey, object], commits_b: Mapping[CommitKey, object]
) -> CommitOverlap:
    return CommitOverlap(
        commits_a=len(commits_a),
        commits_b=len(commits_b),
        shared_commits=len(commits_a.keys() & commits_b.keys()),
    )


def _decline(
    comparison: ProportionComparison, reason: ProportionInsufficientReason | None
) -> ProportionComparison:
    """Withhold inference and keep the measured population."""
    if reason is None or comparison.insufficient_reason is InsufficientReason.NO_TRIALS:
        return comparison
    return replace(
        comparison,
        ci_low=None,
        ci_high=None,
        z_stat=None,
        p_value=None,
        significant_at_alpha=False,
        significant_after_bonferroni=False,
        insufficient_data=True,
        insufficient_reason=reason,
        interval_unavailable_reason=reason,
    )


def _attribution_dependence(
    evidence_a: ModelCommitEvidence,
    evidence_b: ModelCommitEvidence,
    overlap: CommitOverlap,
) -> ProportionInsufficientReason | None:
    """Name the first commit relationship that makes calls dependent."""
    if evidence_a.unresolved_call_ids or evidence_b.unresolved_call_ids:
        return InsufficientReason.COMMIT_IDENTITY_UNRESOLVED
    if overlap.shared_commits:
        return InsufficientReason.SHARED_COMMITS
    if evidence_a.repeated_commit_calls or evidence_b.repeated_commit_calls:
        return InsufficientReason.REPEATED_COMMIT_CALLS
    return None


def comparison_model_names(model_a: str, model_b: str) -> tuple[str, str]:
    """Use the same grouping keys as captured Inference calls."""
    try:
        a = _MODEL_NAME.validate_python(model_a)
        b = _MODEL_NAME.validate_python(model_b)
    except ValidationError:
        raise ValueError("comparison requires valid model names") from None
    if a == b:
        raise ValueError("comparison requires two different model names")
    return a, b


def compare_report_models(
    result: ModelOutcomeReportResult,
    model_a: str,
    model_b: str,
    since_days: int | None,
) -> ModelComparison:
    """Compare two models from a complete report.

    An absent model has no trials. A populated row without its commit
    evidence cannot establish independence and raises ValueError.
    """
    model_a, model_b = comparison_model_names(model_a, model_b)

    def arm(name: str) -> tuple[ModelOutcomeReport, ModelCommitEvidence]:
        row = row_for_model(result.rows, name, since_days)
        evidence = result.commit_evidence.get(name)
        if evidence is None:
            if row.completions:
                raise ValueError("model report is missing commit evidence")
            evidence = ModelCommitEvidence()
        return row, evidence

    row_a, evidence_a = arm(model_a)
    row_b, evidence_b = arm(model_b)
    return compare_models(row_a, row_b, evidence_a, evidence_b)


def compare_models(
    report_a: ModelOutcomeReport,
    report_b: ModelOutcomeReport,
    evidence_a: ModelCommitEvidence,
    evidence_b: ModelCommitEvidence,
    *,
    confidence: float = 0.95,
    alpha: float = DEFAULT_ALPHA,
    comparison_family_size: int = COMPARE_TEST_FAMILY_SIZE,
) -> ModelComparison:
    """Compare two model report rows on CI pass rate and Attribution rate."""
    _validate_open_unit(alpha, "alpha")
    _validate_open_unit(confidence, "confidence")
    _validate_positive_int(comparison_family_size, "comparison_family_size")
    model_a, model_b = comparison_model_names(report_a.model, report_b.model)
    evidence_a.validate_for(report_a)
    evidence_b.validate_for(report_b)
    attributed_commits = _commit_overlap(
        evidence_a.attributed_calls_by_commit, evidence_b.attributed_calls_by_commit
    )
    ci_commits = _commit_overlap(
        evidence_a.ci_passed_by_commit, evidence_b.ci_passed_by_commit
    )
    return ModelComparison(
        model_a=model_a,
        model_b=model_b,
        alpha=alpha,
        bonferroni_alpha=alpha / comparison_family_size,
        comparison_family_size=comparison_family_size,
        attributed_commits=attributed_commits,
        ci_commits=ci_commits,
        ci_pass_rate=_decline(
            two_proportion_z_test(
                report_a.ci_passed,
                report_a.ci_linked,
                report_b.ci_passed,
                report_b.ci_linked,
                confidence=confidence,
                alpha=alpha,
                comparison_family_size=comparison_family_size,
            ),
            InsufficientReason.SHARED_COMMITS if ci_commits.shared_commits else None,
        ),
        ci_pass_rate_paired=paired_commit_comparison(
            evidence_a.ci_passed_by_commit,
            evidence_b.ci_passed_by_commit,
            alpha=alpha,
            comparison_family_size=comparison_family_size,
        ),
        attribution_rate=_decline(
            two_proportion_z_test(
                report_a.attributed_inference_calls,
                report_a.completions,
                report_b.attributed_inference_calls,
                report_b.completions,
                confidence=confidence,
                alpha=alpha,
                comparison_family_size=comparison_family_size,
            ),
            _attribution_dependence(evidence_a, evidence_b, attributed_commits),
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
    _validate_open_unit(confidence, "confidence")
    _validate_positive_int(small_n_threshold, "small_n_threshold")
    _validate_positive_int(bootstrap_iterations, "bootstrap_iterations", minimum=2)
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
            insufficient_reason=InsufficientReason.FEWER_THAN_TWO_VALUES,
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
