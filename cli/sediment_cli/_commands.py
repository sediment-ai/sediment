# SPDX-License-Identifier: AGPL-3.0-or-later
"""Argument handling shared by installed commands and checkout scripts."""

import re
from functools import partial

import click


def is_option_token(value: str) -> bool:
    """Keep signed numbers and the stdin/stdout marker available as values."""
    return (
        value.startswith("-")
        and value != "-"
        and not re.fullmatch(r"-(?:\d+|\d*\.\d+)", value)
    )


class OperatorCommand(click.Command):
    """Reject missing values before Click can consume another flag as data."""

    def parse_args(self, ctx, args):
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
            if remaining <= 0:
                continue
            # Explicit --option=--literal remains available for flag-like data.
            for value in args[index + 1 : index + 1 + remaining]:
                if is_option_token(value):
                    raise click.UsageError(f"Missing value for {flag}", ctx)
        return super().parse_args(ctx, args)


class OperatorGroup(click.Group):
    command_class = OperatorCommand
    group_class = type


operator_command = partial(click.command, cls=OperatorCommand)
