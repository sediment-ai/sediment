# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Attribution as a pure derivation (ADR 0001).

``derive_attributions`` is a pure function of (facts, mirror, policy): it
reads the org's pushes, Session-to-commit observations, and inference calls
from the fact store, walks each push's commits in the bare mirror, and joins
commits to inference calls — stored ``SessionCommitObservation`` Facts first
(``attribution_source="session_commit_observation"``), the token_similarity guess (token-overlap
similarity) as the universal fallback. Nothing here is persisted: an
``Attribution`` is derived data, recomputable over all history, versioned by
the policy that produced it.

Purity constraints (ADR 0001): every timestamp read here is a fact — the
similarity lookback windows anchor on ``push.captured_at``, never on
wall-clock now, and every tie (equal scores, equal capture times) resolves by
fact identity, never by ingest or read order — so re-running the derivation
months later, or over the same facts ingested in a different order,
reproduces the same results. All fact reads go through the store's default
(quarantine-excluding) read path, and the org's ``quarantine_revision`` folds
into each attribution's provenance alongside the policy version.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from contextlib import closing, contextmanager, ExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum, auto
from itertools import batched

from sediment_core import (
    CommitSha,
    NonEmptyId,
    OrgId,
    Push,
    RequiredRepoSlug,
    normalize_commit_sha,
)
from sediment_core.store import FactReader, PushSummary, ReportInferenceCall

from .diff import CODE_EXTENSIONS, SKIP_PATTERNS
from .inference_call import (
    InferenceCall,
    inference_fact_id,
    inference_observed_at,
    render_scoring_text,
)
from .mirror import MirrorError, MirrorManager, RepoMirror, indexed_range
from .provenance import Provenance, policy_hash
from .repository_context import read_repository_context
from .repository_identity import (
    CommitKey,
    RepositoryContext,
    RepositoryKey,
    RepositoryIdentity,
    RepositoryResolution,
    repository_identity_of,
    repository_read_key,
)
from .session_commit import bind_session_commit_keys_result
from .scoring import JaccardScorer, Scorer
from .similarity import tokenize

logger = logging.getLogger("sediment.derive.attribution")

ATTRIBUTION_IMPLEMENTATION_VERSION = "4"

# (inference call, its token set) — tokenized once, scored many times.
type _ScoringCall = InferenceCall | ReportInferenceCall
type _Candidate = tuple[_ScoringCall, set[str]]


class AttributionSource(StrEnum):
    SESSION_COMMIT_OBSERVATION = auto()
    TOKEN_SIMILARITY = auto()


@dataclass(frozen=True)
class SimilarityPolicy:
    """Similarity threshold and fact-anchored lookback window for one method."""

    min_similarity: float
    lookback_window_minutes: int

    def __post_init__(self) -> None:
        if not isinstance(self.min_similarity, int | float) or isinstance(
            self.min_similarity, bool
        ):
            raise ValueError("min_similarity must be a number")
        if not 0.0 <= self.min_similarity <= 1.0:
            raise ValueError(
                f"min_similarity must be between 0.0 and 1.0 "
                f"(got {self.min_similarity})"
            )
        if (
            type(self.lookback_window_minutes) is not int
            or self.lookback_window_minutes <= 0
        ):
            raise ValueError(
                "lookback_window_minutes must be a positive integer "
                f"(got {self.lookback_window_minutes})"
            )


def _observation_policy() -> SimilarityPolicy:
    return SimilarityPolicy(min_similarity=0.3, lookback_window_minutes=10080)


def _similarity_policy() -> SimilarityPolicy:
    return SimilarityPolicy(min_similarity=0.7, lookback_window_minutes=60)


