# SPDX-License-Identifier: AGPL-3.0-or-later
"""Argument handling shared by installed commands and checkout scripts."""

import re
import textwrap
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path

import click

from . import ui


def is_option_token(value: str) -> bool:
    """Keep signed numbers and the stdin/stdout marker available as values."""
    return (
        value.startswith("-")
        and value != "-"
        and not re.fullmatch(r"-(?:\d+|\d*\.\d+)", value)
    )


class _Help(click.Command):
    """Each epilog line is a shell example shared with the CLI reference."""

    def get_help(self, ctx: click.Context) -> str:
        return ui.style_help(super().get_help(ctx))

    def format_epilog(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        if not self.epilog:
            return
        with formatter.section("Examples"):
            for example in self.epilog.splitlines():
                lines = textwrap.wrap(
                    example,
                    width=formatter.width - 4,
                    subsequent_indent="  ",
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                formatter.write("  " + " \\\n  ".join(lines) + "\n")


def named_value(value: str | None, option: str | None, name: str) -> str:
    if option is not None:
        if value is not None:
            raise click.UsageError(
                f"Pass {name} once, as a flag or a positional argument."
            )
        return option
    if value is None:
        raise click.UsageError(f"Missing {name}.")
    return value


class OperatorCommand(_Help):
    """Reject missing values before Click can consume another flag as data."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if ctx.resilient_parsing:
            return super().parse_args(ctx, args)
        arity = {
            flag: option.nargs
            for option in self.params
            if isinstance(option, click.Option) and not option.is_flag
            for flag in option.opts
        }
        for index, argument in enumerate(args):
            if argument == "--":
                break
            flag, equals, _ = argument.partition("=")
            remaining = arity.get(flag, 0) - bool(equals)
            # An explicit --option=--literal remains available for flag-like data.
            if remaining > 0 and any(
                map(is_option_token, args[index + 1 : index + 1 + remaining])
            ):
                raise click.UsageError(f"Missing value for {flag}", ctx)
        return super().parse_args(ctx, args)


class OperatorGroup(click.Group, _Help):
    command_class = OperatorCommand
    group_class = type


operator_command = partial(click.command, cls=OperatorCommand)
flag = partial(click.option, is_flag=True)
path_option = partial(click.option, type=click.Path(path_type=Path))


def parse_scope_time(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an RFC 3339 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed


def entrypoint(
    command: click.Command, prog_name: str | None = None
) -> Callable[..., int]:
    """Preserve the checkout scripts' integer return codes."""

    def main(argv: list[str] | None = None) -> int:
        try:
            return command.main(
                args=argv,
                prog_name=prog_name,
                standalone_mode=False,
                help_option_names=["-h", "--help"],
            )
        except click.UsageError as exc:
            exc.show()
            raise SystemExit(2) from exc

    return main
