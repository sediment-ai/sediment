# SPDX-License-Identifier: AGPL-3.0-or-later
"""Direct Fact store operations and training exports."""

from __future__ import annotations

import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Literal, get_args

import click
from pydantic import TypeAdapter, ValidationError
from sediment_core import (
    FactStore,
    FactTable,
    GatewayProvider,
    NonEmptyId,
    QuarantineRecord,
)
from sediment_derive import MirrorManager, derive_recovery_result
from sediment_derive.inference_call import inference_fact_id
from sediment_export import (
    DerivationPolicy,
    DerivationScope,
    DerivedBundle,
    DPOPolicy,
    SFTPolicy,
    build_derived_bundle_context,
    export_rlvr_from_bundle,
    load_derivation_policy,
    open_derived_bundle,
    project_recovery,
    write_jsonl,
)
from sediment_export.compatibility import (
    PROFILES,
    CompatibilityError,
    get_profile,
    require_dependencies,
    write_compatible_export,
)
from sediment_export.derived_bundle import write_bundle_with_digests
from sediment_export.dpo import DPORecipeId
from sediment_export.recovery import to_export_rows as recovery_to_export_rows
from sediment_export.rlvr import RLVR_TARGETS, RLVRTarget
from sediment_export.sft import SFTRecipeId

from . import ui
from ._commands import (
    OperatorCommand,
    OperatorGroup,
    flag,
    is_option_token,
    named_pair,
    operator_command,
    parse_scope_time,
    path_option,
)

_TABLES = [t.value for t in FactTable]
_PROVIDERS = [p.value for p in GatewayProvider]


@contextmanager
def _store(command: str) -> Generator[tuple[FactStore, str, str | None]]:
    try:
        from sediment_api.config import settings
    except ValidationError as exc:
        missing = [
            f"SEDIMENT_{key.upper()}"
            for key in ("org_id", "database_url")
            if any(e["loc"] == (key,) and e["type"] == "missing" for e in exc.errors())
        ]
        hint = (
            "Set " + " and ".join(missing)
            if missing
            else "Check the deployment settings"
        )
        raise ValueError(f"{command} needs direct database access. {hint}.") from None
    from sediment_core import one_shot_fact_store

    ui.note(f"Connecting to PostgreSQL for org {settings.org_id}...")
    with one_shot_fact_store(
        settings.database_url.get_secret_value(), operation=f"run {command}"
    ) as store:
        yield store, settings.org_id, settings.mirror_path


def _mirrors(path: str | None) -> MirrorManager:
    if not path:
        raise ValueError("SEDIMENT_MIRROR_PATH is not set; the export needs mirrors")
    return MirrorManager(path)


_NON_EMPTY_ID_ADAPTER: TypeAdapter[NonEmptyId] = TypeAdapter(NonEmptyId)


def _validate_id(value: str, flag_name: str) -> None:
    try:
        _NON_EMPTY_ID_ADAPTER.validate_python(value)
    except ValidationError:
        raise ValueError(
            f"{flag_name} must be a non-empty id without surrounding whitespace"
        ) from None


def _complete_table(
    ctx: click.Context, _param: click.Parameter, incomplete: str
) -> list[str]:
    if ctx.params.get("table_flag") is not None:
        return []  # The next positional is a Fact ID.
    return [table for table in _TABLES if table.startswith(incomplete)]


def _visibility_command(
    action: Literal["quarantine", "release"], description: str
) -> click.Command:
    @operator_command(
        action,
        help=description
        + " This immediately appends an audit entry for SEDIMENT_ORG_ID."
        " The Fact stays stored. Use a direct database connection.\n\n"
        "Set FACT_ID and REASON before running the example.\n\nTables: "
        + ", ".join(_TABLES),
        epilog=f'sediment {action} --table inference_calls --fact-id "$FACT_ID" --reason "$REASON"',
    )
    @click.argument(
        "table",
        required=False,
        metavar="[TABLE]",
        shell_complete=_complete_table,
    )
    @click.argument("fact_id", required=False)
    @click.option(
        "--table",
        "table_flag",
        type=click.Choice(_TABLES),
        metavar="TABLE",
        help="Fact table.",
    )
    @click.option("--fact-id", "id_flag", help="Fact identifier.")
    @click.option("--reason", required=True, help="Audit reason. Omit secrets.")
    def _change_visibility(
        table: str | None,
        fact_id: str | None,
        table_flag: str | None,
        id_flag: str | None,
        reason: str,
    ) -> None:
        table, fact_id = named_pair(
            (table, fact_id), ("--table", table_flag), ("--fact-id", id_flag)
        )
        # The first positional may be a private Fact ID until the pair is bound.
        if table not in _TABLES:
            raise click.UsageError(
                "Unknown Fact table. Choose one of " + ", ".join(_TABLES)
            )
        QuarantineRecord._reason_required(reason)
        _validate_id(fact_id, "--fact-id")
        with _store(action) as (store, org, _):
            if action == "quarantine":
                store.quarantine_fact(org, table, fact_id, reason=reason)
                message = (
                    f"quarantined {table}/{fact_id} (reversible: sediment release)"
                )
            else:
                store.release_fact(org, table, fact_id, reason=reason)
                message = f"released {table}/{fact_id}"
        print(ui.success(ui.printable_text(message)))
        ui.note(
            f"Audit entry recorded for org {org}. Check sediment quarantine-log --tail 1."
        )

    return _change_visibility


