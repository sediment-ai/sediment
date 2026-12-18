# SPDX-License-Identifier: AGPL-3.0-or-later

from dataclasses import asdict

import click
from sediment_derive import MirrorManager
from sediment_export import DPOPolicy, SFTPolicy
from sediment_export.dataset_diagnostics import generate_dataset_diagnostics
from sediment_export.dpo import DPORecipeId
from sediment_export.sft import SFTRecipeId

from .._commands import entrypoint
from ._common import Payload, Source, report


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
    "--max-examples", default=5, help="Maximum examples per section (default 5)."
)
@report("dataset-diagnostics")
def command(
    source: Source,
    mirrors: MirrorManager,
    dpo_recipe: DPORecipeId,
    sft_recipe: SFTRecipeId,
    max_examples: int,
) -> Payload:
    """DPO/SFT dataset diagnostics."""
    if max_examples < 0:
        raise ValueError("--max-examples must be >= 0")

    with source as (store, org):
        result = generate_dataset_diagnostics(
            store,
            mirrors,
            org,
            dpo_policy=DPOPolicy(recipe_id=dpo_recipe),
            sft_policy=SFTPolicy(recipe_id=sft_recipe),
            max_duplicate_examples=max_examples,
        )

        return asdict(result)


main = entrypoint(command)

if __name__ == "__main__":
    raise SystemExit(main())
