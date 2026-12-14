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
    DEFAULT_DPO_NEAR_DUPLICATE_THRESHOLD,
    generate_dataset_diagnostics,
)

from .._commands import operator_command
from ._common import Report, entrypoint, run_report


def _validate(args):
    if args.max_examples < 0:
        raise ValueError("--max-examples must be >= 0")
    if not 0 <= args.dpo_near_duplicate_threshold <= 1:
        raise ValueError("--dpo-near-duplicate-threshold must be between 0.0 and 1.0")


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
@click.option(
    "--dpo-near-duplicate-threshold",
    default=DEFAULT_DPO_NEAR_DUPLICATE_THRESHOLD,
    show_default=True,
    type=float,
    help="minimum token Jaccard similarity for DPO near-duplicate prompt bucket flags",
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
        dpo_near_duplicate_threshold=args.dpo_near_duplicate_threshold,
        max_near_duplicate_examples=args.max_examples,
    )

    return Report(asdict(report))


main = entrypoint(command)

if __name__ == "__main__":
    sys.exit(main())
