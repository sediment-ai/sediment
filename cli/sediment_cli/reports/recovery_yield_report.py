# SPDX-License-Identifier: AGPL-3.0-or-later

from dataclasses import asdict

from sediment_derive import MirrorManager
from sediment_export.recovery import generate_recovery_yield_report

from .._commands import entrypoint
from ._common import Payload, Source, report


@report("recovery-yield")
def command(source: Source, mirrors: MirrorManager) -> Payload:
    """Recovery-pair yield report: failed CI runs, emitted pairs, skips."""
    with source as (store, org):
        row = generate_recovery_yield_report(store, mirrors, org)
        return {**asdict(row), "skipped": dict(row.skipped)}


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
