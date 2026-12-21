# SPDX-License-Identifier: AGPL-3.0-or-later
"""Check the performance gate independently of k6 and host jitter."""

from copy import deepcopy

import pytest

from gate import compare


def trial(p99):
    row = dict(rate_rps=1, reqs=15, p50_ms=1, p95_ms=2, p99_ms=p99, err_rate=0, s503=0)
    return dict(
        endpoints={"evidence": row}, all_together=row.copy(), dropped_iterations=0
    )


def test_only_the_observed_gap_is_allowed():
    control = [trial(10), trial(11)]
    compare(control, [trial(12), trial(11)], control[0])
    for runs in ([trial(12.01), trial(10)], [trial(9), trial(12.01)]):
        with pytest.raises(ValueError, match="evidence"):
            compare(control, runs, control[0])


def test_minimum_jitter_floor_absorbs_tight_control_noise():
    # Sub-millisecond control gaps still keep a 1 ms floor on fast routes
    # and a 5% floor on slower routes without hiding genuine regressions.
    fast_control = [trial(7.60), trial(7.65)]
    compare(fast_control, [trial(8.60), trial(7.70)], fast_control[0])
    with pytest.raises(ValueError, match="evidence"):
        compare(fast_control, [trial(8.70), trial(7.70)], fast_control[0])

    slow_control = [trial(50.0), trial(50.1)]
    compare(slow_control, [trial(52.5), trial(50.0)], slow_control[0])
    with pytest.raises(ValueError, match="evidence"):
        compare(slow_control, [trial(52.7), trial(50.0)], slow_control[0])


@pytest.mark.parametrize(
    "metric,value",
    [
        ("reqs", 0),
        ("reqs", 7),
        ("p99_ms", float("nan")),
        ("p99_ms", 0),
        ("rate_rps", 2),
        ("err_rate", 0.001),
        ("s503", 1),
        ("p99_ms", 20),
    ],
)
@pytest.mark.parametrize("mixed", [False, True])
def test_bad_sample_fails(metric, value, mixed):
    good = trial(10)
    bad = deepcopy(good)
    row = bad["all_together"] if mixed else bad["endpoints"]["evidence"]
    row[metric] = value
    with pytest.raises(ValueError):
        compare([good, good], [good, bad], good)


def test_incomplete_runs_fail():
    good = trial(10)
    for bad in (dict(good, endpoints={}), dict(good, dropped_iterations=1)):
        with pytest.raises(ValueError):
            compare([good, good], [bad, good], good)


def test_only_known_release_differences_are_accepted():
    from verify_pair import check_control

    original = {"status": 200, "body": {"version": "0.8.0", "authority": "operator"}}
    current = deepcopy(original)
    current["body"]["version"] = "1.2.0"
    check_control("v1_me:primary__primary", original, current)
    assert original["body"]["version"] == "0.8.0"
    current["body"]["authority"] = "ingest"
    with pytest.raises(ValueError):
        check_control("v1_me:primary__primary", original, current)


def test_policy_change_does_not_hide_report_differences():
    from verify_pair import check_control

    old = {
        "body": {
            "report": {
                "signal_funnel": [],
                "stratification": [],
                "rows": [{"provenance": {"policy_version": "4"}, "count": 17}],
            }
        }
    }
    live = {
        "body": {
            "report": {"rows": [{"provenance": {"policy_version": "5"}, "count": 17}]}
        }
    }
    cid = "reports_model_outcomes:window_0__primary"
    check_control(cid, old, live)
    live["body"]["report"]["rows"][0]["count"] = 18
    with pytest.raises(ValueError):
        check_control(cid, old, live)


def test_report_rounding_is_exact_for_the_host():
    from statistics import NormalDist

    from contract_lock import load_contract_snapshot
    from verify_pair import PERF, check_control, zero_success_interval

    cid = "reports_model_outcomes:window_0__primary"
    frozen = load_contract_snapshot(PERF / "contract_snapshot.json.gz")[cid]["response"]
    live = deepcopy(frozen)
    report = live["body"]["report"]
    del report["signal_funnel"], report["stratification"]
    for row in report["rows"]:
        row["provenance"]["policy_version"] = "5"
        row["attribution_rate_ci"] = zero_success_interval(
            row["completions"], NormalDist().inv_cdf(0.975)
        )
    check_control(cid, frozen, live)
    report["rows"][0]["attribution_rate_ci"][0] += 1e-20
    with pytest.raises(ValueError, match="attribution_rate_ci"):
        check_control(cid, frozen, live)
