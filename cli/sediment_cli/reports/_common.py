# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator options, report execution and structured output."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from json import dumps
from types import SimpleNamespace

import click
from sediment_core import normalize_org_id, one_shot_fact_store
from sediment_core.postgres_engine import DatabaseOperationError
from sediment_derive import MirrorManager
from sediment_export import ExportRow, write_jsonl

from ..ui import printable_text


def render(value, indent=""):
    """Render nested records with aligned columns for short, uniform rows."""
    if isinstance(value, dict):
        for key, item in value.items():
            label = indent + printable_text(key) + ":"
            if isinstance(item, (dict, list, tuple)) and item:
                print(label)
                render(item, indent + "  ")
            else:
                print(label, printable_text(item))
    elif isinstance(value, (list, tuple)):
        if value and isinstance(value[0], dict) and value[0]:
            keys = list(value[0])
            if all(
                isinstance(row, dict)
                and list(row) == keys
                and not any(isinstance(v, (dict, list, tuple)) for v in row.values())
                for row in value
            ):
                rows = [
                    list(map(printable_text, keys)),
                    *[list(map(printable_text, row.values())) for row in value],
                ]
                widths = [max(map(len, col)) for col in zip(*rows, strict=True)]
                if sum(widths) + 2 * len(keys) + len(indent) <= 100:
                    for row in rows:
                        print(
                            indent
                            + "  ".join(
                                v.ljust(w) for v, w in zip(row, widths, strict=True)
                            ).rstrip()
                        )
                    return
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                print(indent + "-")
                render(item, indent + "  ")
            else:
                print(indent + "- " + printable_text(item))
    else:
        print(indent + printable_text(value))


def storage_options(*, mirror=True, json_only=False):
    def decorate(fn):
        if mirror:
            fn = click.option(
                "--mirror-path",
                envvar="SEDIMENT_MIRROR_PATH",
                default="./mirrors",
                show_default=True,
                show_envvar=True,
                help="Base directory for git mirrors.",
            )(fn)
        fn = click.option(
            "--database-url",
            envvar="SEDIMENT_DATABASE_URL",
            show_envvar=True,
            help="PostgreSQL URL.",
        )(fn)
        fn = click.option(
            "--org",
            required=True,
            envvar="SEDIMENT_ORG_ID",
            show_envvar=True,
            help="Organization ID.",
        )(fn)
        return click.option(
            "--json",
            "as_json",
            is_flag=True,
            required=json_only,
            help="Emit the canonical JSON artifact.",
        )(fn)

    return decorate


@dataclass(frozen=True)
class Report:
    payload: dict
    rows: Sequence[ExportRow] = ()
    row_label: str = ""


def run_report(*, mirror=True, json_only=False, validate=None):
    """Keep validation ahead of opening a database or a mirror."""

    def decorate(generate):
        @storage_options(mirror=mirror, json_only=json_only)
        @click.pass_context
        def invoke(
            ctx, org, database_url, as_json, mirror_path=None, rows_out=None, **kwargs
        ):
            args = SimpleNamespace(rows_out=rows_out, **kwargs)
            try:
                org_id = normalize_org_id(org)
                if validate:
                    validate(args)
            except ValueError as exc:
                click.echo(f"error: {exc}", err=True)
                return 2
            operation = f"generate {ctx.command.name} report"
            try:
                with one_shot_fact_store(database_url, operation=operation) as store:
                    result = generate(
                        store,
                        MirrorManager(mirror_path) if mirror else None,
                        org_id,
                        args,
                    )
            except (DatabaseOperationError, OSError, ValueError) as exc:
                click.echo(f"error: couldn't {operation}: {exc}", err=True)
                return 1
            if as_json:
                print(
                    dumps(
                        result.payload,
                        sort_keys=json_only,
                        indent=None if json_only else 2,
                        default=str,
                    )
                )
            else:
                print(f"org: {printable_text(org_id)}")
                if hasattr(args, "since_days"):
                    print(
                        f"window: last {args.since_days} day(s)"
                        if args.since_days
                        else "window: all history"
                    )
                render(result.payload)
            if rows_out:
                return _write_rows(result, rows_out)
            return 0

        return invoke

    return decorate


def _write_rows(result: Report, rows_out: str) -> int:
    try:
        written = write_jsonl(result.rows, rows_out, split_enabled=False)
    except (OSError, TypeError, ValueError) as exc:
        click.echo(
            f"error: couldn't write {result.row_label} rows: {exc}",
            err=True,
        )
        return 1
    message = f"wrote {len(result.rows)} {result.row_label} rows"
    click.echo(
        message
        + (f" to {rows_out}" if written.written else f"; left {rows_out} unchanged"),
        err=True,
    )
    return 0


def entrypoint(command):
    """Preserve the checkout scripts' integer return codes."""

    def main(argv=None):
        try:
            return command.main(
                args=argv, standalone_mode=False, help_option_names=["-h", "--help"]
            )
        except click.UsageError as exc:
            exc.show()
            raise SystemExit(2) from exc

    return main
