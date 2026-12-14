# SPDX-License-Identifier: AGPL-3.0-or-later
"""JSON-only accepted-work lifecycle report."""

from __future__ import annotations

import sys

from sediment_export.accepted_work_lifecycle import (
    generate_accepted_work_lifecycle_report,
    lifecycle_report_payload,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


@operator_command(
    "lifecycle", help="Report accepted-work progression and operational evidence."
)
@run_report(json_only=True)
def command(store, mirrors, org_id, args):
    report = generate_accepted_work_lifecycle_report(store, mirrors, org_id)
    try:
        return Report(lifecycle_report_payload(report))
    except (TypeError, ValueError):
        raise ValueError("invalid lifecycle report") from None


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