quarantine = _visibility_command("quarantine", "Hide one Fact from derivations.")
release = _visibility_command("release", "Restore one quarantined Fact.")


@operator_command(
    "quarantine-log",
    help="Read Quarantine history for SEDIMENT_ORG_ID directly from PostgreSQL. Reasons can contain sensitive text.",
    epilog="sediment quarantine-log --tail 5",
)
@click.option("--tail", default=20, show_default=True, help="Number of recent actions")
@flag("--all", "full", help="Show the full history")
def quarantine_log(tail: int, full: bool) -> None:
    if not full and tail < 1:
        raise ValueError("--tail must be >= 1")
    with _store("quarantine-log") as (store, org, _):
        shown = store.read_quarantine_log(org, limit=None if full else tail)
        total = len(shown) if full else store.count_quarantine_log(org)
        revision = ui.styled_revision(store.quarantine_revision(org))
    for rec in shown:
        color = "sandstone" if rec.action == "quarantine" else "phosphor"
        print(
            ui.style(rec.recorded_at.isoformat(), "dim")
            + f"  {ui.style(f'{rec.action:<10}', color)} "
            f"{rec.fact_table}/{ui.printable_text(rec.fact_id)}  {ui.printable_text(rec.reason)}"
        )
    if len(shown) < total:
        print(
            ui.style(
                f"... showing last {ui.number(len(shown))} of {ui.number(total)} rows (--all for all)",
                "dim",
            )
        )
    if ui.on():
        history = f"{ui.number(total)} rows" if total else "No Quarantine history"
        print(f"  {history}  ·  Quarantine revision {revision}")
    else:
        print(f"{total} rows; quarantine_revision: {revision}")


@operator_command(
    "quarantine-inference-calls",
    short_help="Preview or apply a bulk Quarantine",
    help="Preview Inference calls in PostgreSQL for SEDIMENT_ORG_ID. Filters intersect. Only --apply appends audit entries. Review the scope first.",
    epilog="sediment quarantine-inference-calls --session-id ID --reason review",
)
@click.option("--session-id", help="Limit to one Session.")
@click.option(
    "--provider",
    metavar="{" + ",".join(_PROVIDERS) + "}",
    help="gateway provider filter",
)
@click.option(
    "--between",
    "bounds",
    nargs=2,
    metavar="FROM TO",
    help="ISO-8601 capture-time bounds, timezone-aware, inclusive",
)
@flag("--all", "all_calls", help="allow a filterless (org-wide) run")
@flag("--apply", help="write; without it, dry-run only")
@click.option(
    "--reason",
    required=True,
    help="Required for preview and apply. Recorded only on apply. Omit secrets.",
)
def quarantine_inference_calls(
    session_id: str | None,
    provider: str | None,
    bounds: tuple[str, str] | None,
    all_calls: bool,
    apply: bool,
    reason: str,
) -> None:
    QuarantineRecord._reason_required(reason)
    if session_id is not None:
        _validate_id(session_id, "--session-id")
    if provider is not None and provider not in _PROVIDERS:
        raise ValueError(f"--provider must be one of: {', '.join(_PROVIDERS)}")
    between = None
    if bounds:
        try:
            lo, hi = (datetime.fromisoformat(t) for t in bounds)
        except ValueError as exc:
            raise ValueError(f"--between wants two ISO-8601 datetimes: {exc}") from None
        if lo.tzinfo is None or hi.tzinfo is None:
            raise ValueError("--between bounds must be timezone-aware")
        if lo > hi:
            raise ValueError(f"--between bounds are reversed ({lo} > {hi})")
        between = (lo, hi)
    if not (between or session_id or provider or all_calls):
        raise ValueError(
            "no filters given — this would quarantine every model-call fact in the org. Pass --all to include them all."
        )
    with _store("quarantine-inference-calls") as (store, org, _):
        filters = []
        if session_id:
            filters.append(f"Session {session_id}")
        if provider:
            filters.append(f"provider {provider}")
        if between:
            filters.append(f"{between[0].isoformat()} through {between[1].isoformat()}")
        scope = ", ".join(filters) or "all Inference calls"
        ui.note(
            f"{'Applying' if apply else 'Previewing'} Quarantine for org {org}, {scope}"
        )
        count = store.quarantine_inference_calls_where(
            org,
            captured_between=between,
            session_id=session_id,
            provider=provider,
            reason=reason,
            dry_run=not apply,
        )
    if apply:
        ui.note("Check the audit entries with sediment quarantine-log.")
        print(ui.success(f"quarantined {ui.number(count)} model-call facts"))
    else:
        print(
            f"{ui.number(count)} model-call facts would be quarantined "
            + ui.style("(dry run; add --apply)", "sandstone")
        )
    print(f"org: {org}  scope: {ui.printable_text(scope)}")


