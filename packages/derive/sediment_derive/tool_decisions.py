# SPDX-License-Identifier: AGPL-3.0-or-later
"""File-level Developer decisions from split tool-call evidence (ADR 0033).

Claude Code and Codex report a verdict and the tool's result as two events.
Each one is a Fact. This Derivation matches them, so a late result, a restart
or another API process changes nothing except which Facts are visible.

A verdict takes a result only from its own organization, verified source,
credential, harness, Session, tool and call reference, with a compatible user.
The producer's clock decides which of several results belongs to it. Receipt
order, local IDs and wall time decide nothing.
"""

from __future__ import annotations

import heapq
import json
import logging
import uuid
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from operator import itemgetter
from types import MappingProxyType
from typing import Literal, NamedTuple

from sediment_core import (
    AgentHarness,
    DeveloperDecision,
    InteractionMode,
    ToolCallObservation,
    ToolCallPhase,
)
from sediment_core.store import (
    TOOL_CALL_OBSERVATION_ROW_LIMIT,
    FactReader,
    OperationalReportLimitExceeded,
)

from .attachment import decision_order, drop_subsumed_pathless_decisions

logger = logging.getLogger(__name__)

ToolDecisionSkipReason = Literal[
    # No visible result follows a verdict that should have one.
    "missing_result",
    # Results that could all belong to the verdict disagree on the input.
    "conflicting_results",
    # Only another user's results follow the verdict.
    "incompatible_user",
    # The result names no file, for example without tool details enabled.
    "result_without_file",
    # The shell command isn't a proven patch.
    "not_an_edit",
    # No visible verdict could take this result.
    "unmatched_result",
]

# These tools run anything. Only a result that carries a patch proves an edit.
_SHELL_TOOLS = frozenset({(AgentHarness.CODEX, "exec_command")})
_DECISION_NAMESPACE = uuid.UUID("5b0a3a3e-3a52-5a0c-9f43-6d5d4ab6c1f7")


@dataclass(frozen=True)
class DecisionEvidence:
    """Decisions, the halves behind each derived one, and counted losses.

    ``observation_ids`` maps a derived decision's ID to its Tool-call
    observations, verdict first. Quarantine those to change the decision.
    """

    decisions: tuple[DeveloperDecision, ...]
    observation_ids: Mapping[str, tuple[str, ...]]
    skipped: Mapping[ToolDecisionSkipReason, int]


def _utc(value: datetime | None) -> datetime:
    assert value is not None
    return value.astimezone(UTC)


def _identity(decision: DeveloperDecision) -> tuple | None:
    """The dated natural key of ADR 0003, or None when the row has none."""
    if (
        decision.source_event_id is not None
        or decision.occurred_at is None
        or decision.call_ref is None
    ):
        return None
    return (
        decision.org_id,
        decision.agent_harness,
        decision.call_ref,
        decision.file_path,
        decision.verdict_kind,
        decision.interaction_mode,
        _utc(decision.occurred_at),
    )


def _decision_id(verdict: ToolCallObservation, path: str | None) -> str:
    """Name a keyed decision by its content, so every replay agrees on the ID.

    Nothing proves that two keyless verdicts are one event. Each keeps the ID
    of its own Fact.
    """
    if verdict.call_ref is None:
        return verdict.observation_id
    return str(
        uuid.uuid5(
            _DECISION_NAMESPACE,
            json.dumps(
                [
                    verdict.org_id,
                    verdict.agent_harness,
                    *verdict.call_ref,
                    path,
                    verdict.verdict_kind,
                    _utc(verdict.occurred_at).isoformat(),
                ]
            ),
        )
    )


def _decision(
    verdict: ToolCallObservation,
    result: ToolCallObservation | None,
    path: str | None,
    include_raw: bool,
) -> DeveloperDecision:
    raw: dict[str, object] = {}
    changes = [
        item.model_copy(update={"location": f"/raw/decision{item.location[4:]}"})
        for item in verdict.ingest_transformations
    ]
    if include_raw:
        raw = {"decision": verdict.raw, "result": None}
    if result is not None:
        changes += [
            item.model_copy(
                update={
                    "location": "/raw/tool_input"
                    if item.location == "/tool_input"
                    else f"/raw/result{item.location[4:]}"
                }
            )
            for item in result.ingest_transformations
        ]
        if include_raw:
            raw |= {"result": result.raw, "tool_input": result.tool_input}
    assert verdict.verdict_kind is not None
    return DeveloperDecision(
        decision_id=_decision_id(verdict, path),
        org_id=verdict.org_id,
        session_id=verdict.session_id,
        user_id=verdict.user_id or (result.user_id if result else None),
        agent_harness=verdict.agent_harness,
        verdict_kind=verdict.verdict_kind,
        interaction_mode=InteractionMode.AGENT,
        file_path=path,
        tool_name=verdict.tool_name,
        call_ref_kind=verdict.call_ref_kind,
        call_ref_id=verdict.call_ref_id,
        occurred_at=verdict.occurred_at,
        captured_at=max(
            (item.captured_at for item in (verdict, result) if item), key=_utc
        ),
        raw=raw,
        ingest_transformations=changes,
    )


