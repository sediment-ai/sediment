# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compute report: Session completion time by final Compute allocation.

sediment report compute --org acme-corp
sediment report compute --org acme-corp --since-days 30
sediment report compute --org acme-corp --json
sediment report compute --org acme-corp --rows-out sessions.jsonl
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime

import click
from sediment_export.compute_report import (
    compute_report_to_json,
    compute_timings_to_export_rows,
    generate_compute_report_result,
)
from sediment_export.operational_scope import OperationalReportScope

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


def _validate(args):
    if args.since_days is not None and args.since_days <= 0:
        raise ValueError("--since-days must be a positive integer")


@operator_command(
    "compute", help="Compare Session completion time across final Compute allocations."
)
@click.option(
    "--since-days",
    type=int,
    help="window Compute allocations (and their Session timings) to the last N days by capture time; default: all history",
)
@click.option(
    "--rows-out",
    metavar="FILE",
    help="write one Session compute timing per line to FILE as JSONL",
)
@run_report(validate=_validate, mirror=False)
def command(store, mirrors, org_id, args):
    scope = (
        OperationalReportScope.trailing_days(args.since_days, as_of=datetime.now(UTC))
        if args.since_days is not None
        else None
    )
    result = generate_compute_report_result(store, org_id, scope=scope)
    return Report(
        compute_report_to_json(result.report),
        compute_timings_to_export_rows(result.timings) if args.rows_out else (),
        "compute timing",
    )


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