@dataclass(frozen=True)
class AttributionPolicy:
    """The tunable attribution semantics — what counts as a match and how far
    back to look. ``policy_version`` stamps every attribution's provenance;
    bump it when tuning any knob so derived datasets stay distinguishable."""

    # Include inference calls captured shortly after a push webhook.
    post_push_grace_period_minutes: int = 10
    max_commits_per_push: int = 20
    extensions: tuple[str, ...] = tuple(sorted(CODE_EXTENSIONS))
    exclude_patterns: tuple[str, ...] = tuple(sorted(SKIP_PATTERNS))
    scorer_version: str = JaccardScorer().version
    # A git note proves the session-to-commit edge. The longer window finds the
    # named session, and similarity ranks its inference calls.
    session_commit_observation: SimilarityPolicy = field(
        default_factory=_observation_policy
    )
    # Jaccard searches across the organization, so it uses a narrower window
    # and a higher threshold to limit false positives.
    token_similarity: SimilarityPolicy = field(default_factory=_similarity_policy)
    policy_version: str = ATTRIBUTION_IMPLEMENTATION_VERSION

    def digest(self, scorer: Scorer | None = None) -> str:
        """Include the actual scorer even for experimental scoring runs."""
        return policy_hash(
            {
                **asdict(self),
                "scorer_version": scorer.version if scorer else self.scorer_version,
            }
        )

    def selects(self, path: str) -> bool:
        return path.endswith(self.extensions) and not any(
            part in path for part in self.exclude_patterns
        )

    def __post_init__(self) -> None:
        for values in (self.extensions, self.exclude_patterns):
            if not isinstance(values, tuple) or any(
                not isinstance(value, str) or not value.strip() for value in values
            ):
                raise ValueError("file selectors must be tuples of nonempty strings")
        if not self.extensions or any(
            not ext.startswith(".") for ext in self.extensions
        ):
            raise ValueError("extensions must start with a dot")
        if not self.scorer_version.strip():
            raise ValueError("scorer_version must be nonempty")
        if (
            type(self.post_push_grace_period_minutes) is not int
            or self.post_push_grace_period_minutes < 0
        ):
            raise ValueError(
                "post_push_grace_period_minutes must be a non-negative integer "
                f"(got {self.post_push_grace_period_minutes})"
            )
        if (
            type(self.max_commits_per_push) is not int
            or not 1 <= self.max_commits_per_push <= 100_000
        ):
            raise ValueError(
                "max_commits_per_push must be an integer from 1 to 100000 "
                f"(got {self.max_commits_per_push})"
            )


@dataclass(frozen=True)
class Attribution:
    """The derived join between a completion and a commit — NOT a fact, never
    persisted (ADR 0001). Identity is (repo, commit_sha, file_path): the
    derivation emits at most one attribution per changed file, and a git-notes
    attribution always supersedes a similarity guess for the same key."""

    org_id: OrgId
    repo: RequiredRepoSlug
    commit_sha: CommitSha
    file_path: str
    inference_call_id: NonEmptyId
    session_id: NonEmptyId  # the matched completion's REAL session (ADR 0002)
    similarity_score: float
    attribution_source: AttributionSource
    provenance: Provenance
    repository_identity: RepositoryIdentity
    source_push_id: NonEmptyId | None = None
    session_commit_observation_ids: tuple[NonEmptyId, ...] = ()
    inference_method: NonEmptyId = JaccardScorer().version


@dataclass
class AttributionResult:
    """Attributions plus the closed tally of inputs that couldn't derive."""

    attributions: list[Attribution]
    skipped: Counter[str]

    def __init__(self) -> None:
        self.attributions = []
        self.skipped = Counter()


@contextmanager
def _pin_mirrors(mirrors, keys, skipped):
    if isinstance(mirrors, MirrorManager) and mirrors.snapshot_covers(keys):
        yield True
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(mirrors.read_repository_snapshot(keys))
        except (MirrorError, OSError):
            skipped["push_membership_unknown"] += len(keys)
            yield False
            return
        yield True


