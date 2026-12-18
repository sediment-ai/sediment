# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import UTC, datetime

from sediment_export.compute_report import (
    compute_report_to_json,
    compute_timings_to_export_rows,
    generate_compute_report_result,
)
from sediment_export.operational_scope import OperationalReportScope

from .._commands import entrypoint
from ._common import Payload, Source, WithRows, report, rows_out, since_days


@since_days(
    help="window Compute allocations (and their Session timings) to the last N days by capture time; default: all history",
)
@rows_out(
    help="write one Session compute timing per line to FILE as JSONL",
)
@report("compute", mirror=False)
def command(
    source: Source, since_days: int | None, rows_out: str | None
) -> Payload | WithRows:
    """Compare Session completion time across final Compute allocations."""

    with source as (store, org):
        scope = (
            OperationalReportScope.trailing_days(since_days, as_of=datetime.now(UTC))
            if since_days is not None
            else None
        )
        result = generate_compute_report_result(store, org, scope=scope)
        payload = compute_report_to_json(result.report)
        if rows_out:
            return WithRows(
                payload,
                rows_out,
                compute_timings_to_export_rows(result.timings),
                "compute timing",
            )
        return payload


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
