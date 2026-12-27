# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Edit retention — a pure Derivation over EditObservation and
VendorRetentionObservation Facts (ADR 0007).

The client ships ``applied_text`` and ``observed_file_text`` as an
:class:`EditObservation` fact; the edit retention score is computed here, at
read time, by a caller-supplied
scorer — so the metric stays a re-derivable policy choice, never frozen into
captured facts (ADR 0001). The chosen scorer is ``four_gram_containment``
(``survival_scoring`` — containment-shaped, per the contract below); it plugs
in as the ``scorer`` argument.

Nothing is persisted, and no Fact is copied to hold a score. A vendor's own
score stands for the edits that it measured, because Sediment can't recompute
it. An edit with several observations is scored on its latest one.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, TypeVar

from sediment_core import (
    AgentHarness,
    CallRef,
    CallRefKind,
    DeveloperDecision,
    EditObservation,
    EditOperation,
    NonEmptyId,
    OrgId,
    VendorRetentionMetric,
    VendorRetentionObservation,
)

from .provenance import Provenance

logger = logging.getLogger("sediment.derive.survival")


class EditFate(StrEnum):
    """The categorical final Fate of one applied edit."""

    DELETED = "deleted"
    PARTIALLY_MODIFIED = "partially_modified"
    UNMODIFIED = "unmodified"


@dataclass(frozen=True)
class FatePolicy:
    """Versioned thresholds for mapping edit retention to Fate."""

    deleted_max: float = 0.1
    unmodified_min: float = 0.9
    # Version 2 scores the latest of an edit's observations.
    policy_version: str = "2"

    def __post_init__(self) -> None:
        for name in ("deleted_max", "unmodified_min"):
            value = getattr(self, name)
            if not isinstance(value, int | float) or isinstance(value, bool):
                raise ValueError(f"FatePolicy.{name} must be a number")
            if not math.isfinite(value):
                raise ValueError(f"FatePolicy.{name} must be finite")
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"FatePolicy.{name} must be in [0.0, 1.0]")
        if self.deleted_max >= self.unmodified_min:
            raise ValueError("FatePolicy.deleted_max must be less than unmodified_min")
        if not isinstance(self.policy_version, str) or not self.policy_version.strip():
            raise ValueError("FatePolicy.policy_version must be non-empty")


@dataclass(frozen=True)
class Fate:
    """The derived final Fate of one Edit observation."""

    observation_id: NonEmptyId
    org_id: OrgId
    agent_harness: AgentHarness
    session_id: NonEmptyId
    call_ref_kind: CallRefKind
    call_ref_id: NonEmptyId
    score: float
    fate: EditFate
    external_lines_added: int | None
    external_lines_removed: int | None
    provenance: Provenance


FateSkipReason = Literal["scorer_error", "invalid_score", "unsupported_operation"]


def latest_snapshots(observations: Iterable[EditObservation]) -> list[EditObservation]:
    """Keep the last observation of each edit part, in the supplied order.

    ``observed_at`` decides, never receipt order. An observation without one
    says only that it happened, so any dated observation supersedes it. The
    Fact ID breaks a tie.
    """
    observations = list(observations)
    latest: dict[tuple, tuple[bool, datetime, str]] = {}

    def part(item: EditObservation) -> tuple:
        return (
            item.org_id,
            item.agent_harness,
            item.call_ref,
            item.file_path,
            item.edit_part_index,
        )

    def order(item: EditObservation) -> tuple[bool, datetime, str]:
        observed = item.observed_at or datetime.min.replace(tzinfo=UTC)
        return (
            item.observed_at is not None,
            observed.astimezone(UTC),
            item.observation_id,
        )

    for item in observations:
        key = part(item)
        latest[key] = max(latest.get(key, order(item)), order(item))
    seen: set[str] = set()
    selected: list[EditObservation] = []
    for item in observations:
        if order(item) == latest[part(item)] and item.observation_id not in seen:
            seen.add(item.observation_id)
            selected.append(item)
    return selected


@dataclass
class FateResult:
    """Deterministically ordered Fates and closed Derivation skips."""

    fates: list[Fate] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    provenance: Provenance = field(
        default_factory=lambda: Provenance(
            policy_version=FatePolicy().policy_version,
            quarantine_revision=0,
        )
    )


def derive_fates(
    observations: Iterable[EditObservation],
    scorer: Callable[[str, str], float],
    policy: FatePolicy | None = None,
    *,
    quarantine_revision: int = 0,
) -> list[Fate]:
    """Derive and return only the deterministically ordered Fate list."""

    return derive_fate_result(
        observations,
        scorer,
        policy,
        quarantine_revision=quarantine_revision,
    ).fates