class _PushOwners:
    """Track first owners and unresolved ranges within one repository lifetime."""

    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.unknown_heads: set[str] = set()

    def claim(
        self, mirror: RepoMirror, push: Push, limit: int, skipped: Counter[str]
    ) -> list[str]:
        membership = mirror.push_range(push, limit)
        fresh = []
        for sha in membership.commits:
            if sha in self.seen:
                continue
            self.seen.add(sha)
            if self.unknown_heads and not all(
                mirror.heads_precede_commit(sha, batch)
                for batch in batched(sorted(self.unknown_heads), 256)
            ):
                continue
            fresh.append(sha)
        if membership.unknown:
            skipped["push_membership_unknown"] += 1
            if indexed_range(push, limit) is not None:
                self.seen.update(push.commit_shas)
            else:
                self.unknown_heads.add(push.after_sha)
        return fresh


def derive_commit_attributions(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: OrgId,
    commit_sha: CommitSha,
    policy: AttributionPolicy | None = None,
    *,
    repository_context: RepositoryContext,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]],
    repository_key: RepositoryKey | None = None,
    scorer: Scorer | None = None,
    policy_digest: str | None = None,
    skipped: Counter[str] | None = None,
) -> list[Attribution]:
    """Score one commit after finding its earliest eligible stored Push owners.

    The caller supplies complete repository metadata and captured note bindings
    from the same snapshot. An empty note map is authoritative. Stored Push
    projections qualify through their captured identity and name; arbitrary
    preloaded Facts must continue using the stricter full Derivation API.
    """
    commit_sha = normalize_commit_sha(commit_sha)
    if repository_context.org_id != org_id:
        raise ValueError("repository context must match organization")
    if repository_key is not None:
        repository_read_key(repository_key)
        if repository_key.org_id != org_id:
            raise ValueError("repository selector must match organization")
    policy = policy or AttributionPolicy()
    scorer = scorer or JaccardScorer()
    if policy.scorer_version != scorer.version and policy_digest is not None:
        raise ValueError("scorer version differs from the supplied policy digest")
    policy_digest = policy_digest or policy.digest(scorer)
    keys = (
        (repository_key,)
        if repository_key is not None
        else repository_context.repository_keys()
    )
    result = AttributionResult()
    with (
        store.read_snapshot() as snapshot,
        _pin_mirrors(mirrors, keys, result.skipped) as pinned,
    ):
        if not pinned:
            if skipped is not None:
                skipped.update(result.skipped)
            return []
        owners = []
        for key in keys:
            try:
                repo = repository_context.repo_for(key)
            except KeyError:
                result.skipped["repository_identity_unresolved"] += 1
                continue
            mirror = mirrors.open_repository(key)
            with closing(
                snapshot.iter_attribution_pushes(
                    org_id,
                    captured_through=repository_context.as_of,
                    repository_key=repository_read_key(key),
                )
            ) as pushes:
                if mirror is None or not mirror.commit_exists(commit_sha):
                    # Context can also contain CI-only lifetimes. Count only
                    # visible Push evidence that actually needs a range proof.
                    for push in pushes:
                        if mirror is None:
                            result.skipped["mirror_absent"] += 1
                            logger.debug("mirror_absent", extra={"repo": repo})
                        if indexed_range(
                            push, policy.max_commits_per_push
                        ) is None and commit_sha not in (
                            push.before_sha,
                            push.after_sha,
                        ):
                            result.skipped["push_membership_unknown"] += 1
                            break
                        if (
                            push.after_sha == commit_sha
                            or commit_sha in push.commit_shas
                        ):
                            break
                    continue
                owner = _find_commit_owner(
                    pushes,
                    mirror,
                    commit_sha,
                    policy.max_commits_per_push,
                    repository_context,
                    key,
                    result.skipped,
                )
                if owner is not None:
                    push, resolved = owner
                    owners.append((push, resolved, mirror))
        provenance = Provenance(
            policy_version=policy.policy_version,
            quarantine_revision=snapshot.quarantine_revision(org_id),
            policy_digest=policy_digest,
        )
        for push, resolved, mirror in sorted(
            owners, key=lambda item: (item[0].captured_at, item[0].push_id)
        ):
            assert resolved.key is not None
            result.attributions.extend(
                _attribute_owned_commit(
                    snapshot,
                    mirror,
                    push,
                    commit_sha,
                    resolved,
                    policy,
                    scorer,
                    provenance,
                    repository_context.as_of,
                    note_session_ids_by_commit.get(
                        CommitKey(resolved.key, commit_sha), frozenset()
                    ),
                    result.skipped,
                )
            )
        for reason, count in sorted(result.skipped.items()):
            logger.debug("Commit Attribution skipped reason=%s count=%d", reason, count)
        if skipped is not None:
            skipped.update(result.skipped)
        return _support_rows(
            snapshot,
            result.attributions,
            repository_context,
            note_session_ids_by_commit,
        )


