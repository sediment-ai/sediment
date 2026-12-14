# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pull request merge-retention diagnostic report.

sediment report merge-retention --org acme-corp
sediment report merge-retention --org acme-corp --json
sediment report merge-retention --org acme-corp --rows-out review.jsonl
"""

from __future__ import annotations

import sys
from dataclasses import asdict

import click
from sediment_export.merge_retention_report import (
    generate_merge_retention_report_result,
    merge_retention_to_export_rows,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


@operator_command(
    "merge-retention",
    help="Measure attributed file changes at pull request merge boundaries.",
)
@click.option(
    "--rows-out",
    metavar="FILE",
    help="write canonical merge-retention rows to FILE as JSONL",
)
@run_report()
def command(store, mirrors, org_id, args):
    result = generate_merge_retention_report_result(store, mirrors, org_id)
    return Report(
        asdict(result.report),
        merge_retention_to_export_rows(result.rows) if args.rows_out else (),
        "merge-retention",
    )


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
