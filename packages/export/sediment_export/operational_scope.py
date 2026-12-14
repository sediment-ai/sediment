# SPDX-License-Identifier: AGPL-3.0-or-later
"""Explicit, reproducible bounds and shared cohort loading for operational reports."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sediment_core import (
    CIOutcome,
    DeveloperDecision,
    EditObservation,
    Push,
    SessionCommitObservation,
)
from sediment_core.store import (
    CIOutcomeProjection,
    InferenceCallIdentity,
    InferenceCallSummary,
    ReportInferenceCall,
    _FactSnapshot,
    check_repository_filter_size,
)
from sediment_derive import Attribution, CommitRef, bind_session_commit_keys_result
from sediment_derive.attribution import tokenize
from sediment_derive.inference_call import render_scoring_text
from sediment_derive.repository_identity import (
    CommitKey,
    RepositoryContext,
    repository_read_key,
)
from sediment_derive.session_commit import SessionCommitBindingResult

SUPPORTING_FACT_LIMIT = 50_000


@dataclass(frozen=True)
class OperationalReportScope:
    """Inference-call cohort bounds and the latest eligible evidence time."""

    cohort_start: datetime
    cohort_end: datetime
    as_of: datetime
    max_inference_calls: int = 50_000

    def __post_init__(self) -> None:
        if any(
            value.tzinfo is None
            for value in (self.cohort_start, self.cohort_end, self.as_of)
        ):
            raise ValueError("operational report bounds must be timezone-aware")
        if self.cohort_start >= self.cohort_end:
            raise ValueError("cohort_start must precede cohort_end")
        if self.cohort_end > self.as_of:
            raise ValueError("cohort_end must not follow as_of")
        if type(self.max_inference_calls) is not int or self.max_inference_calls <= 0:
            raise ValueError("max_inference_calls must be positive")

    @classmethod
    def trailing_days(
        cls,
        days: int,
        *,
        as_of: datetime,
        max_inference_calls: int = 50_000,
    ) -> OperationalReportScope:
        if type(days) is not int or days <= 0:
            raise ValueError("days must be a positive integer")
        return cls(
            cohort_start=as_of - timedelta(days=days),
            cohort_end=as_of,
            as_of=as_of,
            max_inference_calls=max_inference_calls,
        )


@dataclass(frozen=True)
class OperationalCohort:
    """Bounded Fact cohort loaded once from one snapshot for operational reports."""

    summaries: list[InferenceCallSummary]
    calls: list[ReportInferenceCall]
    session_ids: set[str]
    decisions: list[DeveloperDecision]
    decision_identities: list[InferenceCallIdentity]
    observations: list[EditObservation]
    ci_population: list[CIOutcomeProjection]
    pushes: list[Push]
    share_pushes: list[Push]
    all_commit_observations: list[SessionCommitObservation]
    commit_observations: list[SessionCommitObservation]
    bindings: SessionCommitBindingResult
    note_session_ids_by_commit: dict[CommitKey, frozenset[str]]
    session_commits: dict[str, set[CommitRef]]
    attribution_candidates: list[tuple[ReportInferenceCall, frozenset[str]]]


def load_operational_cohort(
    snapshot: _FactSnapshot,
    org_id: str,
    scope: OperationalReportScope,
    repository_context: RepositoryContext,
    *,
    post_push_grace_period_minutes: int,
    supporting_fact_limit: int = SUPPORTING_FACT_LIMIT,
    share_push_lookback_days: int | None = None,
    read_all_commit_observations: bool = False,
) -> OperationalCohort:
    """Load one bounded operational-report cohort from an open Fact snapshot."""
    ci_population = snapshot.read_ci_outcome_projections(
        org_id, captured_through=scope.as_of, limit=supporting_fact_limit
    )
    summaries = snapshot.read_inference_call_summaries(
        org_id,
        observed_between=(scope.cohort_start, scope.cohort_end),
        limit=scope.max_inference_calls,
    )
    call_ids = {item.inference_call_id for item in summaries}
    calls = snapshot.read_report_inference_calls(org_id, inference_call_ids=call_ids)
    session_ids = {item.session_id for item in summaries}
    decisions = snapshot.read_decisions(
        org_id,
        captured_through=scope.as_of,
        session_ids=session_ids,
        limit=supporting_fact_limit,
    )
    decision_identities = (
        snapshot.read_inference_call_identity_witnesses(
            org_id,
            call_ids={
                decision.call_id
                for decision in decisions
                if decision.call_id is not None
            },
            observed_through=scope.as_of,
        )
        if any(decision.call_id is not None for decision in decisions)
        else []
    )
    observations = snapshot.read_edit_observations(
        org_id,
        captured_through=scope.as_of,
        session_ids=session_ids,
        limit=supporting_fact_limit,
    )
    push_lower = scope.cohort_start - timedelta(minutes=post_push_grace_period_minutes)
    push_upper = scope.as_of + timedelta(microseconds=1)
    if share_push_lookback_days is not None:
        share_pushes = snapshot.read_pushes(
            org_id,
            captured_between=(
                scope.cohort_start - timedelta(days=share_push_lookback_days),
                push_upper,
            ),
            limit=supporting_fact_limit,
        )
        pushes = [push for push in share_pushes if push.captured_at >= push_lower]
    else:
        pushes = snapshot.read_pushes(
            org_id,
            captured_between=(push_lower, push_upper),
            limit=supporting_fact_limit,
        )
        share_pushes = pushes

    if read_all_commit_observations:
        all_commit_observations = snapshot.read_session_commit_observations(
            org_id,
            as_of=scope.as_of,
            limit=supporting_fact_limit,
        )
        commit_observations = [
            item for item in all_commit_observations if item.session_id in session_ids
        ]
    else:
        commit_observations = snapshot.read_session_commit_observations(
            org_id,
            as_of=scope.as_of,
            session_ids=session_ids,
            limit=supporting_fact_limit,
        )
        all_commit_observations = commit_observations

    bindings = bind_session_commit_keys_result(
        commit_observations,
        org_id,
        as_of=scope.as_of,
        repository_context=repository_context,
    )
    note_sessions: dict[CommitKey, set[str]] = defaultdict(set)
    session_commits: dict[str, set[CommitRef]] = defaultdict(set)
    for commit, session_id in bindings.bindings:
        note_sessions[commit].add(session_id)
        session_commits[session_id].add(
            CommitRef(
                repo=repository_context.repo_for(commit.repository),
                commit_sha=commit.commit_sha,
                repository_identity=commit.repository.identity,
            )
        )
    return OperationalCohort(
        summaries=summaries,
        calls=calls,
        session_ids=session_ids,
        decisions=decisions,
        decision_identities=decision_identities,
        observations=observations,
        ci_population=ci_population,
        pushes=pushes,
        share_pushes=share_pushes,
        all_commit_observations=all_commit_observations,
        commit_observations=commit_observations,
        bindings=bindings,
        note_session_ids_by_commit={
            key: frozenset(value) for key, value in note_sessions.items()
        },
        session_commits=dict(session_commits),
        attribution_candidates=[
            (call, tokenize(render_scoring_text(call))) for call in calls
        ],
    )


def scoped_attribution_commits(
    attributions: Iterable[Attribution], repository_context: RepositoryContext
) -> set[CommitKey]:
    """Bound distinct commit keys before resolving scoped CI evidence."""
    commit_keys = {
        key
        for item in attributions
        if (
            key := repository_context.commit_key(
                item.org_id,
                item.repo,
                item.commit_sha,
                repository_identity=item.repository_identity,
            )
        )
        is not None
    }
    check_repository_filter_size(len(commit_keys))
    return commit_keys


def read_scoped_ci_outcomes(
    snapshot: _FactSnapshot,
    org_id: str,
    attributions: Iterable[Attribution],
    repository_context: RepositoryContext,
    as_of: datetime,
    *,
    limit: int = SUPPORTING_FACT_LIMIT,
) -> tuple[set[CommitKey], list[CIOutcome]]:
    """Read bounded CI outcomes for the commits referenced by scoped Attributions."""
    commit_keys = scoped_attribution_commits(attributions, repository_context)
    outcomes = snapshot.read_ci_outcomes(
        org_id,
        captured_through=as_of,
        repository_commits={
            (repository_read_key(key.repository), key.commit_sha) for key in commit_keys
        },
        limit=limit,
    )
    return commit_keys, outcomes