def _support_rows(store, rows, context, notes):
    """Project only visible observation IDs matching each winning edge."""
    keys = {
        CommitKey(RepositoryKey(row.org_id, row.repository_identity), row.commit_sha)
        for row in rows
    }
    keys.intersection_update(notes)
    if not keys:
        return rows
    bindings = bind_session_commit_keys_result(
        store.read_session_commit_observations(
            context.org_id,
            as_of=context.as_of,
            repository_commits={
                (repository_read_key(key.repository), key.commit_sha) for key in keys
            },
        ),
        context.org_id,
        as_of=context.as_of,
        repository_context=context,
    ).bindings
    supported = []
    for row in rows:
        key = CommitKey(
            RepositoryKey(row.org_id, row.repository_identity), row.commit_sha
        )
        facts = (
            bindings.get((key, row.session_id), ())
            if row.session_id in notes.get(key, ())
            else ()
        )
        supported.append(
            replace(
                row,
                session_commit_observation_ids=tuple(
                    sorted({fact.observation_id for fact in facts})
                ),
            )
        )
    return supported


def _find_commit_owner(
    pushes: Iterable[PushSummary],
    mirror: RepoMirror,
    commit_sha: CommitSha,
    max_commits: int,
    context: RepositoryContext,
    key: RepositoryKey,
    skipped: Counter[str],
) -> tuple[PushSummary, RepositoryResolution] | None:
    # ponytail: mixed/divergent batches retain per-Push checks. Subdivide batches
    # only if measurements show branch diversity dominates owner discovery.
    for batch in batched(pushes, 256):
        candidates = []
        for push in batch:
            resolved = context.resolve_reference(
                push.org_id,
                push.repo,
                repository_identity=repository_identity_of(push),
            )
            needs_range = (
                indexed_range(push, max_commits) is None
                and resolved.key == key
                and push.after_sha != commit_sha
                and not push.forced
                and push.before_sha is not None
                and push.before_sha not in (commit_sha, push.after_sha)
            )
            candidates.append((push, resolved, needs_range))
            if resolved.key == key and push.after_sha == commit_sha:
                break
        ranges_possible = not mirror.heads_precede_commit(
            commit_sha,
            (push.after_sha for push, _, needs_range in candidates if needs_range),
        )
        # Evaluate diagnostics in source order, stopping at either kind of owner.
        # A direct head cannot bypass an earlier non-head owner in its batch.
        for push, resolved, needs_range in candidates:
            if resolved.key != key:
                skipped[resolved.reason or "repository_identity_unresolved"] += 1
                logger.warning(
                    "Attribution repository declined reason=%s count=1",
                    resolved.reason,
                )
                continue
            if push.after_sha == commit_sha:
                return push, resolved
            membership = indexed_range(push, max_commits)
            if membership is not None and commit_sha not in push.commit_shas:
                continue
            if membership is None:
                if not needs_range or not ranges_possible:
                    continue
                membership = mirror.push_range(push, max_commits)
            if commit_sha in membership.commits:
                return push, resolved
            if membership.unknown:
                skipped["push_membership_unknown"] += 1
                return None
    return None