def derive_fate_result(
    observations: Iterable[EditObservation],
    scorer: Callable[[str, str], float],
    policy: FatePolicy | None = None,
    *,
    quarantine_revision: int = 0,
) -> FateResult:
    """Derive one final Fate per edit part, from its latest observation."""

    policy = policy or FatePolicy()
    provenance = Provenance(
        policy_version=policy.policy_version,
        quarantine_revision=quarantine_revision,
    )
    result = FateResult(provenance=provenance)
    observations = latest_snapshots(observations)
    external_totals = external_lines_after(observations)

    for observation in observations:
        if observation.operation is EditOperation.DELETE:
            result.skipped["unsupported_operation"] += 1
            logger.warning(
                "fate_unsupported_operation",
                extra={
                    "org_id": observation.org_id,
                    "observation_id": observation.observation_id,
                    "operation": observation.operation.value,
                },
            )
            continue
        try:
            raw_score = scorer(
                observation.applied_text,
                observation.observed_file_text,
            )
        except Exception:
            result.skipped["scorer_error"] += 1
            logger.warning(
                "fate_scorer_error",
                extra={
                    "org_id": observation.org_id,
                    "observation_id": observation.observation_id,
                },
                exc_info=True,
            )
            continue

        if (
            not isinstance(raw_score, int | float)
            or isinstance(raw_score, bool)
            or not math.isfinite(raw_score)
        ):
            result.skipped["invalid_score"] += 1
            logger.warning(
                "fate_scorer_invalid_score",
                extra={
                    "org_id": observation.org_id,
                    "observation_id": observation.observation_id,
                },
            )
            continue

        score = max(0.0, min(1.0, float(raw_score)))
        if score <= policy.deleted_max:
            fate = EditFate.DELETED
        elif score >= policy.unmodified_min:
            fate = EditFate.UNMODIFIED
        else:
            fate = EditFate.PARTIALLY_MODIFIED
        totals = external_totals.get(
            (
                observation.org_id,
                observation.agent_harness,
                observation.call_ref,
                observation.file_path,
            )
        )
        result.fates.append(
            Fate(
                observation_id=observation.observation_id,
                org_id=observation.org_id,
                agent_harness=observation.agent_harness,
                session_id=observation.session_id,
                call_ref_kind=observation.call_ref_kind,
                call_ref_id=observation.call_ref_id,
                score=score,
                fate=fate,
                external_lines_added=totals[0] if totals is not None else None,
                external_lines_removed=totals[1] if totals is not None else None,
                provenance=provenance,
            )
        )

    result.fates.sort(
        key=lambda item: (
            item.org_id,
            item.agent_harness,
            item.session_id,
            item.call_ref_kind,
            item.call_ref_id,
            item.observation_id,
        )
    )
    return result


def _timeline_slot_key(observation: EditObservation) -> tuple[CallRef, str]:
    """One external-delta window per tool call per file.

    MultiEdit parts share a call reference and ``file_path`` and one PreToolUse
    window; collapsing them prevents the same counts from tiling the file
    timeline more than once.
    """
    return (observation.call_ref, observation.file_path)


def _participates_in_external_timeline(observation: EditObservation) -> bool:
    """NotebookEdit, and MultiEdit without counts, never open or close a window."""
    tool_name = observation.tool_name
    missing_counts = (
        observation.external_lines_added is None
        or observation.external_lines_removed is None
    )
    if tool_name == "NotebookEdit":
        return False
    if tool_name == "MultiEdit" and missing_counts:
        return False
    return not (
        tool_name is None and observation.edit_part_index is not None and missing_counts
    )


def _file_timeline(observations: list[EditObservation]) -> list[EditObservation]:
    """Keep-first deterministic representative per call and file, preferring counts."""
    ordered = sorted(
        observations,
        key=lambda o: (
            o.occurred_at.astimezone(UTC),
            o.call_ref,
            -1 if o.edit_part_index is None else o.edit_part_index,
            o.observation_id,
        ),
    )
    representatives: dict[tuple[CallRef, str], EditObservation] = {}
    for observation in ordered:
        if not _participates_in_external_timeline(observation):
            continue
        key = _timeline_slot_key(observation)
        existing = representatives.get(key)
        if existing is None:
            representatives[key] = observation
            continue
        existing_covered = (
            existing.external_lines_added is not None
            and existing.external_lines_removed is not None
        )
        incoming_covered = (
            observation.external_lines_added is not None
            and observation.external_lines_removed is not None
        )
        if not existing_covered and incoming_covered:
            representatives[key] = observation
    return sorted(
        representatives.values(),
        key=lambda o: (
            o.occurred_at.astimezone(UTC),
            o.call_ref,
            -1 if o.edit_part_index is None else o.edit_part_index,
            o.observation_id,
        ),
    )


