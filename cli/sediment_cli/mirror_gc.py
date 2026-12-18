# SPDX-License-Identifier: AGPL-3.0-or-later
"""Preview or reclaim stale Git mirrors."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime

import click
from sediment_core import normalize_org_id, one_shot_fact_store
from sediment_derive import MirrorManager
from sediment_derive.gc import GCAction, MirrorGCPolicy, MirrorGCResult, gc_mirrors

from . import ui
from ._commands import entrypoint, flag, operator_command
from .reports._common import storage_options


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


def _print_table(
    results: list[MirrorGCResult], *, dry_run: bool, org: str, retention_days: int
) -> None:
    mode = "dry-run (no deletions)" if dry_run else "applied"
    header = f"mode: {mode}  org: {org}  retention: {retention_days} days"
    print(ui.style(header, "sandstone" if dry_run else "phosphor", "bold"))
    if not results:
        print(ui.style("no mirrored repos found", "dim"))
        return
    eligible = sum(result.action == GCAction.REMOVED for result in results)
    label = "would remove" if dry_run else "removed"
    print(f"{label}: {ui.number(eligible)}  kept: {ui.number(len(results) - eligible)}")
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
        action = label if result.action == GCAction.REMOVED else result.action.value
        print(
            f"{ui.printable_text(repository)}\t{action}{detail}\tlast_push={last_push}"
        )
    if dry_run and eligible:
        ui.note(
            "Review the list before adding --apply. A new run checks eligibility again."
        )


@operator_command(
    "mirror-gc",
    help="Preview Git Mirrors eligible for deletion using visible Push history. Check for recent quarantined Pushes before applying. --apply removes files from disk.",
    epilog="sediment mirror-gc --org acme --retention-days 90",
)
@click.option(
    "--retention-days",
    default=MirrorGCPolicy().retention_days,
    show_default=True,
    help="Days without Push activity before removal.",
)
@flag("--apply", help="actually delete eligible mirrors (default: dry-run, print only)")
@storage_options
def command(
    org: str,
    database_url: str | None,
    mirror_path: str,
    retention_days: int,
    apply: bool,
    as_json: bool,
) -> int:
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
        if not as_json:
            ui.note(
                f"{'Removing' if apply else 'Previewing'} eligible Mirrors for org {org_id} with {retention_days} days of retention in {mirror_path}"
            )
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
        _print_table(
            results, dry_run=dry_run, org=org_id, retention_days=retention_days
        )
    return 0


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