def _attribute_owned_commit(
    store,
    mirror: RepoMirror,
    push: PushSummary,
    commit_sha: CommitSha,
    resolved: RepositoryResolution,
    policy: AttributionPolicy,
    scorer: Scorer,
    provenance: Provenance,
    as_of: datetime,
    note_session_ids: frozenset[str],
    skipped: Counter[str],
) -> list[Attribution]:
    """Materialize one owner's exact population, releasing it before the next."""
    upper = min(
        as_of,
        push.captured_at + timedelta(minutes=policy.post_push_grace_period_minutes),
    )
    calls = store.read_attribution_candidates(
        push.org_id,
        captured_through=as_of,
        observed_between=(
            push.captured_at
            - timedelta(minutes=policy.token_similarity.lookback_window_minutes),
            upper,
        ),
        note_session_ids=set(note_session_ids),
        notes_observed_between=(
            push.captured_at
            - timedelta(
                minutes=policy.session_commit_observation.lookback_window_minutes
            ),
            upper,
        ),
    )
    candidates = [(call, tokenize(render_scoring_text(call))) for call in calls]
    if not candidates:
        skipped["no_inference_call_candidates"] += 1
        return []
    return _attribute_commit(
        mirror,
        push,
        commit_sha,
        _window(
            candidates, push, policy.token_similarity.lookback_window_minutes, policy
        ),
        _window(
            candidates,
            push,
            policy.session_commit_observation.lookback_window_minutes,
            policy,
        ),
        policy,
        provenance,
        scorer,
        skipped,
        repository_resolution=resolved,
        note_session_ids=note_session_ids,
    )


