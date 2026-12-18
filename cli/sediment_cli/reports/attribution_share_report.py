# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import UTC, datetime

import click
from sediment_derive import (
    MirrorManager,
    derive_attribution_share,
    read_repository_context,
)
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

from .._commands import entrypoint
from ._common import Payload, Source, report

_WORST_CASE_ASSUMED_RATE = 0.5


@click.option(
    "--target-margin",
    required=True,
    type=float,
    help="CI half-width as a proportion, e.g. 0.1 for ±10 points.",
)
@click.option("--window-days", default=7, help="Current window in days (default 7).")
@click.option(
    "--baseline-window-days", default=28, help="Previous window in days (default 28)."
)
@report("attribution-share")
def command(
    source: Source,
    mirrors: MirrorManager,
    target_margin: float,
    window_days: int,
    baseline_window_days: int,
) -> Payload:
    """Report notes-attribution share per repo and flag a material decline against a trailing baseline window."""
    min_cases = required_labelled_examples_for_proportion_margin(
        _WORST_CASE_ASSUMED_RATE, target_margin
    )
    policy = AttributionSharePolicy(
        window_days=window_days,
        baseline_window_days=baseline_window_days,
        min_cases_for_decline_verdict=min_cases,
    )

    with source as (store, org), store.read_snapshot() as snapshot:
        context = read_repository_context(snapshot, org, as_of=datetime.now(UTC))
        current = derive_attribution_share(
            snapshot,
            mirrors,
            org,
            policy,
            repository_context=context,
            as_of=context.as_of,
        )
        baseline = attribution_share_baseline(
            snapshot, mirrors, org, policy, current, repository_context=context
        )
        alerts = check_attribution_share_alerts(current, baseline, policy)

        return {
            "min_cases_for_decline_verdict": min_cases,
            "current": [attribution_share_row_payload(row) for row in current],
            "baseline": [attribution_share_row_payload(row) for row in baseline],
            "alerts": [attribution_share_alert_payload(alert) for alert in alerts],
        }


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