def external_lines_after(
    observations: list[EditObservation],
) -> dict[tuple[str, str, CallRef, str], tuple[int, int]]:
    """Lines changed by something other than the agent, per edit, from that
    edit to session end.

    Keyed by ``(org_id, agent_harness, call_ref, file_path)``. Each :class:`EditObservation` carries the counts for its
    *own* window, which closes at the agent's next edit of that file. A pair's
    ``edit_retention_score``, though, is measured against the file at session end,
    so what bears on it is every window from that edit onward: this sums
    them per file. MultiEdit parts share one window under the same
    call and file and collapse to one timeline slot before the sum.
    NotebookEdit observations, and MultiEdit observations that shipped without
    counts, are omitted from the timeline so they never hole Edit/Write windows
    on the same path.

    A drop with lines here did not come from the agent revising itself —
    that is the disambiguation the edit retention score cannot make alone. It does
    *not* claim a human: a formatter, a linter, a watcher, or a rebase all
    land in the same counts, and grading that is a policy question for the
    consumer.

    Coverage is all-or-nothing per tail: an entry appears only when every
    window from the edit to session end carries counts. One unobserved
    window in the chain and the total would understate by an unknown amount,
    so it is omitted instead — absent, never a guessed sum (AGENTS.md).

    Pure and order-independent: observations are ordered by
    ``(occurred_at, call_ref, edit_part_index)``, never by ingest or read order
    (ADR 0001, non-negotiable rule 2).
    """
    by_file: dict[tuple[str, str, str, str], list[EditObservation]] = defaultdict(list)
    for o in latest_snapshots(observations):
        by_file[(o.org_id, o.agent_harness, o.session_id, o.file_path)].append(o)
    out: dict[tuple[str, str, CallRef, str], tuple[int, int]] = {}
    for group in by_file.values():
        ordered = _file_timeline(group)
        added = removed = 0
        covered = True
        # Walk the tail backwards: each edit's total is its own window plus
        # everything after it, and coverage fails forward from the first gap.
        for o in reversed(ordered):
            if o.external_lines_added is None or o.external_lines_removed is None:
                covered = False
                continue
            if not covered:
                continue
            added += o.external_lines_added
            removed += o.external_lines_removed
            out[(o.org_id, o.agent_harness, o.call_ref, o.file_path)] = added, removed
    return out


def _edit_path_key(path: str) -> str:
    """Slash-normalize a path so Windows and POSIX spellings compare equal."""
    return path.replace("\\", "/")


def _edit_paths_equal(left: str, right: str) -> bool:
    """True when paths are equal after slash normalization."""
    return bool(left) and bool(right) and _edit_path_key(left) == _edit_path_key(right)


def _edit_paths_match(left: str, right: str) -> bool:
    """True when two edit paths name the same file under absolute/relative forms.

    Codex decisions carry the relative V4A marker path; SessionEnd observations
    often resolve that path against the Session cwd. Slash-normalized equality
    covers Claude Code, pi, and Windows separators; a trailing path-component
    match covers Codex absolute vs relative spellings.
    """
    if not left or not right:
        return False
    a = _edit_path_key(left)
    b = _edit_path_key(right)
    if a == b:
        return True
    return a.endswith("/" + b) or b.endswith("/" + a)


_EditFactT = TypeVar("_EditFactT", EditObservation, VendorRetentionObservation)


def _observations_for_decision(
    candidates: list[_EditFactT],
    decision_path: str | None,
    sibling_paths: frozenset[str],
) -> list[_EditFactT]:
    """All observations that join a decision under one call reference and path.

    Path selection prefers slash-normalized equality, then the most-specific
    trailing-path match among sibling decision paths. MultiEdit parts that
    share the selected path all return so their scores can average.
    """
    if not candidates or decision_path is None:
        return []
    exact = [o for o in candidates if _edit_paths_equal(o.file_path, decision_path)]
    if exact:
        return exact

    decision_key = _edit_path_key(decision_path)

    def most_specific(obs_path: str) -> bool:
        if not _edit_paths_match(obs_path, decision_path):
            return False
        for sibling in sibling_paths:
            if _edit_paths_equal(sibling, decision_path):
                continue
            if _edit_paths_match(obs_path, sibling) and len(
                _edit_path_key(sibling)
            ) > len(decision_key):
                return False
        return True

    return [o for o in candidates if most_specific(o.file_path)]


