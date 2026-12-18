# SPDX-License-Identifier: AGPL-3.0-or-later

from dataclasses import asdict

import click
from sediment_derive import AbandonmentPolicy, MirrorManager, derive_abandonment

from .._commands import entrypoint
from ._common import Payload, Source, report


@click.option(
    "--grace-horizon-days",
    default=AbandonmentPolicy().grace_horizon_days,
    show_default=True,
    help="legacy horizon for policy compatibility; missing observations remain unknown",
)
@report("abandonment")
def command(source: Source, mirrors: MirrorManager, grace_horizon_days: int) -> Payload:
    """Accepted Session status from captured Session-to-commit observations."""
    policy = AbandonmentPolicy(grace_horizon_days=grace_horizon_days)

    with source as (store, org):
        result = derive_abandonment(store, mirrors, org, policy)
        return {
            "org_id": org,
            "grace_horizon_days": policy.grace_horizon_days,
            "policy_version": policy.policy_version,
            "as_of": result.as_of.isoformat() if result.as_of else None,
            "abandoned_sessions": [asdict(s) for s in result.sessions],
            "accepted_session_outcomes": [asdict(item) for item in result.outcomes],
            "skipped": dict(sorted(result.skipped.items())),
        }


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
