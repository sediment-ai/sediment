# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for DPO/SFT dataset diagnostics."""

from __future__ import annotations

from sediment_derive import (
    Provenance,
)
from sediment_export.dataset_diagnostics import (
    build_dataset_diagnostics,
)
from sediment_export.dpo import (
    DPOMetadata,
    DPOPair,
    DPOProvenance,
)
from sediment_export.sft import (
    SFTMetadata,
    SFTSample,
)

ORG = "acme-corp"
PROMPT = [{"role": "user", "content": "write fib"}]
OTHER_PROMPT = [{"role": "user", "content": "write sort"}]


def _dpo_pair(
    row_id: str,
    *,
    model: str,
    label_confidence: float,
    confidence_margin: float,
    prompt: list[dict] = PROMPT,
    split: str = "train",
) -> DPOPair:
    return DPOPair(
        prompt=prompt,
        chosen=[{"role": "assistant", "content": "chosen"}],
        rejected=[{"role": "assistant", "content": "rejected"}],
        tools=[],
        metadata=DPOMetadata(
            org_id=ORG,
            source_model=model,
            chosen_completion_id=f"{row_id}-chosen",
            rejected_completion_id=f"{row_id}-rejected",
            recipe_id="dpo_human",
            recipe_version=2,
            chosen_label_source="explicit_accept",
            rejected_label_source="explicit_reject",
            label_confidence=label_confidence,
            ci_reliability=None,
            confidence_margin=confidence_margin,
            provenance=DPOProvenance(
                chosen=Provenance(policy_version="1", quarantine_revision=0),
                rejected=Provenance(policy_version="1", quarantine_revision=0),
            ),
            split=split,
        ),
    )


def _sft_sample(
    inference_call_id: str,
    *,
    model: str,
    confidence: float,
    prompt: list[dict] = PROMPT,
    split: str = "train",
) -> SFTSample:
    return SFTSample(
        prompt=prompt,
        completion=[{"role": "assistant", "content": "def fib(): ..."}],
        tools=[],
        metadata=SFTMetadata(
            org_id=ORG,
            source_model=model,
            completion_id=inference_call_id,
            recipe_id="sft_curated",
            recipe_version=1,
            eligibility_source="explicit_accept",
            label_confidence=confidence,
            ci_reliability=None,
            provenance=Provenance(policy_version="1", quarantine_revision=0),
            split=split,
        ),
    )


def test_model_balance_counts_dpo_pairs_and_sft_samples_by_model() -> None:
    report = build_dataset_diagnostics(
        [
            _dpo_pair(
                "dpo-1", model="model-a", label_confidence=0.8, confidence_margin=0.3
            ),
            _dpo_pair(
                "dpo-2", model="model-a", label_confidence=0.7, confidence_margin=0.2
            ),
            _dpo_pair(
                "dpo-3", model="model-b", label_confidence=0.6, confidence_margin=0.1
            ),
        ],
        [
            _sft_sample("sft-1", model="model-a", confidence=0.9),
            _sft_sample("sft-2", model="model-b", confidence=0.8),
            _sft_sample("sft-3", model="model-b", confidence=0.7),
        ],
    )

    assert [(row.dataset, row.model, row.rows) for row in report.model_balance] == [
        ("dpo", "model-a", 2),
        ("dpo", "model-b", 1),
        ("sft", "model-a", 1),
        ("sft", "model-b", 2),
    ]


