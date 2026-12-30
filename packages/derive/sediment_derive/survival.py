# SPDX-License-Identifier: AGPL-3.0-or-later
"""Derive retention and Fate from visible edit parts, independently of vendor telemetry."""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, NamedTuple

from sediment_core import (
    AgentHarness,
    CallRef,
    CallRefKind,
    DeveloperDecision,
    EditObservation,
    NonEmptyId,
    OrgId,
    VendorRetentionMetric,
    VendorRetentionObservation,
)

from .provenance import Provenance
from .survival_scoring import RETENTION_SCORER_VERSION, reading_evidence, score_edit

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
    # Version 4 requires evidence of file presence for empty writes.
    policy_version: str = "4"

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


FateSkipReason = Literal[
    "scorer_error", "invalid_score", "ambiguous_snapshot", "unknown_edit"
]
type _CallKey = tuple[OrgId, AgentHarness, CallRef]
type _FileKey = tuple[OrgId, AgentHarness, str, str]
type _Scorer = Callable[[str, str], float]


def _edit_path_key(path: str) -> str:
    """Normalize separators and dot components without resolving symlinks."""
    path = path.replace("\\", "/")
    prefix = "/" if path.startswith("/") else ""
    return prefix + "/".join(part for part in path.split("/") if part not in ("", "."))


def _absolute(path: str) -> bool:
    return path.startswith("/") or path[1:3] == ":/"


def _file_key(item: EditObservation, path: str) -> _FileKey:
    return item.org_id, item.agent_harness, item.session_id, path


type _AliasKey = tuple[OrgId, AgentHarness, CallRef, str]


def _path_aliases(items: list[EditObservation]) -> dict[_AliasKey, str]:
    """An unrelated call cannot change the file identity of this edit."""
    paths: dict[_CallKey, set[str]] = defaultdict(set)
    for item in items:
        paths[item.org_id, item.agent_harness, item.call_ref].add(
            _edit_path_key(item.file_path)
        )
    aliases = {}
    for key, names in paths.items():
        absolute = {name for name in names if _absolute(name)}
        relative = names - absolute
        if not relative:
            continue
        for path in absolute:
            for i, char in enumerate(path):
                if char == "/" and (suffix := path[i + 1 :]) in relative:
                    alias = (*key, suffix)
                    if aliases.setdefault(alias, path) != path:
                        aliases[alias] = suffix
    return aliases


class EditPartKey(NamedTuple):
    org_id: OrgId
    agent_harness: AgentHarness
    call_ref: CallRef
    file_path: str
    edit_part_index: int | None


@dataclass(frozen=True)
class SnapshotAudit:
    """Visible and selected source IDs for one part, without captured content."""

    key: EditPartKey
    observation_ids: tuple[NonEmptyId, ...]
    selected_id: NonEmptyId | None


@dataclass(frozen=True)
class _Snapshot:
    """One visible part, including every reading and any unresolved latest tie."""

    key: EditPartKey
    observation_ids: tuple[NonEmptyId, ...]
    latest: tuple[EditObservation, ...]
    selected: EditObservation | None

    def audit(self) -> SnapshotAudit:
        return SnapshotAudit(
            self.key,
            self.observation_ids,
            self.selected.observation_id if self.selected is not None else None,
        )


def _same_reading(a: EditObservation, b: EditObservation) -> bool:
    """Compare only evidence used for scoring or the external window."""
    return (
        a.occurred_at.astimezone(UTC) == b.occurred_at.astimezone(UTC)
        and reading_evidence(a) == reading_evidence(b)
        and a.tool_name == b.tool_name
        and a.operation == b.operation
        and a.applied_text == b.applied_text
        and a.removed_text == b.removed_text
        and a.observed_file_text == b.observed_file_text
        and a.context_before == b.context_before
        and a.context_after == b.context_after
        and a.context_coverage == b.context_coverage
        and a.external_lines_added == b.external_lines_added
        and a.external_lines_removed == b.external_lines_removed
        and a.ingest_transformations == b.ingest_transformations
    )


def _instant(item: EditObservation) -> tuple[bool, datetime]:
    observed = item.observed_at or datetime.min.replace(tzinfo=UTC)
    return item.observed_at is not None, observed.astimezone(UTC)


