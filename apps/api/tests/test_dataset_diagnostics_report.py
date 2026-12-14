# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dataset-diagnostics report rendering tests."""

from __future__ import annotations

import json

from sediment_cli.reports import dataset_diagnostics as report_module
from sediment_export.dataset_diagnostics import (
    ConfidenceDistributionRow,
    CrossSplitDuplicateReport,
    DatasetDiagnostics,
    DistributionStats,
)


def test_json_contains_only_export_summaries(
    tmp_path, postgres_database_url, capsys
) -> None:
    assert (
        report_module.main(
            [
                "--org",
                "acme-corp",
                "--database-url",
                postgres_database_url,
                "--mirror-path",
                str(tmp_path / "mirrors"),
                "--json",
            ]
        )
        == 0
    )

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "model_balance": [],
        "confidence_distributions": [],
        "cross_split_duplicates": [],
    }


def test_recipe_defaults_are_conservative_and_outcome_recipes_are_explicit() -> None:
    parser = report_module.build_parser()

    defaults = parser.parse_args(["--org", "acme-corp"])
    assert defaults.dpo_recipe == "dpo_human"
    assert defaults.sft_recipe == "sft_curated"

    selected = parser.parse_args(
        [
            "--org",
            "acme-corp",
            "--dpo-recipe",
            "dpo_outcome",
            "--sft-recipe",
            "sft_verified",
        ]
    )
    assert selected.dpo_recipe == "dpo_outcome"
    assert selected.sft_recipe == "sft_verified"


def test_tables_identify_every_recipe_and_evidence_source(capsys) -> None:
    stats = DistributionStats(
        count=1,
        mean=0.9,
        median=0.9,
        min=0.9,
        max=0.9,
        stdev=0.0,
    )
    strata = [
        ("sft", "sft_curated", None, None, "explicit_accept"),
        ("sft", "sft_curated", None, None, "edit_retention"),
        (
            "dpo",
            "dpo_human",
            "explicit_accept",
            "explicit_reject",
            None,
        ),
        (
            "dpo",
            "dpo_outcome",
            "resolved_ci_pass",
            "resolved_ci_fail",
            None,
        ),
    ]
    distributions = [
        ConfidenceDistributionRow(
            dataset=dataset,
            recipe_id=recipe_id,
            recipe_version=1,
            chosen_label_source=chosen_source,
            rejected_label_source=rejected_source,
            eligibility_source=eligibility_source,
            metric="confidence",
            model="model-a",
            stats=stats,
        )
        for dataset, recipe_id, chosen_source, rejected_source, eligibility_source in strata
    ]
    duplicates = [
        CrossSplitDuplicateReport(
            dataset=dataset,
            recipe_id=recipe_id,
            recipe_version=1,
            chosen_label_source=chosen_source,
            rejected_label_source=rejected_source,
            eligibility_source=eligibility_source,
            duplicate_prompt_count=1,
        )
        for dataset, recipe_id, chosen_source, rejected_source, eligibility_source in strata
    ]
    report = DatasetDiagnostics(
        model_balance=[],
        confidence_distributions=distributions,
        cross_split_duplicates=duplicates,
    )

    report_module._print_distributions(report)
    report_module._print_duplicates(report)

    output = capsys.readouterr().out
    for expected in (
        "sft_curated v1",
        "explicit_accept",
        "edit_retention",
        "dpo_human v1",
        "explicit_accept/explicit_reject",
        "dpo_outcome v1",
        "resolved_ci_pass/resolved_ci_fail",
    ):
        assert expected in output