def derive_attributions(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributionPolicy | None = None,
    *,
    pushes: list[Push] | None = None,
    scorer: Scorer | None = None,
    policy_digest: str | None = None,
    candidates: list[_Candidate] | None = None,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> list[Attribution]:
    """Derive the org's attributions from its facts and mirrors.

    ``pushes`` narrows the scope to the given push facts — the push trigger's
    shape (one webhook derives its own push, not the repo's whole history).
    Default: every push the store holds for the org. Inference calls are read
    once (quarantine-excluded) and only tokenized inside the scope's window
    union; each pushed repo's mirror is opened read-only (never fetches —
    derivations must not touch the network). A repo that was never mirrored,
    or a commit whose objects are gone (force-pushed away, pruned), is
    skipped with a log line, never an error: the facts remain and a later
    re-derivation picks up whatever the mirror then holds.

    ``candidates`` supplies a pre-built, pre-tokenized completion set (the
    shape ``_scope_candidates`` returns), skipping the internal full-table
    read and tokenization. Callers that already built an org-wide set —
    ``derive_attribution_share`` iterating repos — pass it here so the read
    cost stops scaling with repo count. Default ``None``: the
    derivation scopes and tokenizes the org's completions itself.

    A commit reachable from several pushes attributes once, against the
    earliest push's window (closest to when the commit was made). A scoped
    run therefore matches the full derivation except for commits an earlier,
    out-of-scope push already carried — acceptable for the trigger's log
    line; the full-scope run is the authority.
    """
    return derive_attribution_result(
        store,
        mirrors,
        org_id,
        policy,
        pushes=pushes,
        scorer=scorer,
        policy_digest=policy_digest,
        candidates=candidates,
        note_session_ids_by_commit=note_session_ids_by_commit,
        repository_context=repository_context,
        as_of=as_of,
    ).attributions


def derive_attribution_result(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributionPolicy | None = None,
    *,
    pushes: list[Push] | None = None,
    scoring_push_ids: set[str] | None = None,
    scorer: Scorer | None = None,
    policy_digest: str | None = None,
    candidates: list[_Candidate] | None = None,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> AttributionResult:
    """Derive attributions and count fail-soft skips.

    Pushes outside scoring_push_ids still claim commits in chronological order.
    """

    with store.read_snapshot() as snapshot:
        return _derive_attribution_result(
            snapshot,
            mirrors,
            org_id,
            policy,
            pushes=pushes,
            scoring_push_ids=scoring_push_ids,
            scorer=scorer,
            policy_digest=policy_digest,
            candidates=candidates,
            note_session_ids_by_commit=note_session_ids_by_commit,
            repository_context=repository_context,
            as_of=as_of,
        )


def _resolve_push_scope(
    store: FactReader,
    org_id: OrgId,
    pushes: list[Push] | None,
    repository_context: RepositoryContext | None,
    as_of: datetime | None,
    skipped: Counter[str],
    *,
    log: logging.Logger,
    label: str,
) -> tuple[RepositoryContext, datetime | None, list[tuple[Push, RepositoryResolution]]]:
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError("as_of must be an aware datetime")
    if as_of is None and repository_context is not None:
        as_of = repository_context.as_of
    repository_context = repository_context or read_repository_context(
        store, org_id, as_of=as_of
    )
    if repository_context.org_id != org_id or (
        as_of is not None and repository_context.as_of != as_of.astimezone(UTC)
    ):
        raise ValueError("repository context must match organization and boundary")
    if pushes is None:
        pushes = store.read_pushes(org_id, captured_through=as_of)
    # Order by fact identity, not read/arrival order (ADR 0001): captured_at
    # ties break on push_id, so which push's window claims a shared commit is
    # a function of the facts alone.
    ordered_pushes = sorted(
        (
            push
            for push in pushes
            if push.org_id == org_id
            and (
                as_of is None
                or push.captured_at.astimezone(UTC) <= as_of.astimezone(UTC)
            )
        ),
        key=lambda p: (p.captured_at.astimezone(UTC), p.push_id),
    )
    resolved_pushes: list[tuple[Push, RepositoryResolution]] = []
    for push in ordered_pushes:
        resolved = repository_context.resolve_fact(push)
        if resolved.key is None:
            skipped[resolved.reason or "repository_identity_unresolved"] += 1
            log.warning(
                "%s repository declined reason=%s count=1", label, resolved.reason
            )
        else:
            resolved_pushes.append((push, resolved))
    return repository_context, as_of, resolved_pushes


def _resolve_note_bindings(
    store: FactReader,
    org_id: OrgId,
    repository_context: RepositoryContext,
    notes: Mapping[CommitKey, frozenset[str]] | None,
    skipped: Counter[str],
) -> Mapping[CommitKey, frozenset[str]]:
    if notes is not None:
        return notes
    captured_sets: dict[CommitKey, set[str]] = {}
    bindings = bind_session_commit_keys_result(
        store.read_session_commit_observations(org_id, as_of=repository_context.as_of),
        org_id,
        as_of=repository_context.as_of,
        repository_context=repository_context,
    )
    skipped.update(bindings.skipped)
    for commit, session_id in bindings.bindings:
        captured_sets.setdefault(commit, set()).add(session_id)
    return {commit: frozenset(s) for commit, s in captured_sets.items()}


def _derive_attribution_result(
    store: FactReader,
    mirrors: MirrorManager,
    org_id: str,
    policy: AttributionPolicy | None = None,
    *,
    pushes: list[Push] | None = None,
    scoring_push_ids: set[str] | None = None,
    scorer: Scorer | None = None,
    policy_digest: str | None = None,
    candidates: list[_Candidate] | None = None,
    note_session_ids_by_commit: Mapping[CommitKey, frozenset[str]] | None = None,
    repository_context: RepositoryContext | None = None,
    as_of: datetime | None = None,
) -> AttributionResult:
    """Derive attributions inside the caller's fact snapshot."""

    result = AttributionResult()
    repository_context, as_of, resolved_pushes = _resolve_push_scope(
        store,
        org_id,
        pushes,
        repository_context,
        as_of,
        result.skipped,
        log=logger,
        label="Attribution",
    )
    policy = policy or AttributionPolicy()
    scorer = scorer or JaccardScorer()
    if policy.scorer_version != scorer.version and policy_digest is not None:
        raise ValueError("scorer version differs from the supplied policy digest")
    policy_digest = policy_digest or policy.digest(scorer)
    provenance = Provenance(
        policy_version=policy.policy_version,
        quarantine_revision=store.quarantine_revision(org_id),
        policy_digest=policy_digest,
    )
    pushes = [push for push, _ in resolved_pushes]
    if not pushes:
        return result

    # An empty candidate set skips the whole git walk. A caller-supplied
    # org-wide set covers the org's widest window; an individually empty
    # scope then falls through to the per-commit no_match skip. Output stays
    # identical to deriving with a scope-local candidate set.
    if candidates is None:
        candidates = _scope_candidates(
            store, org_id, pushes, policy, captured_through=as_of
        )
    candidates = [
        (call, tokens)
        for call, tokens in candidates
        if getattr(call, "org_id", org_id) == org_id
        and (as_of is None or call.captured_at.astimezone(UTC) <= as_of.astimezone(UTC))
    ]
    if not candidates:
        result.skipped["no_inference_call_candidates"] += len(pushes)
        return result

    note_bindings = _resolve_note_bindings(
        store,
        org_id,
        repository_context,
        note_session_ids_by_commit,
        result.skipped,
    )
    keys = {resolved.key for _, resolved in resolved_pushes}
    owners = {key: _PushOwners() for key in keys}
    with _pin_mirrors(mirrors, keys, result.skipped) as pinned:
        if not pinned:
            return result
        for push, resolved in resolved_pushes:
            assert resolved.key is not None
            mirror = mirrors.open_repository(resolved.key)
            if mirror is None:
                result.skipped["mirror_absent"] += 1
                if indexed_range(push, policy.max_commits_per_push) is None:
                    result.skipped["push_membership_unknown"] += 1
                continue
            commits = owners[resolved.key].claim(
                mirror, push, policy.max_commits_per_push, result.skipped
            )
            if not commits or (
                scoring_push_ids is not None and push.push_id not in scoring_push_ids
            ):
                continue
            # Both windows depend only on (push, policy) — computed once per
            # push, not once per commit.
            org_candidates = _window(
                candidates,
                push,
                policy.token_similarity.lookback_window_minutes,
                policy,
            )
            observed_candidates = _window(
                candidates,
                push,
                policy.session_commit_observation.lookback_window_minutes,
                policy,
            )
            for sha in commits:
                commit_key = CommitKey(resolved.key, sha)
                result.attributions += _attribute_commit(
                    mirror,
                    push,
                    sha,
                    org_candidates,
                    observed_candidates,
                    policy,
                    provenance,
                    scorer,
                    result.skipped,
                    repository_resolution=resolved,
                    note_session_ids=note_bindings.get(commit_key, frozenset()),
                )
    result.attributions = _support_rows(
        store, result.attributions, repository_context, note_bindings
    )
    return result


def _attribute_commit(
    mirror: RepoMirror,
    push: Push | PushSummary,
    commit_sha: str,
    org_candidates: list[_Candidate],
    observed_candidates: list[_Candidate],
    policy: AttributionPolicy,
    provenance: Provenance,
    scorer: Scorer,
    skipped: Counter[str],
    *,
    repository_resolution: RepositoryResolution,
    note_session_ids: frozenset[str] = frozenset(),
) -> list[Attribution]:
    """Attribute one commit's changed code files. Per file, observed-Session
    attribution first: the stored Session-to-commit Fact proves the
    session→commit edge, so a match within the observed Sessions supersedes any
    org-wide guess — even a stronger-scoring one. Only a file left unmatched
    falls back to the token_similarity guess."""
    assert repository_resolution.key is not None
    if repository_resolution.repo is None:
        skipped["repository_identity_absent"] += 1
        return []
    try:
        parsed = mirror.commit_changes(commit_sha)
    except MirrorError as exc:
        skipped["commit_diff_unavailable"] += 1
        logger.warning(
            "commit_diff_unavailable",
            extra={"repo": push.repo, "commit": commit_sha, "error": str(exc)},
        )
        return []
    skipped.update(parsed.skipped)
    scored_files = []
    for fd in parsed.sections:
        if not policy.selects(fd.file_path):
            skipped["file_not_selected"] += 1
            continue
        tokens = tokenize(fd.added_lines + "\n" + fd.deleted_lines)
        if not tokens:
            skipped["unsupported_diff_section"] += 1
            continue
        scored_files.append((fd, tokens))
    if not scored_files:
        if not parsed.sections and not parsed.skipped:
            skipped["no_code_diff"] += 1
        return []

    session_candidates: list[_Candidate] = []
    if note_session_ids:
        session_candidates = [
            (c, t) for c, t in observed_candidates if c.session_id in note_session_ids
        ]

    out: list[Attribution] = []
    for file_diff, diff_tokens in scored_files:
        source = AttributionSource.SESSION_COMMIT_OBSERVATION
        best = _best_match(
            session_candidates,
            diff_tokens,
            policy.session_commit_observation.min_similarity,
            scorer,
        )
        if best is None:
            source = AttributionSource.TOKEN_SIMILARITY
            best = _best_match(
                org_candidates,
                diff_tokens,
                policy.token_similarity.min_similarity,
                scorer,
            )
        if best is None:
            skipped["no_match"] += 1
            continue
        completion, score = best
        out.append(
            Attribution(
                org_id=push.org_id,
                repo=repository_resolution.repo,
                commit_sha=commit_sha,
                file_path=file_diff.file_path,
                inference_call_id=inference_fact_id(completion),
                session_id=completion.session_id,
                similarity_score=score,
                attribution_source=source,
                provenance=provenance,
                repository_identity=repository_resolution.key.identity,
                source_push_id=push.push_id,
                inference_method=scorer.version,
            )
        )
    return out


def _scope_candidates(
    store: FactReader,
    org_id: str,
    pushes: list[Push],
    policy: AttributionPolicy,
    *,
    captured_through: datetime | None = None,
    limit: int | None = None,
    check_only: bool = False,
) -> list[_Candidate]:
    """The org's inference calls inside the scope's widest possible window,
    tokenized once. Reports restrict activity to qualified Sessions separately.

    PostgreSQL applies the absolute inclusive window in SQL and selects only
    response content plus join fields.
    """
    widest = max(
        policy.token_similarity.lookback_window_minutes,
        policy.session_commit_observation.lookback_window_minutes,
    )
    lo = min(p.captured_at for p in pushes) - timedelta(minutes=widest)
    hi = max(p.captured_at for p in pushes) + timedelta(
        minutes=policy.post_push_grace_period_minutes
    )
    calls = store.read_attribution_candidates(
        org_id,
        observed_between=(lo, hi),
        captured_through=captured_through,
        limit=limit,
        check_only=check_only,
    )
    if check_only:
        return []
    return [(call, tokenize(render_scoring_text(call))) for call in calls]


def _window(
    candidates: list[_Candidate],
    push: Push | PushSummary,
    minutes: int,
    policy: AttributionPolicy,
) -> list[_Candidate]:
    """Inference calls captured in the ``minutes`` before the push (plus the
    capture slack after it). Anchored on the push fact's captured_at — not
    wall-clock now — so the window is identical on every re-derivation
    (ADR 0001)."""
    lo = push.captured_at - timedelta(minutes=minutes)
    hi = push.captured_at + timedelta(minutes=policy.post_push_grace_period_minutes)
    return [
        (call, tokens)
        for call, tokens in candidates
        if lo <= inference_observed_at(call) <= hi
    ]


def _best_match(
    candidates: list[_Candidate],
    diff_tokens: set[str],
    floor: float,
    scorer: Scorer,
) -> tuple[_ScoringCall, float] | None:
    """The completion whose text best matches the file's changed lines, or None
    when nothing reaches the floor. Ties (equal score) resolve by earliest
    captured_at, then smallest inference_call_id — fact identity, never ingest or
    read order (ADR 0001)."""
    best: _ScoringCall | None = None
    best_score = 0.0
    for completion, completion_tokens in candidates:
        score = scorer.score(completion_tokens, diff_tokens)
        # <= 0.0: zero overlap is never a match, even under a zero floor.
        if score <= 0.0 or score < floor:
            continue
        if (
            best is None
            or score > best_score
            or (
                score == best_score
                and (
                    inference_observed_at(completion),
                    inference_fact_id(completion),
                )
                < (inference_observed_at(best), inference_fact_id(best))
            )
        ):
            best, best_score = completion, score
    if best is None:
        return None
    return best, best_score
