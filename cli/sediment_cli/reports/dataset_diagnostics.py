# SPDX-License-Identifier: AGPL-3.0-or-later
"""DPO/SFT dataset diagnostics.

sediment report dataset-diagnostics --org acme-corp
sediment report dataset-diagnostics --org acme-corp --json
"""

from __future__ import annotations

import sys
from dataclasses import asdict

import click
from sediment_export import DPOPolicy, SFTPolicy
from sediment_export.dataset_diagnostics import (
    generate_dataset_diagnostics,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


def _validate(args):
    if args.max_examples < 0:
        raise ValueError("--max-examples must be >= 0")


@operator_command("dataset-diagnostics", help="DPO/SFT dataset diagnostics.")
@click.option(
    "--dpo-recipe",
    default="dpo_human",
    type=click.Choice(("dpo_human", "dpo_outcome")),
    help="DPO evidence recipe (default: dpo_human)",
)
@click.option(
    "--sft-recipe",
    default="sft_curated",
    type=click.Choice(("sft_curated", "sft_verified")),
    help="SFT evidence recipe (default: sft_curated)",
)
@click.option(
    "--max-examples",
    default=5,
    type=int,
    help="maximum examples per diagnostics section (default: 5)",
)
@run_report(validate=_validate)
def command(store, mirrors, org_id, args):
    report = generate_dataset_diagnostics(
        store,
        mirrors,
        org_id,
        dpo_policy=DPOPolicy(recipe_id=args.dpo_recipe),
        sft_policy=SFTPolicy(recipe_id=args.sft_recipe),
        max_duplicate_examples=args.max_examples,
    )

    return Report(asdict(report))


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