class DeriveCommand(OperatorCommand):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # Click accepts one value per occurrence. The final group selects the cohort.
        expanded: list[str] = []
        size = 0
        collecting = False
        for index, arg in enumerate(args):
            if arg == "--":
                expanded.extend(args[index:])
                break
            if is_option_token(arg):
                collecting = arg == "--users"
                if collecting or arg.startswith("--users="):
                    size = int(not collecting)
            elif collecting:
                if size:
                    expanded.append("--users")
                size += 1
            expanded.append(arg)
        rest = super().parse_args(ctx, expanded)
        if size:
            ctx.params["users"] = ctx.params["users"][-size:]
        return rest


@operator_command(
    "derive",
    cls=DeriveCommand,
    help="Build a new Training bundle from PostgreSQL and Git Mirrors for SEDIMENT_ORG_ID. Review the manifest and skip counts before export.",
    epilog="sediment derive --out bundle",
)
@path_option("--out", "-o", required=True, help="New bundle directory.")
@path_option("--policy", help="Derivation policy TOML file.")
@click.option("--since", help="inclusive RFC 3339 completion time")
@click.option("--until", help="exclusive RFC 3339 completion time")
@click.option(
    "--users",
    metavar="USER",
    help="User IDs separated by spaces (default all).",
    multiple=True,
)
@click.option(
    "--sample",
    metavar="N",
    default=0,
    help="Print the first N rows per output. May expose private content.",
)
def derive(
    out: Path,
    policy: Path | None,
    since: str | None,
    until: str | None,
    users: tuple[str, ...],
    sample: int,
) -> None:
    if sample < 0:
        raise ValueError("--sample must be zero or greater")
    resolved = load_derivation_policy(policy) if policy else DerivationPolicy()
    scope = DerivationScope(
        since=parse_scope_time(since, "--since"),
        until=parse_scope_time(until, "--until"),
        users=users or None,
    )
    with (
        _store("derive") as (store, org, path),
        build_derived_bundle_context(
            store, _mirrors(path), org, policy=resolved, scope=scope
        ) as bundle,
    ):
        ui.note("Writing bundle files and computing digests...")
        digests = write_bundle_with_digests(bundle, out)
        print(ui.success(f"wrote {ui.path(out)}"))
        _summary(
            attributed_completions=len(bundle.attributed_completions),
            rollouts=len(bundle.rollouts),
            referenced_inference_calls=len(bundle.inference_calls),
            skipped=dict(bundle.skipped),
            excluded=dict(bundle.excluded),
            fragmented=dict(bundle.fragmented),
            policy_digest=bundle.policy.digest,
            as_of=bundle.as_of.isoformat() if bundle.as_of else "none",
        )
    ui.note("Review the bundle manifest, then see sediment export --help.")
    for name, digest in digests.items():
        print(ui.style(f"sha256: {name} {digest}", "dim"))
    if sample:
        for name in ("attributed_completions.jsonl", "rollouts.jsonl"):
            with (out / name).open(encoding="utf-8") as handle:
                for line in islice(handle, sample):
                    print(f"sample {name}: {line}", end="")