class _Match(NamedTuple):
    result: ToolCallObservation | None
    reason: ToolDecisionSkipReason | None


class _Call:
    """The visible halves of one tool call, ordered by the producer's clock."""

    def __init__(self, halves: Sequence[ToolCallObservation]) -> None:
        results = [item for item in halves if item.phase is ToolCallPhase.RESULT]
        self.verdicts = [
            item for item in halves if item.phase is ToolCallPhase.DECISION
        ]
        self.dated = sorted(
            (item for item in results if item.occurred_at is not None),
            key=lambda item: (_utc(item.occurred_at), item.user_id or ""),
        )
        self.undated = sorted(
            (item for item in results if item.occurred_at is None),
            key=lambda item: (item.user_id or "", json.dumps(item.raw, sort_keys=True)),
        )
        self.taken: set[str] = set()
        self._result_times = [_utc(item.occurred_at) for item in self.dated]
        self._verdict_times = sorted(_utc(item.occurred_at) for item in self.verdicts)
        self._matches: dict[tuple[int, str | None], _Match] = {}

    def match(self, verdict: ToolCallObservation) -> _Match:
        """Find the one input that the verdict's results agree on.

        Verdicts from one user that precede the same result share the answer, so
        repeated verdicts don't scan the results again.
        """
        first = bisect_left(self._result_times, _utc(verdict.occurred_at))
        key = (first, verdict.user_id)
        if key not in self._matches:
            self._matches[key] = self._select(self._window(first), verdict.user_id)
        return self._matches[key]

    def _window(self, first: int) -> list[ToolCallObservation]:
        """Results from ``first`` up to the next verdict that follows a result.

        A producer can reuse a call ID. A verdict that comes after a result then
        starts another call, so it never takes the earlier call's files. A
        result without a time could belong to any of them.
        """
        if first == len(self.dated):
            return self.undated
        end = len(self.dated)
        following = bisect_right(self._verdict_times, self._result_times[first])
        if following < len(self._verdict_times):
            end = bisect_left(self._result_times, self._verdict_times[following])
        return [*self.dated[first:end], *self.undated]

    def _select(self, window: list[ToolCallObservation], user: str | None) -> _Match:
        # An unknown user contradicts nobody. Two known users must agree.
        matches = [
            item
            for item in window
            if user is None or item.user_id is None or item.user_id == user
        ]
        self.taken.update(item.observation_id for item in matches)
        if not matches:
            return _Match(None, "incompatible_user" if window else "missing_result")
        if len({(tuple(m.file_paths), m.tool_input_sha256) for m in matches}) > 1:
            return _Match(None, "conflicting_results")
        return _Match(matches[0], None)


def derive_tool_decisions(
    observations: Iterable[ToolCallObservation], *, include_raw: bool = True
) -> DecisionEvidence:
    """Match each verdict to its result and emit one decision per file.

    Every verdict on an edit tool survives, without a path when no result
    proves one. A shell verdict needs a proven patch, because the command could
    be anything.
    """
    calls: dict[tuple, list[ToolCallObservation]] = defaultdict(list)
    for item in observations:
        # Nothing can name a keyless verdict, so it stands alone.
        named = item.call_ref or item.observation_id
        calls[
            item.org_id,
            item.attestation,
            item.client_id,
            item.agent_harness,
            item.tool_name,
            named,
        ].append(item)

    skipped: Counter[ToolDecisionSkipReason] = Counter()
    # Two credentials can deliver one event. ADR 0003 gives it one identity.
    rows: dict[str, tuple[tuple, DeveloperDecision, tuple[str, ...]]] = {}

    def emit(verdict: ToolCallObservation, result: ToolCallObservation | None) -> None:
        sources = (verdict.observation_id, *([result.observation_id] if result else []))
        for path in (result.file_paths if result else ()) or (None,):
            row = _decision(verdict, result, path, include_raw)
            # Prefer a known user, then a stable source. Never a local ID.
            rank = (
                row.user_id is None,
                row.user_id or "",
                verdict.client_id,
                verdict.attestation,
                verdict.tool_name,
            )
            held = rows.get(row.decision_id)
            if held is None or rank < held[0]:
                rows[row.decision_id] = (rank, row, sources)

    for halves in calls.values():
        call = _Call(halves)
        for verdict in call.verdicts:
            shell = (verdict.agent_harness, verdict.tool_name) in _SHELL_TOOLS
            assert verdict.verdict_kind is not None
            # Claude Code reports no result for a refusal. Any result that
            # follows belongs to a later approval.
            if (
                verdict.agent_harness is AgentHarness.CLAUDE_CODE
                and not verdict.verdict_kind.applied
            ):
                emit(verdict, None)
                continue
            result, reason = call.match(verdict)
            proven = result is not None and bool(result.file_paths)
            if reason is None and not proven:
                reason = "not_an_edit" if shell else "result_without_file"
            if reason is not None:
                skipped[reason] += 1
            if proven or not shell:
                emit(verdict, result)
        skipped["unmatched_result"] += sum(
            item.observation_id not in call.taken
            for item in (*call.dated, *call.undated)
        )

    ordered = sorted(rows.values(), key=lambda row: decision_order(row[1]))
    return DecisionEvidence(
        tuple(row for _, row, _ in ordered),
        MappingProxyType({row.decision_id: ids for _, row, ids in ordered}),
        MappingProxyType(
            {key: skipped[key] for key in sorted(skipped) if skipped[key]}
        ),
    )


