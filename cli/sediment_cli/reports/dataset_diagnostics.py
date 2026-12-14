# SPDX-License-Identifier: AGPL-3.0-or-later
"""DPO/SFT dataset diagnostics.

sediment report dataset-diagnostics --org acme-corp
sediment report dataset-diagnostics --org acme-corp --json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from sediment_core import normalize_org_id
from sediment_derive import MirrorManager
from sediment_export import DPOPolicy, SFTPolicy
from sediment_export.dataset_diagnostics import (
    DatasetDiagnostics,
    generate_dataset_diagnostics,
)

from ._common import (
    add_json_argument,
    add_org_argument,
    add_storage_arguments,
    one_shot_fact_store,
)


def _recipe_label(recipe_id: str, recipe_version: int) -> str:
    return f"{recipe_id} v{recipe_version}"


def _source_label(
    eligibility_source: str | None,
    chosen_label_source: str | None,
    rejected_label_source: str | None,
) -> str:
    if eligibility_source is not None:
        return eligibility_source
    return f"{chosen_label_source}/{rejected_label_source}"


def _print_balance(report: DatasetDiagnostics) -> None:
    print("class/model balance")
    if not report.model_balance:
        print("  no data")
        return
    print(f"{'dataset':<8} {'recipe':<16} {'source':<32} {'model':<28} {'rows':>8}")
    for row in report.model_balance:
        source = _source_label(
            row.eligibility_source,
            row.chosen_label_source,
            row.rejected_label_source,
        )
        print(
            f"{row.dataset:<8} {_recipe_label(row.recipe_id, row.recipe_version):<16} "
            f"{source:<32} {row.model:<28} {row.rows:>8}"
        )


def _print_distributions(report: DatasetDiagnostics) -> None:
    print("confidence distribution")
    if not report.confidence_distributions:
        print("  no data")
        return
    print(
        f"{'dataset':<8} {'recipe':<16} {'source':<32} {'metric':<12} "
        f"{'model':<28} {'count':>7} {'mean':>8} {'median':>8} {'min':>8} "
        f"{'max':>8} {'stdev':>8}"
    )
    for row in report.confidence_distributions:
        stats = row.stats
        source = _source_label(
            row.eligibility_source,
            row.chosen_label_source,
            row.rejected_label_source,
        )
        print(
            f"{row.dataset:<8} {_recipe_label(row.recipe_id, row.recipe_version):<16} "
            f"{source:<32} {row.metric:<12} {row.model:<28} "
            f"{stats.count:>7} {stats.mean:>8.3f} {stats.median:>8.3f} "
            f"{stats.min:>8.3f} {stats.max:>8.3f} {stats.stdev:>8.3f}"
        )


def _print_duplicates(report: DatasetDiagnostics) -> None:
    print("cross-split prompt duplicates")
    for row in report.cross_split_duplicates:
        source = _source_label(
            row.eligibility_source,
            row.chosen_label_source,
            row.rejected_label_source,
        )
        print(
            f"{row.dataset} {_recipe_label(row.recipe_id, row.recipe_version)} "
            f"{source}: {row.duplicate_prompt_count}"
        )
        for example in row.examples:
            print(
                f"  train={example.train_count} eval={example.eval_count} "
                f"prompt={example.prompt}"
            )


def _print_table(report: DatasetDiagnostics) -> None:
    _print_balance(report)
    print()
    _print_distributions(report)
    print()
    _print_duplicates(report)


def build_parser() -> argparse.ArgumentParser:
    """Return the argv contract consumed by the generated CLI reference."""
    parser = argparse.ArgumentParser(
        prog="dataset_diagnostics", description=__doc__.splitlines()[0]
    )
    add_org_argument(parser)
    add_json_argument(parser, help_text="emit JSON report instead of tables")
    parser.add_argument(
        "--dpo-recipe",
        choices=("dpo_human", "dpo_outcome"),
        default="dpo_human",
        help="DPO evidence recipe (default: dpo_human)",
    )
    parser.add_argument(
        "--sft-recipe",
        choices=("sft_curated", "sft_verified"),
        default="sft_curated",
        help="SFT evidence recipe (default: sft_curated)",
    )
    parser.add_argument(
        "--max-examples",
        type=int,
        default=5,
        help="maximum examples per diagnostics section (default: 5)",
    )
    add_storage_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.max_examples < 0:
        print("error: --max-examples must be >= 0", file=sys.stderr)
        return 2
    try:
        org_id = normalize_org_id(args.org)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    with one_shot_fact_store(
        args.database_url, operation="generate dataset diagnostics"
    ) as store:
        report = generate_dataset_diagnostics(
            store,
            MirrorManager(args.mirror_path),
            org_id,
            dpo_policy=DPOPolicy(recipe_id=args.dpo_recipe),
            sft_policy=SFTPolicy(recipe_id=args.sft_recipe),
            max_duplicate_examples=args.max_examples,
        )

    if args.json:
        print(json.dumps(asdict(report), indent=2))
    else:
        print(f"org: {org_id}")
        _print_table(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
