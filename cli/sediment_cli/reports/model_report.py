# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-model outcome report — attribution, CI, and acceptance by model.

sediment report model --org acme-corp
sediment report model --org acme-corp --since-days 30
sediment report model --org acme-corp --json
sediment report model --org acme-corp --compare model-a model-b
"""

from __future__ import annotations

import sys
from dataclasses import asdict
from datetime import UTC, datetime

import click
from sediment_core import INFERENCE_REPORT_ROW_LIMIT
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    CIGrain,
    OutcomeReportPolicy,
    base_model_report_payload,
    generate_model_report_result,
    generate_operational_model_report,
    row_for_model,
)
from sediment_export.significance import compare_models

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


def _validate(args):
    if args.since_days is not None and args.since_days <= 0:
        raise ValueError("--since-days must be a positive integer")
    if args.compare and args.compare[0] == args.compare[1]:
        raise ValueError("--compare requires two different model names")


@operator_command(
    "model", help="Per-model outcome report — attribution, CI, and acceptance by model."
)
@click.option(
    "--since-days",
    type=int,
    help=f"window inference calls (and their attributed completions) to the last N days by capture time; default: history through the report time, at most {INFERENCE_REPORT_ROW_LIMIT:,} calls",
)
@click.option(
    "--ci-grain",
    default=CIGrain.COMMIT.value,
    type=click.Choice([g.value for g in CIGrain]),
    help="unit of analysis for ci_linked/ci_passed: 'commit' (default, correct) dedups a commit's file-grained attributed completions to one trial before counting; 'attributed_completion' is the legacy per-attributed-completion count, kept only as an escape hatch for explicit comparison — it inflates sample size and is not recommended for inference",
)
@click.option(
    "--compare",
    nargs=2,
    metavar="MODEL_A MODEL_B",
    help="two-proportion z-test of MODEL_A vs MODEL_B on CI pass rate and attribution rate, over the same --org/--since-days window; a model with no data in this window compares as insufficient data, not an error",
)
@run_report(validate=_validate)
def command(store, mirrors, org_id, args):
    report_policy = OutcomeReportPolicy(ci_grain=CIGrain(args.ci_grain))
    now = datetime.now(UTC)
    if args.since_days is not None:
        result = generate_operational_model_report(
            store,
            mirrors,
            org_id,
            OperationalReportScope.trailing_days(args.since_days, as_of=now),
            report_policy=report_policy,
        ).result
    else:
        result = generate_model_report_result(
            store,
            mirrors,
            org_id,
            report_policy=report_policy,
            now=now,
        )

    payload = base_model_report_payload(result)
    if args.compare:
        a, b = (
            row_for_model(result.rows, model, args.since_days) for model in args.compare
        )
        payload["comparison"] = asdict(compare_models(a, b))
    return Report(payload)


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
