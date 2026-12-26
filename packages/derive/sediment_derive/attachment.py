# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Shared signal-attachment core (ADR 0004): the two joins that Rollouts and
Attributed completions both need. A Developer decision joins its Inference call
by its typed call reference, unique-or-drop. CI outcomes index by
``(repo, commit_sha)``, so a fork that carries the same commit can't supply
another repository's Reward.

A reference resolves inside its own Session and namespace (ADR 0023). Callers
must supply every visible call of each decision's Session, or the witnesses that
the store read for it. A cohort filter comes afterwards, because removing a
second owner would make an ambiguous reference look unique.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
import logging
from typing import Literal, get_args
from types import MappingProxyType

from sediment_core import (
    CallRef,
    CallRefKind,
    CIOutcome,
    DeveloperDecision,
    NonEmptyId,
    OrgId,
)
from sediment_core.store import InferenceCallIdentity

from .inference_call import InferenceCall, call_refs, inference_fact_id
from .repository_identity import (
    CommitKey,
    RepositoryContext,
    RepositoryIdentitySkipReason,
    resolve_repository_rows,
    commit_sort_key,
    repository_identity_evidence_of,
)


logger = logging.getLogger(__name__)

DecisionAttachmentSkipReason = Literal[
    # The source named no call.
    "missing_decision_call_ref",
    # The reference lacks a kind or an ID, or its kind names no known namespace.
    "unsupported_decision_call_ref",
    # No visible call in the Session carries it.
    "unmatched_decision_call_ref",
    # Several visible calls in the Session carry it.
    "ambiguous_decision_call_ref",
]
DECISION_ATTACHMENT_SKIP_REASONS: tuple[DecisionAttachmentSkipReason, ...] = get_args(
    DecisionAttachmentSkipReason
)


@dataclass
class DecisionAttachmentResult:
    """Decision attachments plus counted unique-or-drop losses."""

    decisions_by_completion: dict[str, list[DeveloperDecision]] = field(
        default_factory=dict
    )
    skipped: Counter[DecisionAttachmentSkipReason] = field(default_factory=Counter)


def drop_subsumed_pathless_decisions(
    decisions: Iterable[DeveloperDecision],
) -> list[DeveloperDecision]:
    """Drop a decision without a path when a sibling reports it with one.

    An export batch can end between a decision and the tool result that names
    its files. The redelivery then stores the same decision again, once per
    file. No UNIQUE index can express "absent equals any of these", so storage
    keeps both shapes and this Derivation collapses them.

    The source event ID and time must match, including an absent ID. A refusal
    and a later approval of one call differ in verdict and time, so both stay.
    Without a call reference and a time, two rows aren't proven to be one
    decision, so both stay too.
    """

    def key(decision: DeveloperDecision) -> tuple | None:
        if decision.call_ref is None or decision.occurred_at is None:
            return None
        return (
            decision.org_id,
            decision.agent_harness,
            decision.source_event_id,
            decision.call_ref,
            decision.verdict_kind,
            decision.interaction_mode,
            decision.occurred_at.astimezone(UTC),
        )

    decisions = list(decisions)
    with_path = {key(d) for d in decisions if d.file_path is not None} - {None}
    return [d for d in decisions if d.file_path is not None or key(d) not in with_path]


def decision_order(decision: DeveloperDecision) -> tuple[bool, datetime, str]:
    """Order by event time. Decisions without one follow, in Fact ID order."""
    occurred = decision.occurred_at
    return (
        occurred is None,
        (occurred or datetime.min.replace(tzinfo=UTC)).astimezone(UTC),
        decision.decision_id,
    )


def join_decisions_by_call_ref(
    completions: Iterable[InferenceCall | InferenceCallIdentity],
    decisions: Iterable[DeveloperDecision],
) -> dict[str, list[DeveloperDecision]]:
    """Map each Inference call ID to its decisions, unique-or-drop.

    A decision attaches only when exactly one call in ``completions`` carries
    its reference, in the same organization, Session and namespace. Equal text
    in the other namespace is a different reference. Several decisions can share
    one call, for example one per file. That isn't ambiguity.
    """
    return join_decisions_by_call_ref_result(
        completions, decisions
    ).decisions_by_completion


