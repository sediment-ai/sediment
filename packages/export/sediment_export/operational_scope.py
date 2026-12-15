# SPDX-License-Identifier: AGPL-3.0-or-later
"""Explicit, reproducible bounds and shared cohort loading for operational reports."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil

from sediment_core import (
    CIOutcome,
    DeveloperDecision,
    EditObservation,
    FactTable,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    SessionCommitObservation,
)
from sediment_core.store import (
    INFERENCE_REPORT_ROW_LIMIT,
    InferenceCallIdentity,
    InferenceCallSummary,
    ReportInferenceCall,
    OperationalReportLimitExceeded,
    _FactSnapshot,
    check_repository_filter_size,
)
from sediment_derive import (
    Attribution,
    AttributionPolicy,
    CommitRef,
    bind_session_commit_keys_result,
)
from sediment_derive.attribution import tokenize
from sediment_derive.inference_call import render_scoring_text
from sediment_derive.repository_context import validate_context_boundary
from sediment_derive.repository_identity import (
    RepositoryIdentity,
    CommitKey,
    RepositoryContext,
    RepositoryKey,
    repository_identity_evidence_of,
    repository_read_key,
    resolve_repository_rows,
)
from sediment_derive.session_commit import SessionCommitBindingResult

SUPPORTING_FACT_LIMIT = 50_000


class ReportSources:
    """Keep name and rename witnesses, adding only same-snapshot source proofs."""

    def __init__(
        self,
        snapshot: _FactSnapshot,
        org_id: str,
        as_of: datetime,
        context: RepositoryContext | None,
    ):
        self.snapshot = snapshot
        self.org_id = org_id
        self.as_of = as_of
        # A returned context proves only the previous report's selected sources.
        # Rebuild from this snapshot, including any quarantine changes.
        validate_context_boundary(org_id, as_of, context)
        self.loaded = set()
        self.rows = {}
        self.renames = {}
        self.missing_pushes = 0
        self.context = resolve_repository_rows([], [], org_id, as_of=as_of)

    def lifecycle_mirrors(self, pushes: list[Push]) -> set[RepositoryKey]:
        """Nested retention snapshots cannot acquire additional locks."""
        keys = {
            resolved.key
            for push in pushes
            if (resolved := self.context.resolve_fact(push)).key is not None
        }
        if keys:
            heads = self.snapshot.report_fork_keys(
                self.org_id, {repository_read_key(key) for key in keys}, self.as_of
            )
            keys.update(
                RepositoryKey(self.org_id, RepositoryIdentity(*key)) for key in heads
            )
        return keys

    def _witnesses(self, keys, names):
        evidence, renames = self.snapshot.read_repository_context_witnesses(
            self.org_id,
            captured_through=self.as_of,
            source_keys=set(),
            repositories=keys,
            slugs=names,
        )
        aliases = set()
        for item in evidence:
            self.rows[item.source_table, item.source_fact_id, item.role] = item
            if (
                item.repository_provider,
                item.repository_host,
                item.repository_id,
            ) in keys and item.repo:
                aliases.add(item.repo)
        for rename in renames:
            self.renames[rename.rename_id] = rename
            if (
                rename.repository_provider,
                rename.repository_host,
                rename.repository_id,
            ) in keys:
                aliases.update((rename.old_repo, rename.new_repo))
        return aliases - names

    def include(
        self,
        *populations: Iterable[
            Push
            | SessionCommitObservation
            | CIOutcome
            | PullRequestMerge
            | PullRequestRevision
        ],
    ) -> RepositoryContext:
        keys, names = set(), set()
        before = len(self.rows)
        anchors = set()
        for facts in populations:
            for fact in facts:
                if isinstance(
                    fact, SessionCommitObservation
                ) and not fact.source_push_id.startswith("local-post-commit:"):
                    anchors.add(fact.source_push_id)
                roles = (
                    ("repo", "head_repo")
                    if isinstance(fact, (PullRequestRevision, PullRequestMerge))
                    else ("repo",)
                )
                for role in roles:
                    row = repository_identity_evidence_of(fact, role=role)
                    self.rows[row.source_table, row.source_fact_id, role] = row
                    key = (
                        row.repository_provider,
                        row.repository_host,
                        row.repository_id,
                    )
                    if key not in self.loaded:
                        keys.add(key)
                        if row.repo:
                            names.add(row.repo)
        if keys:
            aliases = self._witnesses(keys, names)
            # Historical names may have competing claims from other lifetimes.
            if aliases:
                self._witnesses(set(), aliases)
            self.loaded.update(keys)
        missing = {
            key for key in anchors if (FactTable.PUSHES, key, "repo") not in self.rows
        }
        if missing:
            for row in self.snapshot.report_push_sources(
                self.org_id, missing, self.as_of
            ):
                self.rows[row.source_table, row.source_fact_id, row.role] = row
        if len(self.rows) != before:
            self.context = resolve_repository_rows(
                self.rows.values(), self.renames.values(), self.org_id, as_of=self.as_of
            )
        return self.context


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

    @property
    def observed_between(self) -> tuple[datetime, datetime]:
        """Half-open bounds shared by SQL selection and in-memory filtering."""
        return self.cohort_start, self.cohort_end

    @property
    def cohort_days(self) -> int:
        return max(
            1, ceil((self.cohort_end - self.cohort_start).total_seconds() / 86_400)
        )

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
    decision_identities: list[InferenceCallIdentity] | None
    observations: list[EditObservation]
    ci_population: list[CIOutcome]
    pushes: list[Push]
    share_pushes: list[Push]
    all_commit_observations: list[SessionCommitObservation]
    commit_observations: list[SessionCommitObservation]
    bindings: SessionCommitBindingResult
    note_session_ids_by_commit: dict[CommitKey, frozenset[str]]
    session_commits: dict[str, set[CommitRef]]
    attribution_candidates: list[tuple[ReportInferenceCall, frozenset[str]]]


def _attribution_candidates(
    calls: list[ReportInferenceCall], pushes: list[Push], policy: AttributionPolicy
) -> list[tuple[ReportInferenceCall, frozenset[str]]]:
    """Tokenize only calls inside at least one push's inclusive scoring window."""
    if not pushes:
        return []
    times = sorted(push.captured_at.astimezone(UTC) for push in pushes)
    grace = timedelta(minutes=policy.post_push_grace_period_minutes)
    lookback = timedelta(
        minutes=max(
            policy.jaccard.lookback_window_minutes,
            policy.git_notes.lookback_window_minutes,
        )
    )
    candidates = []
    for call in calls:
        observed = call.observed_at.astimezone(UTC)
        index = bisect_left(times, observed - grace)
        if index < len(times) and times[index] <= observed + lookback:
            candidates.append((call, tokenize(render_scoring_text(call))))
    return candidates


