# SPDX-License-Identifier: AGPL-3.0-or-later
"""Attribution-share metric and decline-alert operator report.

sediment report attribution-share --org acme-corp --target-margin 0.1
sediment report attribution-share --org acme-corp --target-margin 0.1 --json
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime

import click
from sediment_derive import derive_attribution_share, read_repository_context
from sediment_derive.attribution_share import (
    AttributionSharePolicy,
    attribution_share_baseline,
    check_attribution_share_alerts,
)
from sediment_derive.stats import required_labelled_examples_for_proportion_margin
from sediment_export.outcome_report import (
    attribution_share_alert_payload,
    attribution_share_row_payload,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report

_WORST_CASE_ASSUMED_RATE = 0.5


def _validate(args):
    min_cases = required_labelled_examples_for_proportion_margin(
        _WORST_CASE_ASSUMED_RATE, args.target_margin
    )
    args.policy = AttributionSharePolicy(
        window_days=args.window_days,
        baseline_window_days=args.baseline_window_days,
        min_cases_for_decline_verdict=min_cases,
    )


@operator_command(
    "attribution-share",
    help="Report notes-attribution share per repo and flag a material decline against a trailing baseline window.",
)
@click.option(
    "--target-margin",
    required=True,
    type=float,
    help="target CI half-width in raw proportion points for the decline verdict's min-cases gate, e.g. 0.1 for +/-10pp (worst-case p=0.5 planner)",
)
@click.option(
    "--window-days",
    default=7,
    type=int,
    help="current window width in days (default: 7)",
)
@click.option(
    "--baseline-window-days",
    default=28,
    type=int,
    help="trailing baseline window width in days (default: 28)",
)
@run_report(validate=_validate)
def command(store, mirrors, org_id, args):
    policy = args.policy
    min_cases = policy.min_cases_for_decline_verdict
    with store.read_snapshot() as snapshot:
        context = read_repository_context(snapshot, org_id, as_of=datetime.now(UTC))
        current = derive_attribution_share(
            snapshot,
            mirrors,
            org_id,
            policy,
            repository_context=context,
            as_of=context.as_of,
        )
        baseline = attribution_share_baseline(
            snapshot, mirrors, org_id, policy, current, repository_context=context
        )
        alerts = check_attribution_share_alerts(current, baseline, policy)

    return Report(
        {
            "min_cases_for_decline_verdict": min_cases,
            "current": [attribution_share_row_payload(row) for row in current],
            "baseline": [attribution_share_row_payload(row) for row in baseline],
            "alerts": [attribution_share_alert_payload(alert) for alert in alerts],
        },
    )


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
