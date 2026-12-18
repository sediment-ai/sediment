# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator options, report execution and structured output."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import partial
from json import dumps

import click
from sediment_core import FactStore, normalize_org_id, one_shot_fact_store
from sediment_core.postgres_engine import DatabaseOperationError
from sediment_derive import MirrorManager
from sediment_export import ExportRow, write_jsonl

from .._commands import flag, operator_command
from ..ui import note, printable_text, style


def render(value: object, indent: str = "") -> None:
    """Render nested records with aligned columns for short, uniform rows."""
    if isinstance(value, dict):
        items = ((printable_text(key) + ":", item) for key, item in value.items())
    elif isinstance(value, (list, tuple)):
        if _table(value, indent):
            return
        items = (("-", item) for item in value)
    else:
        print(indent + printable_text(value))
        return
    for label, item in items:
        if isinstance(item, (dict, list, tuple)) and (item or label == "-"):
            print(indent + (style(label, "bold") if not indent else label))
            render(item, indent + "  ")
        else:
            print(indent + label, printable_text(item))


def _table(value: Sequence[object], indent: str) -> bool:
    if not value or not isinstance(value[0], dict) or not value[0]:
        return False
    keys = list(value[0])
    rows = [list(map(printable_text, keys))]
    for row in value:
        if (
            not isinstance(row, dict)
            or list(row) != keys
            or any(isinstance(v, (dict, list, tuple)) for v in row.values())
        ):
            return False
        rows.append(list(map(printable_text, row.values())))
    widths = [max(map(len, col)) for col in zip(*rows, strict=True)]
    width = shutil.get_terminal_size().columns if sys.stdout.isatty() else 100
    if sum(widths) + 2 * len(keys) + len(indent) > width:
        return False
    for index, cells in enumerate(rows):
        line = "  ".join(
            v.ljust(w) for v, w in zip(cells, widths, strict=True)
        ).rstrip()
        print(indent + (line if index else style(line, "bold")))
    return True


type Callback = Callable[..., int]
type Source = AbstractContextManager[tuple[FactStore, str]]
type Payload = dict[str, object]
_env = partial(click.option, show_envvar=True)
rows_out = partial(click.option, "--rows-out", metavar="FILE")
since_days = partial(click.option, "--since-days", type=int)


def storage_options(
    fn: Callback, *, mirror: bool = True, json_only: bool = False
) -> Callback:
    if mirror:
        fn = _env(
            "--mirror-path",
            default="./mirrors",
            envvar="SEDIMENT_MIRROR_PATH",
            show_default=True,
            help="Base directory for git mirrors.",
        )(fn)
    fn = _env("--database-url", envvar="SEDIMENT_DATABASE_URL", help="PostgreSQL URL.")(
        fn
    )
    fn = _env(
        "--org", required=True, envvar="SEDIMENT_ORG_ID", help="Organization ID."
    )(fn)
    return flag(
        "--json",
        "-j",
        "as_json",
        required=json_only,
        help="Emit the canonical JSON artifact.",
    )(fn)


@dataclass(frozen=True)
class WithRows:
    payload: Payload
    path: str
    rows: Sequence[ExportRow]
    label: str


@contextmanager
def _read(
    name: str, database_url: str | None, org: str
) -> Generator[tuple[FactStore, str]]:
    """Opening is deferred until the command has checked its input."""
    operation = f"generate {name} report"
    try:
        with one_shot_fact_store(database_url, operation=operation) as store:
            yield store, org
    except (DatabaseOperationError, OSError, ValueError) as exc:
        raise click.ClickException(f"couldn't {operation}: {exc}") from exc


def report(
    name: str, *, mirror: bool = True, json_only: bool = False
) -> Callable[[Callable[..., Payload | WithRows]], click.Command]:
    def decorate(generate: Callable[..., Payload | WithRows]) -> click.Command:
        def invoke(
            org: str,
            database_url: str | None,
            as_json: bool,
            mirror_path: str | None = None,
            **options: object,
        ) -> int:
            days = options.get("since_days")
            try:
                org = normalize_org_id(org)
                if isinstance(days, int) and days <= 0:
                    raise ValueError("--since-days must be a positive integer")
                if mirror_path is not None:
                    options["mirrors"] = MirrorManager(mirror_path)
                if not as_json:
                    note(f"Reading {name} report for org {org}...")
                result = generate(_read(name, database_url, org), **options)
            except (ValueError, click.ClickException) as exc:
                click.echo(f"error: {exc}", err=True)
                return 2 if isinstance(exc, ValueError) else 1
            payload = result.payload if isinstance(result, WithRows) else result
            if as_json:
                indent = None if json_only else 2
                print(dumps(payload, sort_keys=json_only, indent=indent, default=str))
            else:
                print(f"org: {printable_text(org)}")
                if "since_days" in options:
                    print(
                        f"window: last {days} day(s)" if days else "window: all history"
                    )
                render(payload)
                if name == "model" and isinstance(rows := payload.get("rows"), list):
                    _model_summary(rows)
            return _write_rows(result) if isinstance(result, WithRows) else 0

        callback = storage_options(invoke, mirror=mirror, json_only=json_only)
        flags = " --target-margin 0.1" if name == "attribution-share" else ""
        example = f"sediment report {name} --org acme{flags} --json"
        return operator_command(name, help=generate.__doc__, epilog=example)(callback)

    return decorate


def _model_summary(rows: list[dict[str, object]]) -> None:
    """Keep the denominators visible after the detailed report scrolls past."""
    if not rows:
        print("No model rows. Check visible Inference calls and the report window.")
    elif sys.stdout.isatty():
        print()
        render(
            [
                {
                    "Model": row["model"],
                    "Attributed/calls": f"{row['attributed_inference_calls']}/{row['completions']}",
                    "CI passed/trials": f"{row['ci_passed']}/{row['ci_linked']}"
                    if row["ci_linked"]
                    else "-",
                    "Accepts": row["explicit_accepts"],
                    "Rejects": row["explicit_rejects"],
                }
                for row in rows
            ]
        )


def _write_rows(result: WithRows) -> int:
    rows_out = result.path
    try:
        written = write_jsonl(result.rows, rows_out, split_enabled=False)
    except (OSError, TypeError, ValueError) as exc:
        click.echo(
            f"error: couldn't write {result.label} rows: {exc}",
            err=True,
        )
        return 1
    message = f"wrote {len(result.rows)} {result.label} rows"
    click.echo(
        message
        + (f" to {rows_out}" if written.written else f"; left {rows_out} unchanged"),
        err=True,
    )
    return 0