def _snapshots(observations: Iterable[EditObservation]) -> list[_Snapshot]:
    """Receipts and Quarantine determine input visibility. Only source time orders it."""
    items = list(observations)
    aliases = _path_aliases(items)
    groups: dict[EditPartKey, list[EditObservation]] = defaultdict(list)
    for item in items:
        path = _edit_path_key(item.file_path)
        path = aliases.get((item.org_id, item.agent_harness, item.call_ref, path), path)
        key = EditPartKey(
            item.org_id, item.agent_harness, item.call_ref, path, item.edit_part_index
        )
        groups[key].append(item)

    snapshots = []
    for key, readings in groups.items():
        newest = max(map(_instant, readings))
        latest = tuple(
            sorted(
                (item for item in readings if _instant(item) == newest),
                key=lambda item: item.observation_id,
            )
        )
        ids = tuple(sorted({item.observation_id for item in readings}))
        first = latest[0]
        compatible = all(_same_reading(first, other) for other in latest[1:])
        snapshots.append(_Snapshot(key, ids, latest, first if compatible else None))
    return sorted(
        snapshots,
        key=lambda part: (
            part.key[:-1],
            -1 if part.key.edit_part_index is None else part.key.edit_part_index,
        ),
    )


def latest_snapshots(observations: Iterable[EditObservation]) -> list[EditObservation]:
    """Return compatible latest observations, excluding unresolved ties."""
    return [
        item for part in _snapshots(observations) if (item := part.selected) is not None
    ]


def _score(part: _Snapshot, scorer: _Scorer, skipped: Counter[str]) -> float | None:
    item = part.selected
    if item is None:
        skipped["ambiguous_snapshot"] += 1
        return None
    extra = {"org_id": item.org_id, "observation_id": item.observation_id}
    try:
        score = score_edit(item, scorer)
    except Exception:
        skipped["scorer_error"] += 1
        logger.warning("edit_retention_scorer_error", extra=extra, exc_info=True)
        return None
    if score is None:
        skipped["unknown_edit"] += 1
        return None
    if (
        not isinstance(score, (int, float))
        or isinstance(score, bool)
        or not math.isfinite(score)
    ):
        skipped["invalid_score"] += 1
        logger.warning("edit_retention_invalid_score", extra=extra)
        return None
    return max(0.0, min(1.0, float(score)))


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
    parts = _snapshots(observations)
    external_totals = _external_totals(parts)
    for part in parts:
        score = _score(part, scorer, result.skipped)
        observation = part.selected
        if score is None or observation is None:
            continue
        if score <= policy.deleted_max:
            fate = EditFate.DELETED
        elif score >= policy.unmodified_min:
            fate = EditFate.UNMODIFIED
        else:
            fate = EditFate.PARTIALLY_MODIFIED
        totals = external_totals.get(part.key[:4])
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


def _participates_in_external_timeline(observation: EditObservation) -> bool:
    """Only cell edits are outside the file timeline. Missing counts break it."""
    return observation.tool_name != "NotebookEdit"


type _WindowKey = tuple[OrgId, AgentHarness, CallRef, str]


def external_lines_after(
    observations: list[EditObservation],
) -> dict[_WindowKey, tuple[int, int]]:
    """Sum covered external windows from each call to Session end, once per file."""
    return _external_totals(_snapshots(observations))


def external_windows(observations: Iterable[EditObservation]) -> list[EditObservation]:
    """One representative per covered or uncovered file window, for reporting."""
    return list(_windows(_snapshots(observations)).values())


def _windows(parts: list[_Snapshot]) -> dict[_WindowKey, EditObservation]:
    """MultiEdit shares a window. Prefer the first covered part, in part order."""
    windows: dict[_WindowKey, EditObservation] = {}
    for part in parts:
        item = part.selected
        if item is None or not _participates_in_external_timeline(item):
            continue
        key = part.key[:4]
        previous = windows.get(key)
        if previous is None or (
            (
                previous.external_lines_added is None
                or previous.external_lines_removed is None
            )
            and item.external_lines_added is not None
            and item.external_lines_removed is not None
        ):
            windows[key] = item
    return windows