def load_operational_cohort(
    snapshot: _FactSnapshot,
    org_id: str,
    scope: OperationalReportScope | None,
    repository_context: RepositoryContext,
    *,
    attribution_policy: AttributionPolicy,
    sources: ReportSources | None = None,
    supporting_fact_limit: int = SUPPORTING_FACT_LIMIT,
    share_push_lookback_days: int | None = None,
    read_all_commit_observations: bool = False,
) -> OperationalCohort:
    """Load one bounded operational-report cohort from an open Fact snapshot."""
    as_of = scope.as_of if scope else repository_context.as_of
    # Explicit cohorts are half-open. History includes the boundary instant.
    upper = as_of + timedelta(microseconds=1)
    bounds = (
        scope.observed_between if scope else (datetime.min.replace(tzinfo=UTC), upper)
    )
    ci_population = (
        []
        if scope
        else snapshot.read_ci_outcomes(
            org_id,
            include_raw=False,
            captured_through=as_of,
            limit=supporting_fact_limit,
        )
    )
    summaries = snapshot.read_inference_call_summaries(
        org_id,
        observed_between=bounds,
        limit=scope.max_inference_calls if scope else INFERENCE_REPORT_ROW_LIMIT,
    )
    call_ids = {item.inference_call_id for item in summaries}
    calls = snapshot.read_report_inference_calls(org_id, inference_call_ids=call_ids)
    session_ids = {item.session_id for item in summaries}
    decisions = snapshot.read_decisions(
        org_id,
        include_raw=False,
        captured_through=as_of,
        session_ids=session_ids,
        limit=supporting_fact_limit,
    )
    observations = snapshot.read_edit_observations(
        org_id,
        include_raw=False,
        captured_through=as_of,
        session_ids=session_ids,
        limit=supporting_fact_limit,
    )
    # History already includes all visible calls that can witness an alias.
    decision_identities = None
    if scope is not None:
        decision_identities = (
            snapshot.read_inference_call_identity_witnesses(
                org_id,
                call_ids={
                    decision.call_id
                    for decision in decisions
                    if decision.call_id is not None
                },
                observed_through=as_of,
            )
            if any(decision.call_id is not None for decision in decisions)
            else []
        )
    push_lower = (
        bounds[0] - timedelta(minutes=attribution_policy.post_push_grace_period_minutes)
        if scope
        else bounds[0]
    )
    push_upper = upper
    if scope:
        push_upper = min(
            upper,
            bounds[1]
            + timedelta(
                minutes=max(
                    attribution_policy.git_notes.lookback_window_minutes,
                    attribution_policy.jaccard.lookback_window_minutes,
                )
            ),
        )
    intervals = [(push_lower, push_upper)]
    diagnostic_start = push_lower
    if scope and share_push_lookback_days is not None:
        # Share follows as_of, which can be much later than the call cohort.
        share_lower = as_of - timedelta(
            days=scope.cohort_days + share_push_lookback_days
        )
        diagnostic_start = bounds[0] - timedelta(days=30)
        if share_lower <= push_upper:
            intervals = [(min(push_lower, share_lower), upper)]
        else:
            intervals.append((share_lower, upper))
    share_pushes = []
    for start, end in intervals:
        if sources and diagnostic_start < start:
            sources.missing_pushes += snapshot.report_missing_pushes(
                org_id, diagnostic_start, start
            )
        share_pushes.extend(
            snapshot.read_pushes(
                org_id,
                captured_between=(start, end),
                limit=max(1, supporting_fact_limit - len(share_pushes)),
            )
        )
        if len(share_pushes) > supporting_fact_limit:
            raise OperationalReportLimitExceeded("Push population exceeds limit")
        diagnostic_start = end
    if sources and diagnostic_start < upper:
        sources.missing_pushes += snapshot.report_missing_pushes(
            org_id, diagnostic_start, upper
        )
    pushes = [
        push for push in share_pushes if push_lower <= push.captured_at < push_upper
    ]

    if read_all_commit_observations:
        all_commit_observations = snapshot.read_session_commit_observations(
            org_id,
            as_of=as_of,
            limit=supporting_fact_limit,
        )
        commit_observations = [
            item for item in all_commit_observations if item.session_id in session_ids
        ]
    else:
        commit_observations = snapshot.read_session_commit_observations(
            org_id,
            as_of=as_of,
            session_ids=session_ids,
            limit=supporting_fact_limit,
        )
        all_commit_observations = commit_observations

    if sources is not None:
        repository_context = sources.include(share_pushes, commit_observations)
    bindings = bind_session_commit_keys_result(
        commit_observations,
        org_id,
        as_of=as_of,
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
        attribution_candidates=_attribution_candidates(
            calls, pushes, attribution_policy
        ),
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
    """Include sibling attempts even when a run changes commit or repository."""
    commit_keys = scoped_attribution_commits(attributions, repository_context)
    outcomes = snapshot.report_ci_attempts(
        org_id,
        {(repository_read_key(key.repository), key.commit_sha) for key in commit_keys},
        as_of,
        limit,
    )
    return commit_keys, outcomes
