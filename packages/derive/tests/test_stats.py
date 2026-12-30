# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unit tests for sediment_derive.stats."""

from __future__ import annotations

import pytest

from sediment_derive.stats import (
    MIN_DRIFT_CASES,
    required_labelled_examples_for_proportion_margin,
    wilson_score_interval,
)


def test_wilson_score_interval_reference_and_edges() -> None:
    low, high = wilson_score_interval(8, 10)
    assert low == pytest.approx(0.490162, abs=1e-5)
    assert high == pytest.approx(0.943318, abs=1e-5)
    low_full, high_full = wilson_score_interval(3, 3)
    assert 0.0 < low_full < 1.0
    assert high_full == pytest.approx(1.0)
    low_90, high_90 = wilson_score_interval(8, 10, confidence=0.90)
    low_99, high_99 = wilson_score_interval(8, 10, confidence=0.99)
    assert low_99 < low < low_90 < high_90 < high < high_99
    low_extreme, high_extreme = wilson_score_interval(5, 10, confidence=1.0 - 1e-16)
    assert 0.0 < low_extreme < 0.5 < high_extreme < 1.0


def test_wilson_score_interval_has_no_estimate_without_trials() -> None:
    assert wilson_score_interval(0, 0) is None


@pytest.mark.parametrize(
    ("successes", "trials", "low", "high"),
    [
        # scipy 1.18.1: binomtest(k, n).proportion_ci(method="wilson").
        (0, 1, 0.0, 0.7934506856227626),
        (0, 10, 0.0, 0.27753279986288926),
        (1, 1, 0.20654931437723745, 1.0),
        (10, 10, 0.7224672001371109, 1.0),
        (1, 3, 0.06149194472039626, 0.7923403991979523),
    ],
)
def test_wilson_score_interval_matches_scipy_at_boundaries_and_small_samples(
    successes: int, trials: int, low: float, high: float
) -> None:
    assert wilson_score_interval(successes, trials) == pytest.approx(
        (low, high), abs=1e-12
    )


def test_wilson_score_interval_validates_inputs() -> None:
    with pytest.raises(ValueError, match="successes"):
        wilson_score_interval(1, 0)
    with pytest.raises(ValueError, match="confidence"):
        wilson_score_interval(0, 0, confidence=0.0)
    with pytest.raises(ValueError, match="trials"):
        wilson_score_interval(0, -1)
    with pytest.raises(ValueError, match="successes"):
        wilson_score_interval(-1, 5)
    with pytest.raises(ValueError, match="successes"):
        wilson_score_interval(2, 1)
    with pytest.raises(ValueError, match="confidence"):
        wilson_score_interval(1, 2, confidence=1.0)
    for bad in (float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="trials"):
            wilson_score_interval(0, bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="successes"):
            wilson_score_interval(bad, 5)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="confidence"):
            wilson_score_interval(1, 2, confidence=bad)  # type: ignore[arg-type]


def test_required_labelled_examples_and_min_drift_cases() -> None:
    assert MIN_DRIFT_CASES == 97
    assert required_labelled_examples_for_proportion_margin(0.5, 0.1) == 97
    assert required_labelled_examples_for_proportion_margin(0.8, 0.1) == 62
    assert (
        required_labelled_examples_for_proportion_margin(
            0.5, 0.1, confidence=1.0 - 1e-16
        )
        > 1_000
    )
    with pytest.raises(ValueError, match="assumed_rate"):
        required_labelled_examples_for_proportion_margin(1.5, 0.1)
    with pytest.raises(ValueError, match="assumed_rate"):
        required_labelled_examples_for_proportion_margin(float("nan"), 0.1)
    with pytest.raises(ValueError, match="target_margin"):
        required_labelled_examples_for_proportion_margin(0.5, 0.0)
    with pytest.raises(ValueError, match="target_margin"):
        required_labelled_examples_for_proportion_margin(0.5, float("inf"))
    with pytest.raises(ValueError, match="target_margin"):
        required_labelled_examples_for_proportion_margin(0.5, float("nan"))
    with pytest.raises(ValueError, match="confidence"):
        required_labelled_examples_for_proportion_margin(0.5, 0.1, confidence=0.0)