def read_developer_decisions(
    store: FactReader,
    org_id: str,
    *,
    include_raw: bool = True,
    decision_ids: set[str] | None = None,
    captured_through: datetime | None = None,
    session_ids: set[str] | None = None,
    limit: int | None = None,
) -> DecisionEvidence:
    """Read stored decisions and derive the rest from one visible population.

    The cutoff and Quarantine select Facts before anything is matched. Pass the
    same cutoff to read a derived decision again by its ID.
    """
    with store.read_snapshot() as snapshot:
        stored = snapshot.read_decisions(
            org_id,
            include_raw=include_raw,
            decision_ids=decision_ids,
            captured_through=captured_through,
            session_ids=session_ids,
            limit=limit,
        )
        found = {item.decision_id for item in stored}
        if decision_ids is not None and decision_ids <= found:
            return DecisionEvidence(tuple(stored), {}, {})
        derived = derive_tool_decisions(
            snapshot.read_tool_call_observations(
                org_id,
                include_raw=include_raw,
                captured_through=captured_through,
                session_ids=session_ids,
                limit=None if limit is None else TOOL_CALL_OBSERVATION_ROW_LIMIT,
            ),
            include_raw=include_raw,
        )
    known = {_identity(item) for item in stored} - {None}
    fresh = [
        item
        for item in derived.decisions
        if (decision_ids is None or item.decision_id in decision_ids)
        and _identity(item) not in known
    ]
    # A verdict without a path adds nothing beside the same verdict with one.
    kept = {
        item.decision_id for item in drop_subsumed_pathless_decisions([*stored, *fresh])
    }
    fresh = [item for item in fresh if item.decision_id in kept]
    decisions = sorted([*stored, *fresh], key=decision_order)
    if limit is not None and len(decisions) > limit:
        raise OperationalReportLimitExceeded(
            f"Developer decision cohort exceeds {limit}"
        )
    if derived.skipped:
        logger.info(
            "tool_decisions_derived org_id=%s decisions=%d skipped=%s",
            org_id,
            len(fresh),
            dict(derived.skipped),
        )
    return DecisionEvidence(
        tuple(decisions),
        {item.decision_id: derived.observation_ids[item.decision_id] for item in fresh},
        derived.skipped,
    )


def iter_session_acceptance(
    store: FactReader,
    org_id: str,
    *,
    captured_through: datetime,
    exclude_session_ids: set[str],
) -> Iterator[tuple[str, bool]]:
    """Stream one acceptance flag per remaining Session with visible decisions."""
    with store.read_snapshot() as snapshot:
        derived = (
            (session, any(item.verdict_kind.applied for item in evidence.decisions))
            for session, halves in groupby(
                snapshot.iter_tool_call_observations(
                    org_id,
                    captured_through=captured_through,
                    exclude_session_ids=exclude_session_ids,
                ),
                key=lambda item: item.session_id,
            )
            if (evidence := derive_tool_decisions(halves, include_raw=False)).decisions
        )
        by_session = itemgetter(0)
        stored = snapshot.iter_session_acceptance(
            org_id,
            captured_through=captured_through,
            exclude_session_ids=exclude_session_ids,
        )
        merged = heapq.merge(stored, derived, key=by_session)
        for session, rows in groupby(merged, key=by_session):
            yield session, any(accepted for _, accepted in rows)