def test_confidence_distribution_reports_hand_computed_values() -> None:
    report = build_dataset_diagnostics(
        [
            _dpo_pair(
                "dpo-1", model="model-a", label_confidence=0.25, confidence_margin=0.125
            ),
            _dpo_pair(
                "dpo-2", model="model-a", label_confidence=0.5, confidence_margin=0.25
            ),
            _dpo_pair(
                "dpo-3", model="model-b", label_confidence=0.75, confidence_margin=0.375
            ),
        ],
        [
            _sft_sample("sft-1", model="model-a", confidence=0.25),
            _sft_sample("sft-2", model="model-a", confidence=0.75),
        ],
    )

    by_key = {
        (row.dataset, row.metric, row.model): row.stats
        for row in report.confidence_distributions
    }

    dpo_label_confidence = by_key[("dpo", "label_confidence", "overall")]
    assert dpo_label_confidence.count == 3
    assert dpo_label_confidence.mean == 0.5
    assert dpo_label_confidence.median == 0.5
    assert dpo_label_confidence.min == 0.25
    assert dpo_label_confidence.max == 0.75

    sft_label_confidence = by_key[("sft", "label_confidence", "model-a")]
    assert sft_label_confidence.count == 2
    assert sft_label_confidence.mean == 0.5
    assert sft_label_confidence.median == 0.5


def test_cross_split_duplicate_prompt_is_reported() -> None:
    report = build_dataset_diagnostics(
        [
            _dpo_pair(
                "train",
                model="model-a",
                label_confidence=0.8,
                confidence_margin=0.2,
                prompt=[{"role": "user", "content": "Write Fib"}],
                split="train",
            ),
            _dpo_pair(
                "eval",
                model="model-a",
                label_confidence=0.7,
                confidence_margin=0.1,
                prompt=[{"role": "user", "content": "write fib"}],
                split="eval",
            ),
        ],
        [
            _sft_sample(
                "sft-train",
                model="model-a",
                confidence=0.8,
                prompt=OTHER_PROMPT,
                split="train",
            )
        ],
    )

    duplicates = {row.dataset: row for row in report.cross_split_duplicates}
    assert duplicates["dpo"].duplicate_prompt_count == 1
    assert duplicates["dpo"].examples[0].train_count == 1
    assert duplicates["dpo"].examples[0].eval_count == 1
    assert duplicates["dpo"].examples[0].train_row_ids == [
        "train-chosen>train-rejected"
    ]
    assert duplicates["dpo"].examples[0].eval_row_ids == ["eval-chosen>eval-rejected"]
    assert duplicates["sft"].duplicate_prompt_count == 0
    assert duplicates["sft"].examples == []


def test_clean_cross_split_prompts_report_zero_duplicates() -> None:
    report = build_dataset_diagnostics(
        [
            _dpo_pair(
                "train",
                model="model-a",
                label_confidence=0.8,
                confidence_margin=0.2,
                prompt=PROMPT,
                split="train",
            ),
            _dpo_pair(
                "eval",
                model="model-a",
                label_confidence=0.7,
                confidence_margin=0.1,
                prompt=OTHER_PROMPT,
                split="eval",
            ),
        ],
        [
            _sft_sample(
                "sft-train",
                model="model-a",
                confidence=0.8,
                prompt=PROMPT,
                split="train",
            ),
            _sft_sample(
                "sft-eval",
                model="model-a",
                confidence=0.7,
                prompt=OTHER_PROMPT,
                split="eval",
            ),
        ],
    )

    for duplicates in report.cross_split_duplicates:
        assert duplicates.duplicate_prompt_count == 0
        assert duplicates.examples == []


def test_dpo_diagnostics_use_recipe_owner_and_preserve_historical_strata():
    from dataclasses import replace

    from sediment_export.dpo import DPO_RECIPE_VERSION

    historical = _dpo_pair(
        "old", model="m", label_confidence=0.5, confidence_margin=0.5
    )
    historical = replace(
        historical,
        metadata=replace(
            historical.metadata,
            recipe_version=1,
            schema_id="https://sediment.so/schemas/training-rows/dpo-pair/v3.json",
            schema_version=3,
        ),
    )
    running = replace(
        historical,
        metadata=replace(
            historical.metadata,
            recipe_version=DPO_RECIPE_VERSION,
            schema_id="https://sediment.so/schemas/training-rows/dpo-pair/v4.json",
            schema_version=4,
        ),
    )
    report = build_dataset_diagnostics([historical, running], [])
    assert {row.recipe_version for row in report.model_balance} == {1, 2}
    assert {row.recipe_version for row in report.cross_split_duplicates} == {1, 2}
