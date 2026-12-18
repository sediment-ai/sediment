# SPDX-License-Identifier: AGPL-3.0-or-later

from dataclasses import asdict

from sediment_derive import MirrorManager
from sediment_export.merge_retention_report import (
    generate_merge_retention_report_result,
    merge_retention_to_export_rows,
)

from .._commands import entrypoint
from ._common import Payload, Source, WithRows, report, rows_out


@rows_out(
    help="write canonical merge-retention rows to FILE as JSONL",
)
@report("merge-retention")
def command(
    source: Source, mirrors: MirrorManager, rows_out: str | None
) -> Payload | WithRows:
    """Measure attributed file changes at pull request merge boundaries."""
    with source as (store, org):
        result = generate_merge_retention_report_result(store, mirrors, org)
        payload = asdict(result.report)
        if rows_out:
            return WithRows(
                payload,
                rows_out,
                merge_retention_to_export_rows(result.rows),
                "merge-retention",
            )
        return payload


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