def _external_totals(parts: list[_Snapshot]) -> dict[_WindowKey, tuple[int, int]]:
    # A call that used both spellings can link later windows on the same file.
    # Never use these Session-wide links to attach a decision to an edit.
    aliases: dict[_FileKey, str] = {}
    for part in parts:
        path = part.key.file_path
        if not _absolute(path):
            continue
        for item in part.latest:
            relative = _edit_path_key(item.file_path)
            if relative != path:
                alias = _file_key(item, relative)
                if aliases.setdefault(alias, path) != path:
                    aliases[alias] = relative

    def timeline(item: EditObservation, path: str) -> _FileKey:
        key = _file_key(item, path)
        return _file_key(item, aliases.get(key, path))

    # A conflicting window is a coverage gap. Never bridge it by dropping the part.
    gaps: dict[_FileKey, tuple[datetime, CallRef]] = {}
    for part in parts:
        if part.selected is None:
            for item in part.latest:
                if _participates_in_external_timeline(item):
                    key = timeline(item, part.key.file_path)
                    instant = item.occurred_at.astimezone(UTC), item.call_ref
                    gaps[key] = max(gaps.get(key, instant), instant)

    totals: dict[_WindowKey, tuple[int, int]] = {}
    tails: dict[_FileKey, tuple[int, int]] = {}
    for window, item in sorted(
        _windows(parts).items(),
        key=lambda pair: (pair[1].occurred_at.astimezone(UTC), pair[1].call_ref),
        reverse=True,
    ):
        key = timeline(item, window[-1])
        instant = item.occurred_at.astimezone(UTC), item.call_ref
        if key in gaps and instant <= gaps[key]:
            continue
        if item.external_lines_added is None or item.external_lines_removed is None:
            gaps[key] = instant
            continue
        added, removed = tails.get(key, (0, 0))
        tails[key] = totals[window] = (
            added + item.external_lines_added,
            removed + item.external_lines_removed,
        )
    return totals


# Only ``edit_observation`` covers the whole edit and can grant eligibility.
RetentionSource = Literal[
    "edit_observation", "partial_edit_observation", "vendor_retention"
]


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


@dataclass(frozen=True)
class EditRetentionResult:
    """Separate derived scores, vendor measurements and the visible snapshot audit."""

    derived: dict[NonEmptyId, EditRetention]
    # The mean of the known parts, when others are unknown or missing.
    partial: dict[NonEmptyId, EditRetention]
    vendor: dict[NonEmptyId, EditRetention]
    snapshots: tuple[SnapshotAudit, ...]
    skipped: Counter[str]
    unmatched_decisions: int
    provenance: Provenance

    def attached(self) -> dict[NonEmptyId, EditRetention]:
        """The score each decision carries into a row.

        A complete derived score stands. Otherwise the lower of the partial and
        vendor scores does, so missing evidence cannot hide a known revert.
        """
        scores = dict(self.vendor)
        for identifier, item in self.partial.items():
            held = scores.get(identifier)
            if held is None or item.edit_retention_score <= held.edit_retention_score:
                scores[identifier] = item
        return scores | self.derived


def _match_path(path: str, candidates: set[str]) -> str | None:
    if path in candidates:
        return path
    if _absolute(path):
        return max(
            (
                name
                for name in candidates
                if not _absolute(name) and path.endswith("/" + name)
            ),
            key=len,
            default=None,
        )
    matches = [
        name for name in candidates if _absolute(name) and name.endswith("/" + path)
    ]
    return matches[0] if len(matches) == 1 else None


def _decision_path(path: str, siblings: set[str], files: set[str]) -> str | None:
    # Require the match in both directions. A basename cannot also claim a
    # sibling's more specific path, or pool observations from two directories.
    match = _match_path(path, files)
    return match if match and _match_path(match, siblings) == path else None