def _summary(*, sep: str = "\n", **fields: object) -> None:
    labels = {key.replace("_", " "): value for key, value in fields.items()}
    if ui.on():
        from .reports._common import render

        render({key.capitalize(): value for key, value in labels.items()}, "  ")
    else:
        print(sep.join(f"{key}: {value}" for key, value in labels.items()))


def _rows(label: str, count: int, skipped: dict[str, int]) -> None:
    _summary(sep="  ", **{label: count}, skipped=skipped)


def _print_written(written: Mapping[str, int]) -> None:
    if not written:
        ui.note(
            "Review the skip counts and input scope before reusing any previous output."
        )
        print(
            ui.style(
                "  No rows to write. Existing files are unchanged."
                if ui.on()
                else "nothing written (empty projections leave existing files untouched)",
                "dim",
            )
        )
    for path, count in written.items():
        print(ui.success(f"wrote {ui.path(path)} ({ui.number(count)} rows)"))


@click.group(
    cls=OperatorGroup,
    help="Read live PostgreSQL Facts and Git Mirrors, or use --from for a reviewed bundle with frozen visibility. Recovery requires live access. Use a fresh output directory.",
    epilog="sediment export sft --from bundle --out training",
)
def export() -> None:
    pass


@contextmanager
def _bundle(
    source: Path | None, *, needs_mirrors: bool
) -> Generator[tuple[DerivedBundle, MirrorManager | None]]:
    """Keep file-backed rows alive through publication. Offline reads never load settings."""
    if source is not None:
        ui.note("Validating the Training bundle and its digests...")
        with open_derived_bundle(source) as bundle:
            yield (
                bundle,
                _mirrors(os.getenv("SEDIMENT_MIRROR_PATH")) if needs_mirrors else None,
            )
        return
    with _store("export") as (store, org, path):
        mirrors = _mirrors(path)
        ui.note("Deriving a Training bundle from live Facts and Mirrors...")
        with build_derived_bundle_context(
            store, mirrors, org, policy=DerivationPolicy()
        ) as bundle:
            yield bundle, mirrors


class ProfileChoice(click.Choice[str]):
    """Check the objective once, before opening any bundle."""

    def __init__(self, objective: str) -> None:
        self.objective = objective
        super().__init__([p.id for p in PROFILES if p.objective == objective])

    def convert(
        self, value: object, param: click.Parameter | None, ctx: click.Context | None
    ) -> str:
        try:
            return get_profile(str(value), objective=self.objective).id
        except CompatibilityError as exc:
            self.fail(str(exc), param, ctx)


_out = path_option(
    "--out",
    "-o",
    required=True,
    help="Output directory. Use a fresh path to avoid stale files.",
)
_source = path_option(
    "--from",
    "source",
    help="Read a frozen bundle. Defaults to live PostgreSQL and Git Mirrors.",
)


_recipe = partial(click.option, "--recipe", show_default=True, help="Evidence recipe")
_profile = partial(click.option, "--profile", help="Consumer compatibility profile")
_sft_recipe = _recipe(
    default=SFTPolicy().recipe_id, type=click.Choice(get_args(SFTRecipeId))
)


def _training(
    source: Path | None,
    out: Path,
    objective: Literal["dpo", "sft", "diff-sft"],
    policy: DPOPolicy | SFTPolicy,
    profile: str | None = None,
) -> None:
    from sediment_export.bounded_training import project_training_bundle

    if profile:
        require_dependencies(get_profile(profile, objective=objective))
    with (
        _bundle(source, needs_mirrors=objective == "diff-sft") as (bundle, mirrors),
        project_training_bundle(
            bundle, objective=objective, policy=policy, mirrors=mirrors
        ) as projection,
    ):
        ui.note(f"Writing {objective} rows for recipe {policy.recipe_id}...")
        split_enabled = bundle.policy.eval_fraction > 0
        if profile is not None:
            summary = write_compatible_export(
                projection.rows,
                out,
                profile,
                split_enabled=split_enabled,
                canonical_skipped=projection.skipped,
            )
            written = summary["written"]
            _summary(
                compatibility_profile=profile,
                dataset_diagnostics=summary["diagnostics"],
            )
        else:
            result = write_jsonl(
                projection.rows,
                out / f"{objective.replace('-', '_')}.jsonl",
                split_enabled=split_enabled,
                max_bytes=projection.remaining_bytes,
            )
            written = result.written
        label = "pairs" if objective == "dpo" else "samples"
        _rows(f"{label} projected", len(projection.rows), dict(projection.skipped))
        _print_written(written)


