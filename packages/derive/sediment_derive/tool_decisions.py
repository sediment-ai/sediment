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
    latest_observation_at: datetime | None = None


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
                    verdict.submicrosecond_ns,
                ]
            ),
        )
    )


def _raw_evidence(
    verdict: ToolCallObservation,
    result: ToolCallObservation | None,
    *,
    tied: bool = False,
) -> dict[str, object]:
    if result is None:
        return {"decision": verdict.raw, "result": None}
    return {
        "decision": verdict.raw,
        "result": {} if tied else result.raw,
        "tool_input": result.tool_input,
    }


def _decision(
    verdict: ToolCallObservation,
    result: ToolCallObservation | None,
    path: str | None,
    include_raw: bool,
) -> DeveloperDecision:
    changes = [
        item.model_copy(update={"location": f"/raw/decision{item.location[4:]}"})
        for item in verdict.ingest_transformations
    ]
    if result is not None:
        changes += [
            item.model_copy(
                update={
                    "location": "/raw/tool_input"
                    if item.location == "/tool_input"
                    else "/file_paths"
                    if item.location == "/file_paths"
                    else f"/raw/result{item.location[4:]}"
                }
            )
            for item in result.ingest_transformations
        ]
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
        raw=_raw_evidence(verdict, result) if include_raw else {},
        ingest_transformations=changes,
    )


class _Match(NamedTuple):
    result: ToolCallObservation | None
    reason: ToolDecisionSkipReason | None
    result_ids: tuple[str, ...] = ()


def _clock(item: ToolCallObservation) -> tuple[datetime, int]:
    return _utc(item.occurred_at), item.submicrosecond_ns


class _Call:
    """The visible halves of one tool call, ordered by the producer's clock."""

    def __init__(self, halves: Sequence[ToolCallObservation]) -> None:
        results = [item for item in halves if item.phase is ToolCallPhase.RESULT]
        self.verdicts = [
            item for item in halves if item.phase is ToolCallPhase.DECISION
        ]
        self.dated = sorted(
            (item for item in results if item.occurred_at is not None),
            key=lambda item: (_clock(item), item.user_id or ""),
        )
        self.undated = [item for item in results if item.occurred_at is None]
        self.taken: set[str] = set()
        self._result_times = [_clock(item) for item in self.dated]
        self._verdict_times = sorted(_clock(item) for item in self.verdicts)
        self._matches: dict[tuple[int, str | None], _Match] = {}

    def match(self, verdict: ToolCallObservation) -> _Match:
        """Find the one input that the verdict's results agree on.

        Verdicts from one user that precede the same result share the answer, so
        repeated verdicts don't scan the results again.
        """
        first = bisect_left(self._result_times, _clock(verdict))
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
        if not window:
            return _Match(None, "missing_result")
        self.taken.update(item.observation_id for item in window)
        if len({(tuple(m.file_paths), m.tool_input_sha256) for m in window}) > 1:
            return _Match(None, "conflicting_results")
        users = {m.user_id for m in window if m.user_id is not None}
        owner = user or (next(iter(users)) if len(users) == 1 else None)
        # An undated tie has no first result. Keep all witnesses and the
        # common input, without picking one receipt's raw metadata.
        first = window[0]
        tied = [
            m
            for m in window
            if m.occurred_at == first.occurred_at
            and m.submicrosecond_ns == first.submicrosecond_ns
        ]
        if len(tied) > 1:
            changes = {
                change for item in tied for change in item.ingest_transformations
            }
            first = first.model_copy(
                update={
                    "raw": {},
                    "captured_at": max(_utc(m.captured_at) for m in tied),
                    "ingest_transformations": sorted(
                        changes, key=lambda change: change.model_dump_json()
                    ),
                }
            )
        return _Match(
            first.model_copy(update={"user_id": owner}),
            None,
            tuple(sorted(m.observation_id for m in tied)),
        )


