# SPDX-License-Identifier: AGPL-3.0-or-later
"""Binomial proportion interval and sample-size helpers for derivations and reports."""

from __future__ import annotations

import math
from math import sqrt
from statistics import NormalDist

_STANDARD_NORMAL = NormalDist()


def _is_real_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_open_unit_float(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0.0 < value < 1.0
    )


def wilson_score_interval(
    successes: int, trials: int, *, confidence: float = 0.95
) -> tuple[float, float] | None:
    """Return a Wilson score interval for a binomial proportion.

    Formula (Wilson, 1927): with ``p = successes / trials`` and
    ``z = -NormalDist().inv_cdf((1 - confidence) / 2)``,
    ``center = (p + z^2 / (2n)) / (1 + z^2 / n)`` and
    ``half_width = z * sqrt((p(1-p) + z^2 / (4n)) / n) / (1 + z^2 / n)``.
    The interval is ``center +/- half_width``, clipped to ``[0.0, 1.0]`` for
    floating-point guardrails. Returns ``None`` for zero trials: no data is not
    a measured zero, which has a positive denominator and a real interval.
    """
    if not _is_real_int(trials) or trials < 0:
        raise ValueError("trials must be non-negative")
    if not _is_real_int(successes) or successes < 0 or successes > trials:
        raise ValueError("successes must be between 0 and trials")
    if not _is_open_unit_float(confidence):
        raise ValueError("confidence must be between 0.0 and 1.0")
    if trials == 0:
        return None

    proportion = successes / trials
    z = -_STANDARD_NORMAL.inv_cdf((1 - confidence) / 2)
    z_squared = z * z
    denominator = 1 + z_squared / trials
    center = (proportion + z_squared / (2 * trials)) / denominator
    half_width = (
        z
        * sqrt((proportion * (1 - proportion) + z_squared / (4 * trials)) / trials)
        / denominator
    )
    return (max(0.0, center - half_width), min(1.0, center + half_width))


def required_labelled_examples_for_proportion_margin(
    assumed_rate: float,
    target_margin: float,
    *,
    confidence: float = 0.95,
) -> int:
    """Plan sample size for a target CI half-width around one proportion.

    Uses the Wald sample-size planning relationship
    ``n = z^2 * p * (1-p) / margin^2``, where ``z`` is the two-tailed critical
    value for ``confidence`` (``-NormalDist().inv_cdf((1 - confidence) / 2)``,
    matching ``NormalDist().inv_cdf(0.975)`` at the 95% default).
    ``target_margin`` is in raw proportion points, so ``0.1`` means a
    ten-percentage-point half-width.
    """
    if (
        isinstance(assumed_rate, bool)
        or not isinstance(assumed_rate, (int, float))
        or not 0 <= assumed_rate <= 1
    ):
        raise ValueError("assumed_rate must be between 0 and 1")
    if (
        isinstance(target_margin, bool)
        or not isinstance(target_margin, (int, float))
        or not math.isfinite(target_margin)
        or target_margin <= 0
    ):
        raise ValueError("target_margin must be positive")
    if not _is_open_unit_float(confidence):
        raise ValueError("confidence must be between 0.0 and 1.0")

    z_crit = -_STANDARD_NORMAL.inv_cdf((1 - confidence) / 2)
    n = z_crit**2 * assumed_rate * (1 - assumed_rate)
    return math.ceil(n / target_margin**2)


MIN_DRIFT_CASES = required_labelled_examples_for_proportion_margin(0.5, 0.1)
