# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mirror garbage collection operator CLI.

Thin stdout wrapper over ``sediment_derive.gc.gc_mirrors`` — the reusable
retention logic lives there; this script only reads args, supplies the one
legitimate wall-clock read (``now``), and prints. Dry-run by default: pass
``--apply`` to actually delete anything, since a removed mirror is not
undone by anything short of a fresh clone.

    sediment mirror-gc --org acme-corp
    sediment mirror-gc --org acme-corp --retention-days 30 --apply
    sediment mirror-gc --org acme-corp --json
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime

import click
from sediment_core import normalize_org_id, one_shot_fact_store
from sediment_derive import MirrorManager
from sediment_derive.gc import MirrorGCPolicy, MirrorGCResult, gc_mirrors

from ._commands import operator_command
from .reports._common import entrypoint, storage_options


def _result_dict(
    result: MirrorGCResult, *, dry_run: bool, policy: MirrorGCPolicy
) -> dict[str, object]:
    row = asdict(result)
    row["action"] = result.action.value
    if result.last_push_captured_at is not None:
        row["last_push_captured_at"] = result.last_push_captured_at.isoformat()
    # A dry run and an applied run both report action="removed" for an
    # eligible mirror -- without these, a --json consumer reading that
    # value from a dry run misreads it as actually deleted.
    row["dry_run"] = dry_run
    row["retention_days"] = policy.retention_days
    row["policy_version"] = policy.policy_version
    return row


def _print_table(results: list[MirrorGCResult], *, dry_run: bool) -> None:
    if not results:
        print("no mirrored repos found")
        return
    mode = "dry-run (pass --apply to delete)" if dry_run else "applied"
    print(f"mode: {mode}")
    for result in results:
        last_push = (
            result.last_push_captured_at.isoformat()
            if result.last_push_captured_at is not None
            else "never"
        )
        detail = f" ({result.skip_reason})" if result.skip_reason else ""
        repository = result.repo if result.repo is not None else "name absent"
        identity = result.repository_identity
        repository += f" [{identity.provider}:{identity.host}/{identity.repository_id}]"
        print(f"{repository}\t{result.action.value}{detail}\tlast_push={last_push}")


@operator_command(
    "mirror-gc", help="Reclaim bare mirrors for repos with no recent Push activity."
)
@click.option(
    "--retention-days",
    default=MirrorGCPolicy().retention_days,
    show_default=True,
    type=int,
    help="days of no Push before a mirror is eligible for removal",
)
@click.option(
    "--apply",
    is_flag=True,
    help="actually delete eligible mirrors (default: dry-run, print only)",
)
@storage_options()
def command(org, database_url, mirror_path, retention_days, apply, as_json) -> int:
    # Reject at the trust boundary, before FactStore or MirrorManager touch
    # anything: a zero/negative retention flips the cutoff into the future
    # and (with --apply) removes every mirror that has push history.
    if retention_days < 1:
        print(
            f"error: --retention-days must be >= 1, got {retention_days}",
            file=sys.stderr,
        )
        return 2

    try:
        org_id = normalize_org_id(org)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    policy = MirrorGCPolicy(retention_days=retention_days)
    dry_run = not apply
    with one_shot_fact_store(
        database_url, operation="garbage-collect mirrors"
    ) as store:
        results = gc_mirrors(
            store,
            MirrorManager(mirror_path),
            org_id,
            policy,
            now=datetime.now(UTC),
            dry_run=dry_run,
        )

    if as_json:
        rows = [_result_dict(r, dry_run=dry_run, policy=policy) for r in results]
        print(json.dumps(rows, indent=2))
    else:
        _print_table(results, dry_run=dry_run)
    return 0


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