def derive_tool_decisions(
    observations: Iterable[ToolCallObservation],
    *,
    include_raw: bool = True,
    limit: int = TOOL_CALL_OBSERVATION_ROW_LIMIT,
) -> DecisionEvidence:
    """Match each verdict to its result and emit one decision per file.

    Every verdict on an edit tool survives, without a path when no result
    proves one. A shell verdict needs a proven patch, because the command could
    be anything.
    """
    calls: dict[tuple, list[ToolCallObservation]] = defaultdict(list)
    latest = None
    for item in observations:
        if latest is None or _utc(item.captured_at) > latest:
            latest = _utc(item.captured_at)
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

    def emit(
        verdict: ToolCallObservation,
        result: ToolCallObservation | None,
        result_ids: tuple[str, ...] = (),
    ) -> None:
        sources = (verdict.observation_id, *result_ids)
        paths = (result.file_paths if result else ()) or (None,)
        if len(paths) > limit:
            raise OperationalReportLimitExceeded(
                f"Developer decision cohort exceeds {limit}"
            )
        for path in paths:
            if len(rows) >= limit and _decision_id(verdict, path) not in rows:
                raise OperationalReportLimitExceeded(
                    f"Developer decision cohort exceeds {limit}"
                )
            row = _decision(verdict, result, path, include_raw)
            # Prefer a known user, then a stable source. Never a local ID.
            rank = (
                row.user_id is None,
                verdict.user_id is None,
                row.user_id or "",
                verdict.client_id,
                verdict.attestation,
                verdict.tool_name,
            )
            held = rows.get(row.decision_id)
            if held is None or rank < held[0]:
                rows[row.decision_id] = (rank, row, sources)

    for halves in calls.values():
        by_user: dict[str | None, list[ToolCallObservation]] = defaultdict(list)
        for half in halves:
            by_user[half.user_id].append(half)
        anonymous = by_user.get(None, [])
        taken: set[str] = set()
        results = [half for half in halves if half.phase is ToolCallPhase.RESULT]
        latest_result = max(
            (_clock(m) for m in results if m.occurred_at is not None), default=None
        )
        undated = any(m.occurred_at is None for m in results)
        for user, own in by_user.items():
            if not any(m.phase is ToolCallPhase.DECISION for m in own):
                continue
            call = _Call(halves if user is None else [*own, *anonymous])
            for verdict in call.verdicts:
                if verdict.user_id != user:
                    continue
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
                result, reason, result_ids = call.match(verdict)
                if reason == "missing_result" and (
                    undated
                    or (latest_result is not None and latest_result >= _clock(verdict))
                ):
                    reason = "incompatible_user"
                proven = result is not None and bool(result.file_paths)
                if reason is None and not proven:
                    reason = "not_an_edit" if shell else "result_without_file"
                if reason is not None:
                    skipped[reason] += 1
                if proven or not shell:
                    emit(verdict, result, result_ids)
            taken.update(call.taken)
        skipped["unmatched_result"] += sum(
            m.observation_id not in taken for m in results
        )

    ordered = sorted(rows.values(), key=lambda row: decision_order(row[1]))
    return DecisionEvidence(
        tuple(row for _, row, _ in ordered),
        MappingProxyType({row.decision_id: ids for _, row, ids in ordered}),
        MappingProxyType(
            {key: skipped[key] for key in sorted(skipped) if skipped[key]}
        ),
        latest,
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
    if (decision_ids is not None and not decision_ids) or (
        session_ids is not None and not session_ids
    ):
        return DecisionEvidence((), {}, {})
    with store.read_snapshot() as snapshot:
        stored = snapshot.read_decisions(
            org_id,
            include_raw=include_raw and decision_ids is None,
            captured_through=captured_through,
            session_ids=session_ids,
            limit=limit,
        )
        derived = derive_tool_decisions(
            snapshot.read_tool_call_observations(
                org_id,
                include_raw=False,
                captured_through=captured_through,
                session_ids=session_ids,
                limit=TOOL_CALL_OBSERVATION_ROW_LIMIT,
            ),
            include_raw=False,
            limit=limit if limit is not None else TOOL_CALL_OBSERVATION_ROW_LIMIT,
        )
        known = {_identity(item) for item in stored} - {None}
        fresh = [item for item in derived.decisions if _identity(item) not in known]
        canonical = drop_subsumed_pathless_decisions([*stored, *fresh])
        decisions = [
            item
            for item in canonical
            if decision_ids is None or item.decision_id in decision_ids
        ]
        if limit is not None and len(decisions) > limit:
            raise OperationalReportLimitExceeded(
                f"Developer decision cohort exceeds {limit}"
            )
        decisions.sort(key=decision_order)
        sources = {
            item.decision_id: derived.observation_ids[item.decision_id]
            for item in decisions
            if item.decision_id in derived.observation_ids
        }
        if include_raw and decisions:
            if decision_ids is not None:
                stored_ids = {d.decision_id for d in decisions} - sources.keys()
                stored = (
                    snapshot.read_decisions(
                        org_id,
                        decision_ids=stored_ids,
                        session_ids=session_ids,
                        captured_through=captured_through,
                    )
                    if stored_ids
                    else []
                )
            exact = {d.decision_id: d for d in stored}
            if sources:
                halves = snapshot.read_tool_call_observations(
                    org_id,
                    observation_ids={key for ids in sources.values() for key in ids},
                    session_ids=session_ids,
                    captured_through=captured_through,
                    limit=TOOL_CALL_OBSERVATION_ROW_LIMIT,
                )
                by_id = {m.observation_id: m for m in halves}
                for item in decisions:
                    if ids := sources.get(item.decision_id):
                        raw = _raw_evidence(
                            by_id[ids[0]],
                            by_id[ids[1]] if len(ids) > 1 else None,
                            tied=len(ids) > 2,
                        )
                        exact[item.decision_id] = item.model_copy(update={"raw": raw})
            decisions = [exact[item.decision_id] for item in decisions]
    if derived.skipped:
        logger.info(
            "tool_decisions_derived org_id=%s decisions=%d skipped=%s",
            org_id,
            len(fresh),
            dict(derived.skipped),
        )
    return DecisionEvidence(
        tuple(decisions),
        sources,
        derived.skipped,
        derived.latest_observation_at,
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
