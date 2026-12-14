# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dataset diagnostics for DPO/SFT exports.

These rows are a derived report over already-projected ``DPOPair`` and
``SFTSample`` rows. They do not persist anything and deliberately reuse each
row's existing ``prompt`` field for the train/eval duplicate check rather
than reconstructing message history from facts again.

Every result stays stratified by evidence recipe, recipe version, and label
or eligibility source. The report never pools heterogeneous recipe rows.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Literal

from sediment_core import FactStore
from sediment_derive import (
    MirrorManager,
    Split,
)
from sediment_derive.inference_call import inference_fact_id
from sediment_derive.split import EVAL, TRAIN

from .attributed_completions import (
    AttributedCompletionPolicy,
    assemble_attributed_completions_result,
)
from .dpo import (
    DPOPair,
    DPOPolicy,
    project_dpo,
)
from .sft import (
    SFTPolicy,
    SFTSample,
    project_sft,
)

DatasetKind = Literal["dpo", "sft"]


@dataclass(frozen=True)
class ModelBalanceRow:
    """Row count for one export kind and model."""

    dataset: DatasetKind
    recipe_id: str
    recipe_version: int
    chosen_label_source: str | None
    rejected_label_source: str | None
    eligibility_source: str | None
    model: str
    rows: int


@dataclass(frozen=True)
class DistributionStats:
    """Basic distribution summary for one numeric signal."""

    count: int
    mean: float
    median: float
    min: float
    max: float
    stdev: float


@dataclass(frozen=True)
class ConfidenceDistributionRow:
    """Distribution for one confidence-like metric, per model or overall."""

    dataset: DatasetKind
    recipe_id: str
    recipe_version: int
    chosen_label_source: str | None
    rejected_label_source: str | None
    eligibility_source: str | None
    metric: str
    model: str
    stats: DistributionStats


@dataclass(frozen=True)
class CrossSplitDuplicateExample:
    """One normalized prompt that appears in both train and eval."""

    prompt: str
    train_count: int
    eval_count: int
    train_row_ids: list[str]
    eval_row_ids: list[str]


@dataclass(frozen=True)
class CrossSplitDuplicateReport:
    """Duplicate prompt summary for one export kind."""

    dataset: DatasetKind
    recipe_id: str
    recipe_version: int
    chosen_label_source: str | None
    rejected_label_source: str | None
    eligibility_source: str | None
    duplicate_prompt_count: int
    examples: list[CrossSplitDuplicateExample] = field(default_factory=list)


@dataclass(frozen=True)
class DatasetDiagnostics:
    """All diagnostics for one DPO/SFT export run."""

    model_balance: list[ModelBalanceRow]
    confidence_distributions: list[ConfidenceDistributionRow]
    cross_split_duplicates: list[CrossSplitDuplicateReport]


@dataclass(frozen=True, order=True)
class _RecipeStratum:
    recipe_id: str
    recipe_version: int
    chosen_label_source: str | None
    rejected_label_source: str | None
    eligibility_source: str | None


def _row_stratum(row: DPOPair | SFTSample) -> _RecipeStratum:
    metadata = row.metadata
    return _RecipeStratum(
        metadata.recipe_id,
        metadata.recipe_version,
        getattr(metadata, "chosen_label_source", None),
        getattr(metadata, "rejected_label_source", None),
        getattr(metadata, "eligibility_source", None),
    )


def _distribution(values: list[float]) -> DistributionStats:
    return DistributionStats(
        count=len(values),
        mean=statistics.mean(values),
        median=statistics.median(values),
        min=min(values),
        max=max(values),
        stdev=statistics.stdev(values) if len(values) > 1 else 0.0,
    )


def _prompt_text(prompt: object) -> str:
    if isinstance(prompt, str):
        return prompt
    return json.dumps(prompt, ensure_ascii=False, sort_keys=True)


def _row_id(row: DPOPair | SFTSample) -> str:
    if isinstance(row, DPOPair):
        return (
            f"{row.metadata.chosen_completion_id}>{row.metadata.rejected_completion_id}"
        )
    return row.metadata.completion_id