def _complete_reading(parts: list[_Snapshot]) -> bool:
    """A visible prefix or a mixture of file readings cannot prove a whole edit."""
    first = parts[0].selected
    if first is None:
        return False
    evidence = reading_evidence(first)
    if first.edit_part_index is None:
        return (
            len(parts) == 1
            and first.tool_name != "MultiEdit"
            and (evidence is None or evidence[0] == 1)
        )
    if evidence is None or evidence[0] != len(parts):
        return False
    common_ids = {item.source_event_id for item in parts[0].latest}
    for index, part in enumerate(parts):
        item = part.selected
        if (
            item is None
            or item.edit_part_index != index
            or _instant(item) != _instant(first)
            or item.occurred_at.astimezone(UTC) != first.occurred_at.astimezone(UTC)
            or item.tool_name != first.tool_name
            or item.observed_file_text != first.observed_file_text
            or reading_evidence(item) != evidence
        ):
            return False
        common_ids.intersection_update(other.source_event_id for other in part.latest)
        if not common_ids:
            return False
    return True


def derive_edit_retention_result(
    decisions: Iterable[DeveloperDecision],
    observations: Iterable[EditObservation],
    scorer: _Scorer,
    vendor_observations: Iterable[VendorRetentionObservation] = (),
    *,
    quarantine_revision: int = 0,
) -> EditRetentionResult:
    """Score already visible Facts once per part. Keep partial decisions separate."""
    parts = _snapshots(observations)
    skipped: Counter[str] = Counter()
    by_call: dict[_CallKey, dict[str, list[_Snapshot]]] = defaultdict(
        lambda: defaultdict(list)
    )
    vendors: dict[_CallKey, dict[str, list[VendorRetentionObservation]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for part in parts:
        by_call[part.key[:3]][part.key.file_path].append(part)
    for item in vendor_observations:
        vendors[item.org_id, item.agent_harness, item.call_ref][
            _edit_path_key(item.file_path)
        ].append(item)

    unmatched = 0
    grouped: dict[_CallKey, dict[str, list[DeveloperDecision]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for decision in decisions:
        if decision.call_ref is not None and decision.file_path:
            key = decision.org_id, decision.agent_harness, decision.call_ref
            grouped[key][_edit_path_key(decision.file_path)].append(decision)
        elif decision.verdict_kind.applied:
            unmatched += 1

    derived: dict[str, EditRetention] = {}
    partial: dict[str, EditRetention] = {}
    vendor: dict[str, EditRetention] = {}
    for key, paths in grouped.items():
        siblings = set(paths)
        files = by_call.get(key, {})
        measurements = vendors.get(key, {})
        names = set(files)
        vendor_names = set(measurements)
        for path, group in paths.items():
            ids = [d.decision_id for d in group if d.verdict_kind.applied]
            if not ids:
                continue
            vendor_path = _decision_path(path, siblings, vendor_names)
            if vendor_path is not None and (
                grade := _vendor_score(measurements[vendor_path])
            ):
                for identifier in ids:
                    vendor[identifier] = EditRetention(
                        identifier, grade[0], "vendor_retention", grade[1]
                    )
            matched = _decision_path(path, siblings, names)
            if matched is None:
                unmatched += len(ids)
                continue
            selected = files[matched]
            scores = [_score(part, scorer, skipped) for part in selected]
            known = [
                (part, score)
                for part, score in zip(selected, scores, strict=True)
                if score is not None
            ]
            if not known:
                continue
            complete = len(known) == len(selected)
            if complete and not _complete_reading(selected):
                skipped["incomplete_parts"] += 1
                complete = False
            score = math.fsum(value for _, value in known) / len(known)
            evidence = tuple(
                sorted({oid for part, _ in known for oid in part.observation_ids})
            )
            source: RetentionSource = (
                "edit_observation" if complete else "partial_edit_observation"
            )
            target = derived if complete else partial
            for identifier in ids:
                target[identifier] = EditRetention(identifier, score, source, evidence)

    return EditRetentionResult(
        derived,
        partial,
        vendor,
        tuple(part.audit() for part in parts),
        skipped,
        unmatched,
        Provenance(RETENTION_SCORER_VERSION, quarantine_revision),
    )


def derive_edit_retention(
    decisions: Iterable[DeveloperDecision],
    observations: Iterable[EditObservation],
    scorer: _Scorer,
) -> dict[str, EditRetention]:
    """Return only complete derived scores. Use the result API for the other sources."""
    return derive_edit_retention_result(decisions, observations, scorer).derived