def join_decisions_by_call_ref_result(
    completions: Iterable[InferenceCall | InferenceCallIdentity],
    decisions: Iterable[DeveloperDecision],
) -> DecisionAttachmentResult:
    """Join decisions and count every unique-or-drop attachment loss."""

    owners: dict[tuple[OrgId, CallRef], set[str]] = defaultdict(set)
    for call in completions:
        # A set, so a call that repeats its own ID isn't its own duplicate.
        for ref in call_refs(call):
            owners[call.org_id, ref].add(inference_fact_id(call))

    result = DecisionAttachmentResult()
    for decision in drop_subsumed_pathless_decisions(decisions):
        kind, identifier = decision.call_ref_kind, decision.call_ref_id
        reason: DecisionAttachmentSkipReason
        if kind is None and identifier is None:
            reason = "missing_decision_call_ref"
        elif kind not in get_args(CallRefKind) or identifier is None:
            reason = "unsupported_decision_call_ref"
        else:
            ref = CallRef(decision.session_id, kind, identifier)
            matches = owners.get((decision.org_id, ref), set())
            if len(matches) == 1:
                result.decisions_by_completion.setdefault(
                    next(iter(matches)), []
                ).append(decision)
                continue
            reason = (
                "ambiguous_decision_call_ref"
                if matches
                else "unmatched_decision_call_ref"
            )
        result.skipped[reason] += 1
        logger.warning(
            "decision attachment declined reason=%s decision_id=%s "
            "call_ref_kind=%s call_ref_id=%s org_id=%s session_id=%s",
            reason,
            decision.decision_id,
            kind,
            identifier,
            decision.org_id,
            decision.session_id,
        )

    for attached in result.decisions_by_completion.values():
        attached.sort(key=decision_order)
    return result


@dataclass(frozen=True)
class CIOutcomeIndexResult:
    """Qualified CI attachments and declined source-outcome counts."""

    outcomes_by_commit: Mapping[CommitKey, tuple[CIOutcome, ...]]
    skipped: Mapping[RepositoryIdentitySkipReason, int]
    declined_sources: frozenset[tuple[OrgId, NonEmptyId]]


def index_ci_outcomes_by_commit_key_result(
    ci_outcomes: Iterable[CIOutcome],
    *,
    repository_context: RepositoryContext | None = None,
) -> CIOutcomeIndexResult:
    """Index eligible CI outcomes by canonical CommitKey.

    A context declares organization and capture scope. Without one, each supplied
    organization's Facts declare its local population, never external completeness.
    """
    outcomes = tuple(ci_outcomes)
    if repository_context is not None:
        outcomes = tuple(
            item
            for item in outcomes
            if item.org_id == repository_context.org_id
            and item.captured_at.astimezone(UTC) <= repository_context.as_of
        )
        contexts = {repository_context.org_id: repository_context}
    else:
        by_org = defaultdict(list)
        for item in outcomes:
            by_org[item.org_id].append(item)
        contexts = {
            org_id: resolve_repository_rows(
                (repository_identity_evidence_of(item) for item in population),
                (),
                org_id,
                as_of=max(item.captured_at.astimezone(UTC) for item in population),
            )
            for org_id, population in by_org.items()
        }
    grouped = defaultdict(list)
    skipped = Counter()
    declined_sources = set()
    for item in outcomes:
        resolved = contexts[item.org_id].resolve_fact(item)
        if resolved.reason is not None:
            skipped[resolved.reason] += 1
            declined_sources.add((item.org_id, item.outcome_id))
            continue
        grouped[CommitKey(resolved.key, item.commit_sha)].append(item)
    result = {
        key: tuple(
            sorted(
                grouped[key],
                key=lambda item: (item.captured_at.astimezone(UTC), item.outcome_id),
            )
        )
        for key in sorted(grouped, key=commit_sort_key)
    }
    for reason, count in sorted(skipped.items()):
        logger.warning(
            "CI repository attachment declined reason=%s count=%d", reason, count
        )
    return CIOutcomeIndexResult(
        MappingProxyType(result),
        MappingProxyType(dict(sorted(skipped.items()))),
        frozenset(declined_sources),
    )
