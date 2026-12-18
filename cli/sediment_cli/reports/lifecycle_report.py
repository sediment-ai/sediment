# SPDX-License-Identifier: AGPL-3.0-or-later

from sediment_derive import MirrorManager
from sediment_export.accepted_work_lifecycle import (
    generate_accepted_work_lifecycle_report,
    lifecycle_report_payload,
)

from .._commands import entrypoint
from ._common import Payload, Source, report


@report("lifecycle", json_only=True)
def command(source: Source, mirrors: MirrorManager) -> Payload:
    """Report accepted-work progression and operational evidence."""
    with source as (store, org):
        report = generate_accepted_work_lifecycle_report(store, mirrors, org)
        try:
            return lifecycle_report_payload(report)
        except (TypeError, ValueError):
            raise ValueError("invalid lifecycle report") from None


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
