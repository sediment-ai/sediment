# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recovery-pair yield report: failed CI runs, emitted pairs, skips.

sediment report recovery-yield --org acme-corp
sediment report recovery-yield --org acme-corp --json
"""

from __future__ import annotations

import sys
from dataclasses import asdict

from sediment_export.outcome_report import (
    RecoveryYieldReport,
    generate_recovery_yield_report,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


def _row_dict(row: RecoveryYieldReport) -> dict[str, object]:
    return {
        "total_failed_ci_runs": row.total_failed_ci_runs,
        "recovery_pairs": row.recovery_pairs,
        "recovery_yield_rate": row.recovery_yield_rate,
        "skipped": dict(row.skipped),
        "diff_size_distribution": asdict(row.diff_size_distribution),
    }


@operator_command(
    "recovery-yield",
    help="Recovery-pair yield report: failed CI runs, emitted pairs, skips.",
)
@run_report()
def command(store, mirrors, org_id, args):
    return Report(_row_dict(generate_recovery_yield_report(store, mirrors, org_id)))


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
