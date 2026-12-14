# SPDX-License-Identifier: AGPL-3.0-or-later
"""Accepted Session status from captured Session-to-commit observations.

Missing observations remain unknown and count under session_commit_unobserved.
Legacy horizon and mirror options remain accepted for command compatibility.
"""

from __future__ import annotations

import sys
from dataclasses import asdict

import click
from sediment_derive import (
    AbandonmentPolicy,
    derive_abandonment,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


def _validate(args):
    args.policy = AbandonmentPolicy(grace_horizon_days=args.grace_horizon_days)


@operator_command(
    "abandonment",
    help="Accepted Session status from captured Session-to-commit observations.",
)
@click.option(
    "--grace-horizon-days",
    default=AbandonmentPolicy().grace_horizon_days,
    show_default=True,
    type=int,
    help="legacy horizon for policy compatibility; missing observations remain unknown",
)
@run_report(validate=_validate)
def command(store, mirrors, org_id, args):
    policy = args.policy
    result = derive_abandonment(store, mirrors, org_id, policy)
    return Report(
        {
            "org_id": org_id,
            "grace_horizon_days": policy.grace_horizon_days,
            "policy_version": policy.policy_version,
            "as_of": result.as_of.isoformat() if result.as_of else None,
            "abandoned_sessions": [asdict(s) for s in result.sessions],
            "accepted_session_outcomes": [asdict(item) for item in result.outcomes],
            "skipped": dict(sorted(result.skipped.items())),
        },
    )


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
