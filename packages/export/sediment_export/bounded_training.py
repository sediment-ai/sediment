# SPDX-License-Identifier: AGPL-3.0-or-later
"""Training orchestration over complete evidence groups and staged JSONL rows."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path
from types import ModuleType
from typing import Literal

from sediment_derive.inference_call import inference_model, inference_prompt_key
from sediment_derive.repository_identity import commit_sort_key

from . import diff_sft, dpo, sft
from ._record_storage import StagedRecords
from .derived_bundle import (
    BundleCapacityError,
    BundleLimits,
    BundleRecordStore,
    DerivedBundle,
    _validate_consistency,
)
from .jsonl import ExportRow
from .staged_rows import ExportRowStore


@dataclass(frozen=True)
class TrainingProjection:
    """Repeatable staged trainer rows and complete projector diagnostics."""

    rows: StagedRecords[ExportRow]
    skipped: Counter[str]
    remaining_bytes: int


class _CallIndex(Mapping[str, object]):
    """Map call IDs to staged positions without caching decoded Facts."""

    def __init__(
        self,
        records: StagedRecords[object],
        indices: dict[str, int],
        max_group_bytes: int,
    ) -> None:
        self.records = records
        self.indices = indices
        for index in range(len(records)):
            if records.record_bytes(index) > max_group_bytes:
                raise BundleCapacityError("training source exceeds group byte budget")

    def __len__(self) -> int:
        return len(self.indices)

    def __iter__(self) -> Iterator[str]:
        return iter(self.indices)

    def __getitem__(self, identifier: str) -> object:
        return self.records[self.indices[identifier]]


class _EvidenceGroups:
    """Record references and exact encoded-byte preflight for active groups."""

    def __init__(
        self, members: StagedRecords[object], calls: _CallIndex, max_bytes: int
    ) -> None:
        self.members, self.calls, self.max_bytes = members, calls, max_bytes
        self.call_ids: list[str] = []
        for index in range(len(members)):
            if members.record_bytes(index) > max_bytes:
                raise BundleCapacityError("training evidence exceeds group byte budget")
            self.call_ids.append(members[index].inference_call_id)

    def preflight(self, indices: Sequence[int]) -> None:
        total = sum(self.members.record_bytes(index) for index in indices)
        for call_id in {self.call_ids[index] for index in indices}:
            pos = self.calls.indices.get(call_id)
            if pos is not None:
                total += self.calls.records.record_bytes(pos)
        if total > self.max_bytes:
            raise BundleCapacityError("complete training group exceeds byte budget")

    def hydrate(self, indices: Sequence[int]) -> list[object]:
        self.preflight(indices)
        return [self.members[index] for index in indices]


def _bucket_digest(key: object) -> bytes:
    encoded = json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8", "surrogatepass"
    )
    return hashlib.sha256(encoded).digest()


def _dpo_groups(
    evidence: _EvidenceGroups, skipped: Counter[str]
) -> Iterator[list[int]]:
    # Keep exact small keys within a fixed allowance. Larger keys are
    # reconstructed from records for ties and ordering, never from digests.
    remaining = 1024 * 1024
    keys: dict[int, tuple] = {}
    representatives: list[int] = []
    buckets: list[list[int]] = []
    digest_groups: defaultdict[bytes, list[int]] = defaultdict(list)

    def key_at(index: int) -> tuple[object, ...]:
        if index in keys:
            return keys[index]
        call = evidence.calls[evidence.call_ids[index]]
        member = evidence.members[index]
        return member.org_id, inference_model(call), inference_prompt_key(call)

    for index in range(len(evidence.members)):
        evidence.preflight([index])
        local_skipped: Counter[str] = Counter()
        candidates, conversations, failures = dpo._bucket_candidates(
            [evidence.members[index]], evidence.calls, local_skipped
        )
        del conversations, failures
        if not candidates:
            skipped.update(local_skipped)
            continue
        key = next(iter(candidates))
        digest = _bucket_digest(key)
        group = next(
            (c for c in digest_groups[digest] if key_at(representatives[c]) == key),
            None,
        )
        if group is None:
            group = len(buckets)
            buckets.append([])
            representatives.append(index)
            size = sum(sys.getsizeof(part) for part in (key, *key, *key[2]))
            if size <= remaining:
                keys[index] = key
                remaining -= size
            digest_groups[digest].append(group)
        buckets[group].append(index)
        del candidates, key

    def compare(left: int, right: int) -> int:
        left_key, right_key = (
            key_at(representatives[left]),
            key_at(representatives[right]),
        )
        return (left_key > right_key) - (left_key < right_key)

    for group in sorted(range(len(buckets)), key=cmp_to_key(compare)):
        yield buckets[group]


@dataclass(frozen=True)
class _ObjectiveSpec:
    owner: ModuleType
    project: Callable[..., object]
    group: Callable[[_EvidenceGroups, Counter[str]], Iterator[list[int]]]
    needs_mirrors: bool = False
    sort_rows: bool = False


def _sft_groups(
    evidence: _EvidenceGroups, _skipped: Counter[str]
) -> Iterator[list[int]]:
    groups: defaultdict[str, list[int]] = defaultdict(list)
    for index, call_id in enumerate(evidence.call_ids):
        groups[call_id].append(index)
    for key in sorted(groups):
        yield groups[key]


def _diff_sft_groups(
    evidence: _EvidenceGroups, skipped: Counter[str]
) -> Iterator[list[int]]:
    groups: defaultdict[object, list[int]] = defaultdict(list)
    for index in range(len(evidence.members)):
        row = evidence.members[index]
        if row.abandonment is not None:
            skipped["abandoned"] += 1
            continue
        groups[diff_sft._group_key(row)[1]].append(index)
    for key in sorted(groups, key=commit_sort_key):
        yield groups[key]


_OBJECTIVES: dict[str, _ObjectiveSpec] = {
    "sft": _ObjectiveSpec(sft, sft.project_sft, _sft_groups),
    "dpo": _ObjectiveSpec(dpo, dpo.project_dpo, _dpo_groups),
    "diff-sft": _ObjectiveSpec(
        diff_sft,
        diff_sft.project_diff_sft,
        _diff_sft_groups,
        needs_mirrors=True,
        sort_rows=True,
    ),
}


def _stage_population(
    values: Sequence[object], stage: BundleRecordStore, name: str
) -> StagedRecords[object]:
    if isinstance(values, StagedRecords):
        return values
    records = stage.records(name)
    records.extend(values)
    return records.seal()


@contextmanager
def project_training_bundle(
    bundle: DerivedBundle,
    *,
    objective: Literal["sft", "dpo", "diff-sft"],
    policy: sft.SFTPolicy | dpo.DPOPolicy | diff_sft.DiffSFTPolicy | None = None,
    mirrors: object = None,
    limits: BundleLimits | None = None,
    temporary_parent: Path | None = None,
    max_group_bytes: int = 128 * 1024 * 1024,
) -> Iterator[TrainingProjection]:
    """Validate, project complete evidence groups, and yield unpublished rows."""
    spec = _OBJECTIVES.get(objective)
    if spec is None:
        raise ValueError("unsupported training objective")
    if type(max_group_bytes) is not int or max_group_bytes <= 0:
        raise ValueError("max_group_bytes must be a positive integer")
    if spec.needs_mirrors and mirrors is None:
        raise ValueError("diff-SFT requires a MirrorManager")
    owners = {
        records._owner
        for records in (
            bundle.inference_calls,
            bundle.rollouts,
            bundle.attributed_completions,
        )
        if isinstance(records, StagedRecords)
    }
    context, positions = _validate_consistency(bundle, decoded=False)
    with (
        BundleRecordStore(
            limits=limits, temporary_parent=temporary_parent, private=True
        ) as inputs,
        ExportRowStore(limits=limits, temporary_parent=temporary_parent) as stage,
    ):
        # Count each live input stage once, including offline witnesses.
        inputs._reserve(sum(owner._bytes for owner in owners))
        calls = _CallIndex(
            _stage_population(bundle.inference_calls, inputs, "inference_calls"),
            positions,
            max_group_bytes,
        )
        members = _stage_population(
            bundle.attributed_completions, inputs, "attributed_completions"
        )
        stage._reserve(inputs._bytes)
        evidence = _EvidenceGroups(members, calls, max_group_bytes)
        skipped: Counter[str] = Counter()
        rows = stage.records("rows")
        order_keys: list[tuple[str, str, int]] = []
        extra_args = (mirrors, policy) if spec.needs_mirrors else (policy,)
        for indices in spec.group(evidence, skipped):
            projection = spec.project(
                evidence.hydrate(indices),
                calls,
                *extra_args,
                repository_context=context,
            )
            skipped.update(projection.skipped)
            for sample in projection.rows:
                if spec.sort_rows:
                    order_keys.append(
                        (
                            sample.metadata.completion_id,
                            sample.metadata.commit_sha,
                            len(rows),
                        )
                    )
                rows.append(spec.owner.to_export_rows([sample])[0])
            del projection
        rows.seal(
            order=[idx for _, _, idx in sorted(order_keys)] if spec.sort_rows else None
        )
        yield TrainingProjection(
            rows, skipped, stage.limits.max_staging_bytes - rows.encoded_bytes
        )