def _duplicate_report(
    dataset: DatasetKind,
    stratum: _RecipeStratum,
    rows: list[DPOPair | SFTSample],
    max_examples: int,
) -> CrossSplitDuplicateReport:
    by_prompt: dict[str, dict[Split, list[DPOPair | SFTSample]]] = defaultdict(
        lambda: {TRAIN: [], EVAL: []}
    )
    for row in rows:
        split = row.metadata.split
        if split in (TRAIN, EVAL):
            by_prompt[_prompt_text(row.prompt).strip().lower()][split].append(row)

    duplicates = sorted(
        key for key, splits in by_prompt.items() if splits[TRAIN] and splits[EVAL]
    )
    examples = []
    for key in duplicates[:max_examples]:
        train, evaluation = by_prompt[key][TRAIN], by_prompt[key][EVAL]
        examples.append(
            CrossSplitDuplicateExample(
                prompt=_prompt_text(train[0].prompt),
                train_count=len(train),
                eval_count=len(evaluation),
                train_row_ids=[_row_id(row) for row in train],
                eval_row_ids=[_row_id(row) for row in evaluation],
            )
        )
    return CrossSplitDuplicateReport(
        dataset=dataset,
        **asdict(stratum),
        duplicate_prompt_count=len(duplicates),
        examples=examples,
    )


def build_dataset_diagnostics(
    dpo_pairs: Iterable[DPOPair],
    sft_samples: Iterable[SFTSample],
    *,
    max_duplicate_examples: int = 5,
) -> DatasetDiagnostics:
    """Build diagnostics over already-projected DPO/SFT rows."""
    balance = []
    distributions = []
    duplicates = []
    for dataset, rows in (("dpo", dpo_pairs), ("sft", sft_samples)):
        groups: dict[_RecipeStratum, list[DPOPair | SFTSample]] = defaultdict(list)
        for row in rows:
            groups[_row_stratum(row)].append(row)
        metrics = (
            ("label_confidence", "confidence_margin")
            if dataset == "dpo"
            else ("label_confidence",)
        )
        for stratum, group in sorted(groups.items()):
            by_model = defaultdict(list)
            for row in group:
                by_model[row.metadata.source_model].append(row)
            models = sorted(by_model.items())
            balance.extend(
                ModelBalanceRow(
                    dataset=dataset, **asdict(stratum), model=model, rows=len(samples)
                )
                for model, samples in models
            )
            for metric in metrics:
                for model, samples in [("overall", group), *models]:
                    distributions.append(
                        ConfidenceDistributionRow(
                            dataset=dataset,
                            **asdict(stratum),
                            metric=metric,
                            model=model,
                            stats=_distribution(
                                [
                                    float(getattr(row.metadata, metric))
                                    for row in samples
                                ]
                            ),
                        )
                    )
            duplicates.append(
                _duplicate_report(dataset, stratum, group, max_duplicate_examples)
            )
    return DatasetDiagnostics(balance, distributions, duplicates)


def generate_dataset_diagnostics(
    store: FactStore,
    mirrors: MirrorManager,
    org_id: str,
    *,
    attributed_completion_policy: AttributedCompletionPolicy | None = None,
    dpo_policy: DPOPolicy | None = None,
    sft_policy: SFTPolicy | None = None,
    max_duplicate_examples: int = 5,
) -> DatasetDiagnostics:
    """Read facts, project DPO/SFT rows, and report dataset diagnostics."""
    with store.read_snapshot() as snapshot:
        inference_calls = snapshot.read_inference_calls(org_id, include_raw=False)
        inference_calls_by_id = {
            inference_fact_id(call): call for call in inference_calls
        }
        assembly = assemble_attributed_completions_result(
            snapshot, mirrors, org_id, attributed_completion_policy
        )
        attributed_completions = assembly.rows
        repository_context = assembly.repository_context
        dpo_policy = dpo_policy or DPOPolicy()
        dpo_rows = project_dpo(
            attributed_completions,
            inference_calls_by_id,
            dpo_policy,
            repository_context=repository_context,
        ).rows
        sft_rows = project_sft(
            attributed_completions,
            inference_calls_by_id,
            sft_policy,
            repository_context=repository_context,
        ).rows
        return build_dataset_diagnostics(
            dpo_rows, sft_rows, max_duplicate_examples=max_duplicate_examples
        )