@export.command(
    help="Write chosen and rejected pairs.",
    epilog="sediment export dpo --from bundle --out training",
)
@_out
@_recipe(default=DPOPolicy().recipe_id, type=click.Choice(get_args(DPORecipeId)))
@_source
@_profile(type=ProfileChoice("dpo"))
def dpo(
    out: Path, source: Path | None, recipe: DPORecipeId, profile: str | None
) -> None:
    _training(source, out, "dpo", DPOPolicy(recipe_id=recipe), profile)


@export.command(
    help="Write supervised training targets.",
    epilog="sediment export sft --from bundle --out training",
)
@_out
@_sft_recipe
@_source
@_profile(type=ProfileChoice("sft"))
def sft(
    out: Path, source: Path | None, recipe: SFTRecipeId, profile: str | None
) -> None:
    _training(source, out, "sft", SFTPolicy(recipe_id=recipe), profile)


@export.command(
    help="Write per-file commit changes. Set SEDIMENT_MIRROR_PATH even with --from.",
    epilog="sediment export diff-sft --from bundle --out training",
)
@_out
@_sft_recipe
@_source
def diff_sft(out: Path, source: Path | None, recipe: SFTRecipeId) -> None:
    _training(source, out, "diff-sft", SFTPolicy(recipe_id=recipe))


@export.command(
    help="Write RLVR tasks and rollouts. All targets except nemo-gym need Mirrors.",
    epilog="sediment export rlvr --from bundle --target sediment --out training",
)
@_out
@_source
@click.option(
    "--target", type=click.Choice(RLVR_TARGETS), required=True, help="Consumer contract"
)
@click.option("--consumer-config", help="Task and response settings as JSON.")
@_profile("profile_name", type=ProfileChoice("rlvr"))
def rlvr(
    out: Path,
    source: Path | None,
    target: RLVRTarget,
    consumer_config: str | None,
    profile_name: str | None,
) -> None:
    if profile_name:
        profile = get_profile(profile_name, objective="rlvr")
        if profile.consumer != target:
            raise ValueError("profile and --target must name the same consumer")
        require_dependencies(profile)
    elif consumer_config:
        raise ValueError("--consumer-config requires --profile")
    with _bundle(source, needs_mirrors=target != "nemo-gym") as (bundle, mirrors):
        if profile_name:
            from sediment_export.consumer_rlvr import (
                export_rlvr_profile,
                load_consumer_settings,
            )

            summary = export_rlvr_profile(
                bundle,
                mirrors,
                out,
                profile_name,
                load_consumer_settings(consumer_config),
            )
            _summary(compatibility_profile=profile_name)
            _rows("rows", summary["rows"], summary["skipped"])
            _summary(
                canonical_skipped=summary["canonical_skipped"],
                fragmented=summary["fragmented"],
                dataset_diagnostics=summary["diagnostics"],
            )
            _print_written(summary["written"])
            return
        summary = export_rlvr_from_bundle(bundle, mirrors, out, target=target)
    _summary(rollouts_derived=summary["rollouts"])
    _rows("task rows", summary["task_rows"], summary["task_skipped"])
    _rows("rollout rows", summary["rollout_rows"], summary["rollout_skipped"])
    _summary(fragmented=summary["fragmented"])
    _print_written(summary["written"])


@export.command(
    short_help="Write failing and passing CI commit pairs",
    help="Write failing and passing CI commit pairs from live PostgreSQL Facts and Git Mirrors.",
    epilog="sediment export recovery --out training",
)
@_out
@_recipe(default="recovery_ci", type=click.Choice(("recovery_ci",)))
def recovery(out: Path, recipe: Literal["recovery_ci"]) -> None:
    fraction = DerivationPolicy().eval_fraction
    with _store("export") as (store, org, path), store.read_snapshot() as snapshot:
        mirrors = _mirrors(path)
        derivation = derive_recovery_result(snapshot, mirrors, org)
        inference_calls = {
            inference_fact_id(call): call for call in snapshot.read_inference_calls(org)
        }
    projection = project_recovery(derivation.pairs, inference_calls, fraction)
    rows = recovery_to_export_rows(projection.rows)
    result = write_jsonl(rows, out / "recovery.jsonl", split_enabled=fraction > 0)
    _rows("pairs derived", len(derivation.pairs), dict(derivation.skipped))
    _rows("recovery rows", len(projection.rows), dict(projection.skipped))
    _print_written(result.written)
