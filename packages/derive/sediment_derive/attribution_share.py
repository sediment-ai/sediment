# SPDX-License-Identifier: AGPL-3.0-or-later
"""Measure inferred Attribution within repository-qualified Session activity.

A visible observation on a selected commit establishes Session activity for
that repository lifetime. Only an observation on the exact commit admits
the longer scoring window. Neither path proves file authorship.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sediment_core import OrgId, Push, RequiredRepoSlug
from sediment_core.store import FactReader

from .attribution import (
    AttributionSource,
    AttributionPolicy,
    _resolve_note_bindings,
    _resolve_push_scope,
    _attribute_commit,
    _pin_mirrors,
    _PushOwners,
    tokenize,
    _window,
    JaccardScorer,
)
from .mirror import MirrorManager, indexed_range
from .inference_call import render_scoring_text, inference_observed_at
from .stats import MIN_DRIFT_CASES, wilson_score_interval
from .provenance import Provenance, policy_hash
from .repository_identity import (
    CommitKey,
    RepositoryContext,
    RepositoryIdentity,
    RepositoryKey,
    declared_repository_key,
    repository_sort_key,
)

logger = logging.getLogger("sediment.derive.attribution_share")


@dataclass(frozen=True, kw_only=True)
class AttributionSharePolicy:
    """The tunable attribution-share semantics. ``policy_version`` stamps
    every report row's provenance; bump it when tuning any knob so derived
    datasets stay distinguishable. ``attribution`` drives the population and
    attribution classification (the same derivation ``rollout.py`` and
    ``recovery.py`` thread explicitly rather than share tuning for)."""

    attribution: AttributionPolicy = field(default_factory=AttributionPolicy)
    window_days: int = 7
    baseline_window_days: int = 28
    # No default: callers calculate the required sample size via
    # sediment_derive.stats.required_labelled_examples_for_proportion_margin
    # (see sediment report attribution-share --target-margin);
    # derive_attribution_share's own default falls back to MIN_DRIFT_CASES
    # only because that function never reads the field.
    min_cases_for_decline_verdict: int
    policy_version: str = "3"

    def __post_init__(self) -> None:
        if self.window_days <= 0:
            raise ValueError("AttributionSharePolicy.window_days must be positive")
        if self.baseline_window_days <= 0:
            raise ValueError(
                "AttributionSharePolicy.baseline_window_days must be positive"
            )
        if self.min_cases_for_decline_verdict < 0:
            raise ValueError(
                "AttributionSharePolicy.min_cases_for_decline_verdict "
                "must be non-negative"
            )


@dataclass(frozen=True)
class RepoAttributionShare:
    """One repo's notes-attribution share over one window — NOT a fact,
    never persisted (ADR 0001)."""

    org_id: OrgId
    repo: RequiredRepoSlug
    window_start: datetime
    window_end: datetime
    agent_plausible_commits: int  # denominator
    session_commit_observation_attributed: int
    token_similarity_attributed: int
    unattributed: int
    session_commit_observation_share: float  # point estimate
    session_commit_observation_share_ci: tuple[float, float]  # Wilson 95% CI
    provenance: Provenance
    repository_identity: RepositoryIdentity


@dataclass
class AttributionShareResult:
    """Repository shares and counted source, edge, and substrate losses."""

    rows: list[RepoAttributionShare] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)


class AttributionShareAlertKind(StrEnum):
    SUSTAINED_DECLINE = "sustained_decline"
    ZERO_SHARE_NONZERO_ACTIVITY = "zero_share_nonzero_activity"


@dataclass(frozen=True)
class AttributionShareAlert:
    """A material attribution-share verdict for one repo. Typed data only —
    this never pushes, pages, or writes anywhere (ADR 0001: derivations are
    pure). ``baseline`` is None for a repo with no baseline-window row (a
    ``zero_share_nonzero_activity`` alert never needs one)."""

    org_id: OrgId
    repo: RequiredRepoSlug
    kind: AttributionShareAlertKind
    current: RepoAttributionShare
    baseline: RepoAttributionShare | None
    reason: str
    repository_identity: RepositoryIdentity


def derive_attribution_share(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributionSharePolicy | None = None,
    *,
    pushes: list[Push] | None = None,
    candidate_limit: int | None = None,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
    window: tuple[datetime, datetime] | None = None,
    baseline_ends: Mapping[RepositoryKey, datetime] | None = None,
) -> list[RepoAttributionShare]:
    """Derive the org's per-repo notes-attribution share from its facts.

    ``pushes`` narrows the scope, exactly as ``derive_attributions`` accepts
    (default: every push the store holds for the org). One row per repo
    that has at least one agent-plausible commit in scope; a repo with
    pushes but zero agent-plausible commits is excluded from the result
    entirely, not emitted as a zero-share row —
    ``check_attribution_share_alerts`` never sees it and so never raises a
    zero-share alert for a repo with no agent activity to begin with.
    """
    return derive_attribution_share_result(
        store,
        mirrors,
        org_id,
        policy,
        pushes=pushes,
        candidate_limit=candidate_limit,
        note_session_ids_by_commit=note_session_ids_by_commit,
        repository_context=repository_context,
        as_of=as_of,
        window=window,
        baseline_ends=baseline_ends,
    ).rows


def derive_attribution_share_result(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: OrgId,
    policy: AttributionSharePolicy | None = None,
    *,
    pushes: list[Push] | None = None,
    candidate_limit: int | None = None,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
    window: tuple[datetime, datetime] | None = None,
    baseline_ends: Mapping[RepositoryKey, datetime] | None = None,
) -> AttributionShareResult:
    """Derive shares inside one caller-visible Fact snapshot."""
    with store.read_snapshot() as snapshot:
        return _derive_attribution_share_result(
            snapshot,
            mirrors,
            org_id,
            policy,
            pushes=pushes,
            candidate_limit=candidate_limit,
            note_session_ids_by_commit=note_session_ids_by_commit,
            repository_context=repository_context,
            as_of=as_of,
            window=window,
            baseline_ends=baseline_ends,
        )


def _derive_attribution_share_result(
    store,
    mirrors: MirrorManager,
    org_id: OrgId,
    policy: AttributionSharePolicy | None = None,
    *,
    pushes: list[Push] | None = None,
    candidate_limit: int | None = None,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
    window: tuple[datetime, datetime] | None = None,
    baseline_ends: Mapping[RepositoryKey, datetime] | None = None,
) -> AttributionShareResult:
    if window is not None and (
        any(bound.utcoffset() is None for bound in window) or window[0] >= window[1]
    ):
        raise ValueError("report window requires increasing aware bounds")
    result = AttributionShareResult()
    repository_context, as_of, resolved_pushes = _resolve_push_scope(
        store,
        org_id,
        pushes,
        repository_context,
        as_of,
        result.skipped,
        log=logger,
        label="Attribution share",
    )
    policy = policy or AttributionSharePolicy(
        min_cases_for_decline_verdict=MIN_DRIFT_CASES
    )
    attribution_policy = policy.attribution
    provenance = Provenance(
        policy_version=policy.policy_version,
        quarantine_revision=store.quarantine_revision(org_id),
        policy_digest=policy_hash(asdict(policy)),
    )
    by_repo: dict[RepositoryKey, list[Push]] = defaultdict(list)
    for push, resolved in resolved_pushes:
        assert resolved.key is not None
        by_repo[resolved.key].append(push)
    if not by_repo:
        return result
    notes = _resolve_note_bindings(
        store, org_id, repository_context, note_session_ids_by_commit, result.skipped
    )
    spans = set()
    unavailable_spans = set()
    plans = []
    with _pin_mirrors(mirrors, by_repo, result.skipped) as pinned:
        if not pinned:
            return result
        for key in sorted(by_repo, key=repository_sort_key):
            group = by_repo[key]
            end = (
                baseline_ends[key]
                if baseline_ends
                else group[-1].captured_at.astimezone(UTC)
            )
            start = end - timedelta(days=policy.window_days)
            if window is not None:
                start, end = window
            upper = (
                end - timedelta(microseconds=1)
                if window or baseline_ends
                else end
                + timedelta(minutes=attribution_policy.post_push_grace_period_minutes)
            )
            if as_of is not None:
                upper = min(upper, as_of)
            selected = [p for p in group if start <= p.captured_at <= upper]
            if not selected:
                continue
            mirror = mirrors.open_repository(key)
            if mirror is None:
                result.skipped["mirror_absent"] += len(selected)
                for push in selected:
                    membership = indexed_range(
                        push, attribution_policy.max_commits_per_push
                    )
                    if membership is None or membership.unknown:
                        result.skipped["push_membership_unknown"] += 1
                    if membership is not None:
                        for sha in membership.commits:
                            for sid in notes.get(CommitKey(key, sha), ()):
                                unavailable_spans.add((sid, start, upper))
                continue
            tracker = _PushOwners()
            owners = []
            sessions: set[str] = set()
            for push in selected:
                for sha in tracker.claim(
                    mirror,
                    push,
                    attribution_policy.max_commits_per_push,
                    result.skipped,
                ):
                    owners.append((push, sha))
                    sessions.update(notes.get(CommitKey(key, sha), ()))
            if not sessions:
                continue
            for sid in sessions:
                spans.add((sid, start, upper))
            plans.append((key, mirror, start, end, upper, owners, sessions))
        if unavailable_spans and candidate_limit is not None:
            # Preserve the combined row/byte budget without hydrating calls
            # for unavailable Mirrors. Only indexed, qualified Sessions count.
            store.report_share_candidates(
                org_id,
                sorted(spans | unavailable_spans),
                candidate_limit,
                captured_through=as_of,
                check_only=True,
            )
        if not spans:
            return result
        calls = store.report_share_candidates(
            org_id, sorted(spans), candidate_limit, captured_through=as_of
        )
        by_session = defaultdict(list)
        for call in calls:
            by_session[call.session_id].append(
                (call, tokenize(render_scoring_text(call)))
            )
        for key, mirror, window_start, window_end, upper, owners, sessions in plans:
            repo = repository_context.repo_for(key)
            candidates = [
                pair
                for sid in sessions
                for pair in by_session[sid]
                if window_start <= inference_observed_at(pair[0]) <= upper
            ]
            agent_plausible = notes_n = jaccard_n = unattributed_n = 0
            for push, sha in owners:
                close = _window(
                    candidates,
                    push,
                    attribution_policy.token_similarity.lookback_window_minutes,
                    attribution_policy,
                )
                named = notes.get(CommitKey(key, sha), frozenset())
                extended = _window(
                    [pair for pair in candidates if pair[0].session_id in named],
                    push,
                    attribution_policy.session_commit_observation.lookback_window_minutes,
                    attribution_policy,
                )
                if not close and not extended:
                    continue
                agent_plausible += 1
                rows = _attribute_commit(
                    mirror,
                    push,
                    sha,
                    close,
                    extended,
                    attribution_policy,
                    provenance,
                    JaccardScorer(),
                    result.skipped,
                    repository_resolution=repository_context.resolve_fact(push),
                    note_session_ids=named,
                )
                if any(
                    row.attribution_source
                    == AttributionSource.SESSION_COMMIT_OBSERVATION
                    for row in rows
                ):
                    notes_n += 1
                elif rows:
                    jaccard_n += 1
                else:
                    unattributed_n += 1
            if not agent_plausible:
                continue
            result.rows.append(
                RepoAttributionShare(
                    org_id=org_id,
                    repo=repo,
                    window_start=window_start,
                    window_end=window_end,
                    agent_plausible_commits=agent_plausible,
                    session_commit_observation_attributed=notes_n,
                    token_similarity_attributed=jaccard_n,
                    unattributed=unattributed_n,
                    session_commit_observation_share=notes_n / agent_plausible,
                    session_commit_observation_share_ci=wilson_score_interval(
                        notes_n, agent_plausible
                    ),
                    provenance=provenance,
                    repository_identity=key.identity,
                )
            )
    return result


def check_attribution_share_alerts(
    current: list[RepoAttributionShare],
    baseline: list[RepoAttributionShare],
    policy: AttributionSharePolicy,
) -> list[AttributionShareAlert]:
    """Compare two already-derived report rows and flag material declines.

    Pure comparison, no facts or mirrors touched — split from
    ``derive_attribution_share`` so the decline rule can change without
    touching the derivation itself.
    """
    baseline_by_repo = {declared_repository_key(row): row for row in baseline}
    alerts: list[AttributionShareAlert] = []
    for row in sorted(
        current, key=lambda r: repository_sort_key(declared_repository_key(r))
    ):
        base = baseline_by_repo.get(declared_repository_key(row))

        if (
            row.agent_plausible_commits > 0
            and row.session_commit_observation_attributed == 0
        ):
            # Ungated: a notes-dark repo must alert even when token_similarity keeps
            # attributing commits and no baseline exists.
            alerts.append(
                AttributionShareAlert(
                    org_id=row.org_id,
                    repo=row.repo,
                    repository_identity=row.repository_identity,
                    kind=AttributionShareAlertKind.ZERO_SHARE_NONZERO_ACTIVITY,
                    current=row,
                    baseline=base,
                    reason=(
                        f"{row.agent_plausible_commits} agent-plausible commits "
                        "with zero git-notes attribution"
                    ),
                )
            )
            continue

        if base is None:
            continue
        if (
            row.agent_plausible_commits < policy.min_cases_for_decline_verdict
            or base.agent_plausible_commits < policy.min_cases_for_decline_verdict
        ):
            continue
        if (
            row.session_commit_observation_share
            >= base.session_commit_observation_share
        ):
            continue
        # Non-overlap in the declining direction only: current's upper bound
        # must sit below baseline's lower bound. threshold_delta-style fixed
        # drops fire on sampling noise at small counts; only a CI gap is
        # evidence.
        if (
            row.session_commit_observation_share_ci[1]
            >= base.session_commit_observation_share_ci[0]
        ):
            continue
        alerts.append(
            AttributionShareAlert(
                org_id=row.org_id,
                repo=row.repo,
                repository_identity=row.repository_identity,
                kind=AttributionShareAlertKind.SUSTAINED_DECLINE,
                current=row,
                baseline=base,
                reason=(
                    f"session_commit_observation_share declined from {base.session_commit_observation_share:.4f} "
                    f"{base.session_commit_observation_share_ci} to {row.session_commit_observation_share:.4f} "
                    f"{row.session_commit_observation_share_ci}; Wilson CIs no longer overlap"
                ),
            )
        )
    return alerts


def attribution_share_baseline(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributionSharePolicy,
    current: list[RepoAttributionShare],
    *,
    repository_context: RepositoryContext,
) -> list[RepoAttributionShare]:
    """Return the contiguous trailing baseline window preceding each repo's window."""
    current_window_start = {
        declared_repository_key(row): row.window_start for row in current
    }
    if not current_window_start:
        return []
    baseline_start = {
        repo: ws - timedelta(days=policy.baseline_window_days)
        for repo, ws in current_window_start.items()
    }
    older_pushes: list[Push] = [
        push
        for push in store.read_pushes(org_id, captured_through=repository_context.as_of)
        if (key := repository_context.resolve_fact(push).key) in current_window_start
        and baseline_start[key] <= push.captured_at < current_window_start[key]
    ]
    if not older_pushes:
        return []
    baseline_policy = replace(policy, window_days=policy.baseline_window_days)
    return derive_attribution_share(
        store,
        mirrors,
        org_id,
        baseline_policy,
        pushes=older_pushes,
        repository_context=repository_context,
        as_of=repository_context.as_of,
        baseline_ends=current_window_start,
    )