RetentionSource = Literal["edit_observation", "vendor_retention"]


@dataclass(frozen=True)
class EditRetention:
    """The share of one decision's edit that was left, and what measured it."""

    decision_id: NonEmptyId
    edit_retention_score: float
    retention_source: RetentionSource
    # The Facts behind the score, in ID order.
    observation_ids: tuple[NonEmptyId, ...]


def _vendor_score(
    observations: list[VendorRetentionObservation],
) -> tuple[float, tuple[str, ...]] | None:
    """Take the lowest score across a vendor's windows, or None without one.

    The four-gram overlap grades the edit. A ``no_revert`` score of zero says
    that nothing of it stayed, whatever text overlaps.
    """
    used = [
        item
        for item in observations
        if item.metric_kind is VendorRetentionMetric.FOUR_GRAM_SYMMETRIC
        or item.score == 0.0
    ]
    if not used:
        return None
    return (
        min(item.score for item in used),
        tuple(sorted({item.retention_observation_id for item in used})),
    )


def _transcript_score(
    observations: list[EditObservation], scorer: Callable[[str, str], float]
) -> tuple[float, tuple[str, ...]] | None:
    """Average the finite part scores, or None when no part has one."""
    scores: list[float] = []
    ids: list[str] = []
    for item in observations:
        if item.operation is EditOperation.DELETE:
            continue
        score = scorer(item.applied_text, item.observed_file_text)
        if (
            not isinstance(score, (int, float))
            or isinstance(score, bool)
            or not math.isfinite(score)
        ):
            logger.warning(
                "edit_retention_scorer_non_finite",
                extra={"org_id": item.org_id, "observation_id": item.observation_id},
            )
            continue
        scores.append(max(0.0, min(1.0, float(score))))
        ids.append(item.observation_id)
    return (sum(scores) / len(scores), tuple(sorted(set(ids)))) if scores else None


def derive_edit_retention(
    decisions: Iterable[DeveloperDecision],
    observations: Iterable[EditObservation],
    scorer: Callable[[str, str], float],
    vendor_observations: Iterable[VendorRetentionObservation] = (),
) -> dict[str, EditRetention]:
    """Score each decision's edit, by decision ID, without changing any Fact.

    Observations join on organization, Agent harness and typed call reference,
    then on path: slash-normalized equality, else the most specific trailing
    match (a relative patch path against an absolute transcript path). A lone
    observation never attaches to an unmatched sibling decision. A decision
    without a reference or a path gets no score.

    A vendor's score stands. Otherwise ``scorer`` grades the latest observation
    of each part, clamped to ``[0.0, 1.0]``, and the parts average.

    Scorer contract (normative): ``applied_text`` is the tool's written text,
    often a snippet, while ``observed_file_text`` is the whole file or the
    addressed cell. The scorer must measure containment, never symmetric
    distance: a normalized edit distance scores a perfectly surviving 300-byte
    edit inside a 30 KB file at ~0.01.
    """
    type _Key = tuple[str, str, CallRef]

    decisions = list(decisions)
    by_call: dict[_Key, list[EditObservation]] = defaultdict(list)
    for item in latest_snapshots(observations):
        by_call[item.org_id, item.agent_harness, item.call_ref].append(item)
    vendor_by_call: dict[_Key, list[VendorRetentionObservation]] = defaultdict(list)
    for item in vendor_observations:
        vendor_by_call[item.org_id, item.agent_harness, item.call_ref].append(item)
    siblings: dict[_Key, set[str]] = defaultdict(set)
    for decision in decisions:
        if decision.call_ref is not None and decision.file_path is not None:
            siblings[decision.org_id, decision.agent_harness, decision.call_ref].add(
                decision.file_path
            )

    out: dict[str, EditRetention] = {}
    for decision in decisions:
        if decision.call_ref is None or not decision.verdict_kind.applied:
            continue
        key = (decision.org_id, decision.agent_harness, decision.call_ref)
        paths = frozenset(siblings.get(key, ()))
        source: RetentionSource = "vendor_retention"
        scored = _vendor_score(
            _observations_for_decision(
                vendor_by_call.get(key, []), decision.file_path, paths
            )
        )
        if scored is None:
            source = "edit_observation"
            scored = _transcript_score(
                _observations_for_decision(
                    by_call.get(key, []), decision.file_path, paths
                ),
                scorer,
            )
        if scored is not None:
            score, ids = scored
            out[decision.decision_id] = EditRetention(
                decision.decision_id, score, source, ids
            )
    return out
