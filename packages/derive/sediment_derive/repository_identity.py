# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure repository resolution from a declared captured population (ADR 0031)."""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from types import MappingProxyType
from typing import Literal, get_args

from pydantic import TypeAdapter
from sediment_core import (
    CIOutcome,
    CommitSha,
    FactTable,
    ForgeHost,
    ForgeProvider,
    NonEmptyId,
    OrgId,
    ProviderRepositoryId,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RepositoryIdentityEvidence,
    RepositoryReadAmbiguous,
    RepositoryReadKey,
    RepositoryRename,
    RequiredRepoSlug,
    SessionCommitObservation,
)
from sediment_core.models import AwareDatetime

RepositoryIdentitySkipReason = Literal[
    "repository_identity_absent",
    "repository_identity_unresolved",
    "repository_identity_conflict",
    "repository_source_absent",
    "repository_mirror_identity_unresolved",
]
REPOSITORY_IDENTITY_SKIP_REASONS = frozenset(get_args(RepositoryIdentitySkipReason))
REPOSITORY_IDENTITY_POLICY_VERSION = "2"
RepositoryRole = Literal["repo", "head_repo"]
SourceKey = tuple[FactTable, NonEmptyId, RepositoryRole]
_PROVIDER = TypeAdapter(ForgeProvider)
_HOST = TypeAdapter(ForgeHost)
_REPOSITORY_ID = TypeAdapter(ProviderRepositoryId)
_ORG = TypeAdapter(OrgId)
_REPO = TypeAdapter(RequiredRepoSlug)
_OPTIONAL_REPO = TypeAdapter(RequiredRepoSlug | None)
_COMMIT = TypeAdapter(CommitSha)
_EVIDENCE = TypeAdapter(RepositoryIdentityEvidence)


@dataclass(frozen=True)
class RepositoryIdentity:
    provider: ForgeProvider
    host: ForgeHost
    repository_id: ProviderRepositoryId

    def __post_init__(self):
        object.__setattr__(self, "provider", _PROVIDER.validate_python(self.provider))
        object.__setattr__(self, "host", _HOST.validate_python(self.host))
        object.__setattr__(
            self, "repository_id", _REPOSITORY_ID.validate_python(self.repository_id)
        )


@dataclass(frozen=True)
class RepositoryKey:
    org_id: OrgId
    identity: RepositoryIdentity

    def __post_init__(self):
        object.__setattr__(self, "org_id", _ORG.validate_python(self.org_id))
        if not isinstance(self.identity, RepositoryIdentity):
            raise ValueError("repository key requires a validated identity")


def declared_repository_key(row) -> RepositoryKey:
    """Build the repository key from a derived row's declared identity."""
    return RepositoryKey(row.org_id, row.repository_identity)


@dataclass(frozen=True)
class CommitKey:
    repository: RepositoryKey
    commit_sha: CommitSha

    def __post_init__(self):
        if not isinstance(self.repository, RepositoryKey):
            raise ValueError("commit key requires a repository key")
        object.__setattr__(self, "commit_sha", _COMMIT.validate_python(self.commit_sha))


@dataclass(frozen=True)
class RepositoryResolution:
    key: RepositoryKey | None = None
    repo: RequiredRepoSlug | None = None
    reason: RepositoryIdentitySkipReason | None = None
    evidence: tuple[RepositoryIdentityEvidence, ...] = ()


def repository_identity_of(
    fact, *, role: RepositoryRole = "repo"
) -> RepositoryIdentity:
    if role not in ("repo", "head_repo"):
        raise ValueError("invalid repository role")
    prefix = "head_repository" if role == "head_repo" else "repository"
    values = tuple(
        getattr(fact, f"{prefix}_{part}") for part in ("provider", "host", "id")
    )
    if any(value is None for value in values):
        raise ValueError("repository identity requires all three components")
    return RepositoryIdentity(*values)


def repository_sort_key(key: RepositoryKey) -> tuple[str, ...]:
    return (
        key.org_id,
        key.identity.provider,
        key.identity.host,
        key.identity.repository_id,
    )


def repository_read_key(key: RepositoryKey) -> RepositoryReadKey:
    """Convert a validated repository key to the core SQL filter contract."""
    if not isinstance(key, RepositoryKey):
        raise ValueError("invalid repository read key")
    return key.identity.provider, key.identity.host, key.identity.repository_id


def commit_sort_key(key: CommitKey) -> tuple[str, ...]:
    return (*repository_sort_key(key.repository), key.commit_sha)


def _source_key(row: RepositoryIdentityEvidence) -> SourceKey:
    return row.source_table, row.source_fact_id, row.role


def _evidence_signature(row: RepositoryIdentityEvidence) -> tuple:
    # Python datetime equality collapses distinct folds with the same tzinfo.
    return (
        *_source_key(row),
        row.org_id,
        row.repo,
        row.repository_provider,
        row.repository_host,
        row.repository_id,
        row.captured_at.astimezone(UTC),
        row.source_push_id,
    )


def _evidence_sort_key(row: RepositoryIdentityEvidence) -> tuple:
    return row.captured_at.astimezone(UTC), *_source_key(row)


def _evidence_representation_key(row: RepositoryIdentityEvidence) -> tuple:
    # Equivalent copies may spell the same instant with different UTC offsets.
    # Preserve an actual supplied projection, selected independently of order.
    return (
        row.captured_at.isoformat(),
        repr(row.captured_at.tzinfo),
        row.captured_at.fold,
    )


def _check_role(row: RepositoryIdentityEvidence) -> None:
    if row.role == "head_repo" and row.source_table not in (
        FactTable.PULL_REQUEST_MERGES,
        FactTable.PULL_REQUEST_REVISIONS,
    ):
        raise ValueError("invalid repository identity evidence")
    is_observation = row.source_table == FactTable.SESSION_COMMIT_OBSERVATIONS
    if is_observation != (row.source_push_id is not None):
        raise ValueError("invalid repository identity evidence")


def _validate_evidence(row: RepositoryIdentityEvidence) -> RepositoryIdentityEvidence:
    try:
        # Validate the core projection without introducing another Fact model.
        validated = _EVIDENCE.validate_python(vars(row))
        _check_role(validated)
        if _evidence_signature(row) != _evidence_signature(validated):
            raise ValueError
        return validated
    except (ValueError, TypeError, AttributeError):
        raise ValueError("invalid repository identity evidence") from None


def _project_fact(fact, role: RepositoryRole) -> RepositoryIdentityEvidence:
    if role not in ("repo", "head_repo"):
        raise ValueError("invalid repository role")
    if isinstance(fact, RepositoryIdentityEvidence):
        if role != fact.role:
            raise ValueError("repository role differs from projection")
        return fact
    if isinstance(fact, Push):
        table, fact_id = FactTable.PUSHES, fact.push_id
    elif isinstance(fact, CIOutcome):
        table, fact_id = FactTable.CI_OUTCOMES, fact.outcome_id
    elif isinstance(fact, SessionCommitObservation):
        table, fact_id = FactTable.SESSION_COMMIT_OBSERVATIONS, fact.observation_id
    elif isinstance(fact, PullRequestMerge):
        table, fact_id = FactTable.PULL_REQUEST_MERGES, fact.merge_id
    elif isinstance(fact, PullRequestRevision):
        table, fact_id = FactTable.PULL_REQUEST_REVISIONS, fact.revision_id
    else:
        raise TypeError("unsupported repository Fact")
    if role == "head_repo" and not isinstance(
        fact, (PullRequestMerge, PullRequestRevision)
    ):
        raise ValueError("repository Fact has no head role")
    prefix = "head_repository" if role == "head_repo" else "repository"
    if getattr(fact, f"{prefix}_id") is None:
        detail = "head repository" if role == "head_repo" else "repository"
        raise ValueError(f"repository Fact has no captured {detail}")
    return RepositoryIdentityEvidence(
        source_table=table,
        source_fact_id=fact_id,
        role=role,
        org_id=fact.org_id,
        repo=getattr(fact, role),
        repository_provider=getattr(fact, f"{prefix}_provider"),
        repository_host=getattr(fact, f"{prefix}_host"),
        repository_id=getattr(fact, f"{prefix}_id"),
        captured_at=fact.captured_at,
        source_push_id=fact.source_push_id
        if isinstance(fact, SessionCommitObservation)
        else None,
    )


_VALIDATED_REPOSITORY_FACTS = (
    Push,
    CIOutcome,
    SessionCommitObservation,
    PullRequestMerge,
    PullRequestRevision,
)


def _source_key_and_fields(fact, role: RepositoryRole):
    if role not in ("repo", "head_repo"):
        raise ValueError("invalid repository role")
    if isinstance(fact, RepositoryIdentityEvidence):
        if role != fact.role:
            raise ValueError("repository role differs from projection")
        return (
            (fact.source_table, fact.source_fact_id, role),
            fact.org_id,
            fact.repo,
            fact.repository_provider,
            fact.repository_host,
            fact.repository_id,
            fact.captured_at,
            fact.source_push_id,
        )
    if isinstance(fact, Push):
        table, fact_id = FactTable.PUSHES, fact.push_id
    elif isinstance(fact, CIOutcome):
        table, fact_id = FactTable.CI_OUTCOMES, fact.outcome_id
    elif isinstance(fact, SessionCommitObservation):
        table, fact_id = FactTable.SESSION_COMMIT_OBSERVATIONS, fact.observation_id
    elif isinstance(fact, PullRequestMerge):
        table, fact_id = FactTable.PULL_REQUEST_MERGES, fact.merge_id
    elif isinstance(fact, PullRequestRevision):
        table, fact_id = FactTable.PULL_REQUEST_REVISIONS, fact.revision_id
    else:
        raise TypeError("unsupported repository Fact")
    if role == "head_repo":
        if not isinstance(fact, (PullRequestMerge, PullRequestRevision)):
            raise ValueError("repository Fact has no head role")
        return (
            (table, fact_id, role),
            fact.org_id,
            fact.head_repo,
            fact.head_repository_provider,
            fact.head_repository_host,
            fact.head_repository_id,
            fact.captured_at,
            None,
        )
    return (
        (table, fact_id, role),
        fact.org_id,
        fact.repo,
        fact.repository_provider,
        fact.repository_host,
        fact.repository_id,
        fact.captured_at,
        fact.source_push_id if isinstance(fact, SessionCommitObservation) else None,
    )


def project_validated_fact_evidence(
    fact, *, role: RepositoryRole = "repo"
) -> RepositoryIdentityEvidence:
    """Project an already-validated Fact model without re-running Pydantic validation."""
    if type(fact) in _VALIDATED_REPOSITORY_FACTS:
        return _project_fact(fact, role)
    return _validate_evidence(_project_fact(fact, role))


def repository_identity_evidence_of(
    fact, *, role: RepositoryRole = "repo"
) -> RepositoryIdentityEvidence:
    """Project one captured role; this declares no external population completeness."""
    return _validate_evidence(_project_fact(fact, role))


@dataclass(frozen=True)
class RepositoryContext:
    """Immutable lookups; counts describe source roles and rename Facts separately."""

    org_id: OrgId
    as_of: AwareDatetime
    skipped: Mapping[RepositoryIdentitySkipReason, int]
    rename_skipped: Mapping[RepositoryIdentitySkipReason, int]
    _sources: Mapping[SourceKey, RepositoryIdentityEvidence] = field(repr=False)
    _resolutions: Mapping[SourceKey, RepositoryResolution] = field(repr=False)
    _names: Mapping[RepositoryKey, tuple[RequiredRepoSlug, ...]] = field(repr=False)
    _labels: Mapping[RepositoryKey, RequiredRepoSlug] = field(repr=False)
    _claims: Mapping[RequiredRepoSlug, frozenset[RepositoryIdentity]] = field(
        repr=False
    )
    _unsafe_slugs: frozenset[RequiredRepoSlug] = field(repr=False)
    # Repositories whose current name the visible evidence can't establish. Their
    # label is only representative; count them, never attach evidence by it.
    ambiguous_labels: frozenset[RepositoryKey] = frozenset()
    _keys_by_identity: Mapping[RepositoryIdentity, RepositoryKey] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )

    def resolve_source(
        self, source_table: FactTable, source_fact_id: NonEmptyId, *, role="repo"
    ) -> RepositoryResolution:
        return self._resolutions.get(
            (source_table, source_fact_id, role),
            RepositoryResolution(reason="repository_source_absent"),
        )

    def resolve_fact(
        self, fact, *, role: RepositoryRole = "repo"
    ) -> RepositoryResolution:
        """Require the supplied Fact's complete projection to match its source."""
        if role == "head_repo" and getattr(fact, "head_repository_id", fact) is None:
            if not isinstance(fact, (PullRequestMerge, PullRequestRevision)):
                return RepositoryResolution(reason="repository_identity_conflict")
            if (
                fact.head_repo is not None
                or fact.head_repository_provider is not None
                or fact.head_repository_host is not None
            ):
                return RepositoryResolution(reason="repository_identity_conflict")
            base = self.resolve_fact(fact, role="repo")
            if base.reason in (
                "repository_identity_conflict",
                "repository_source_absent",
            ):
                return base
            table = (
                FactTable.PULL_REQUEST_MERGES
                if isinstance(fact, PullRequestMerge)
                else FactTable.PULL_REQUEST_REVISIONS
            )
            fact_id = (
                fact.merge_id
                if isinstance(fact, PullRequestMerge)
                else fact.revision_id
            )
            head_key = (table, fact_id, "head_repo")
            if head_key in self._sources or head_key in self._resolutions:
                return RepositoryResolution(reason="repository_identity_conflict")
            return RepositoryResolution(reason="repository_identity_absent")
        try:
            (
                key,
                org_id,
                repo,
                provider,
                host,
                repository_id,
                captured_at,
                source_push_id,
            ) = _source_key_and_fields(fact, role)
            row = self._sources.get(key)
            if row is None:
                # A missing witness cannot establish that caller-supplied keys are valid.
                _validate_evidence(_project_fact(fact, role))
            elif (
                captured_at.utcoffset() is None
                or org_id != row.org_id
                or repo != row.repo
                or provider != row.repository_provider
                or host != row.repository_host
                or repository_id != row.repository_id
                or source_push_id != row.source_push_id
                or (
                    captured_at is not row.captured_at
                    and captured_at.astimezone(UTC) != row.captured_at.astimezone(UTC)
                )
            ):
                return RepositoryResolution(reason="repository_identity_conflict")
            return self.resolve_source(key[0], key[1], role=key[2])
        except (ValueError, TypeError, AttributeError, OverflowError):
            return RepositoryResolution(reason="repository_identity_conflict")

    def resolve_reference(
        self,
        org_id: OrgId,
        repo: RequiredRepoSlug | None,
        *,
        repository_identity: RepositoryIdentity | None = None,
    ) -> RepositoryResolution:
        if org_id != self.org_id:
            try:
                org_id = _ORG.validate_python(org_id)
            except (ValueError, TypeError):
                return RepositoryResolution(reason="repository_identity_unresolved")
            if org_id != self.org_id:
                return RepositoryResolution(reason="repository_identity_unresolved")
        if repository_identity is None:
            try:
                _OPTIONAL_REPO.validate_python(repo)
            except (ValueError, TypeError):
                return RepositoryResolution(reason="repository_identity_unresolved")
            return RepositoryResolution(reason="repository_identity_absent")
        if not isinstance(repository_identity, RepositoryIdentity):
            return RepositoryResolution(reason="repository_identity_unresolved")
        key = self._keys_by_identity.get(repository_identity)
        if key is None:
            try:
                repo = _OPTIONAL_REPO.validate_python(repo)
            except (ValueError, TypeError):
                return RepositoryResolution(reason="repository_identity_unresolved")
            if not repo:
                return RepositoryResolution(reason="repository_identity_absent")
            key = RepositoryKey(org_id, repository_identity)
            names = self._names.get(key, ())
            if repo not in names:
                return RepositoryResolution(reason="repository_identity_unresolved")
            return RepositoryResolution(key, self._labels[key])
        names = self._names.get(key, ())
        if isinstance(repo, str) and repo in names:
            return RepositoryResolution(key, self._labels[key])
        try:
            repo = _OPTIONAL_REPO.validate_python(repo)
        except (ValueError, TypeError):
            return RepositoryResolution(reason="repository_identity_unresolved")
        if not repo:
            return RepositoryResolution(reason="repository_identity_absent")
        if repo not in names:
            return RepositoryResolution(reason="repository_identity_unresolved")
        return RepositoryResolution(key, self._labels[key])

    def select_repository(
        self,
        org_id: OrgId,
        *,
        repo: RequiredRepoSlug | None = None,
        repository_identity: RepositoryIdentity | None = None,
    ) -> RepositoryKey | None:
        """Resolve an operator selector against captured repository identities.

        A name selects its sole captured lifetime and cannot combine multiple
        lifetimes or repair conflicting evidence. Exact IDs require a declared
        name population; a supplied label must belong to that same identity.
        """
        org_id = _ORG.validate_python(org_id)
        if repo is not None:
            repo = _REPO.validate_python(repo)
        if repository_identity is not None and not isinstance(
            repository_identity, RepositoryIdentity
        ):
            raise ValueError("invalid repository selector identity")
        if org_id != self.org_id:
            return None
        if repository_identity is not None:
            key = RepositoryKey(org_id, repository_identity)
            names = self.observed_repo_slugs(key)
            if not names:
                return None
            if repo is not None and repo not in names:
                raise ValueError("repository selector label is not declared")
            return key
        if repo is None:
            raise ValueError("repository selector is absent")
        claims = self._claims.get(repo, frozenset())
        if repo in self._unsafe_slugs or len(claims) > 1:
            raise RepositoryReadAmbiguous()
        if claims:
            key = RepositoryKey(org_id, next(iter(claims)))
            if repo not in self.observed_repo_slugs(key):
                raise RepositoryReadAmbiguous()
            return key
        return None

    def commit_key(
        self,
        org_id: OrgId,
        repo: RequiredRepoSlug,
        commit_sha: CommitSha,
        *,
        repository_identity: RepositoryIdentity | None = None,
    ) -> CommitKey | None:
        result = self.resolve_reference(
            org_id, repo, repository_identity=repository_identity
        )
        if result.key is None:
            return None
        try:
            return CommitKey(result.key, commit_sha)
        except (ValueError, TypeError):
            return None

    def repo_for(self, repository_key: RepositoryKey) -> RequiredRepoSlug:
        """Return the display label; it never proves a location or an attachment."""
        if repository_key in self._labels:
            return self._labels[repository_key]
        raise KeyError("repository key has no eligible label")

    def repository_keys(self) -> tuple[RepositoryKey, ...]:
        """List the complete context's repository keys in deterministic order."""
        return tuple(sorted(self._names, key=repository_sort_key))

    def observed_repo_slugs(
        self, repository_key: RepositoryKey
    ) -> tuple[RequiredRepoSlug, ...]:
        return self._names.get(repository_key, ())

    def mirror_refresh_resolution(
        self,
        source_table: FactTable,
        source_fact_id: NonEmptyId,
        *,
        repo: RequiredRepoSlug,
    ) -> RepositoryResolution:
        """Decline known ambiguous locations; Git itself cannot attest a remote ID."""
        try:
            repo = _OPTIONAL_REPO.validate_python(repo)
        except (ValueError, TypeError):
            return RepositoryResolution(reason="repository_mirror_identity_unresolved")
        result = self.resolve_source(source_table, source_fact_id)
        source = self._sources.get((source_table, source_fact_id, "repo"))
        if result.key is None or source is None or repo in self._unsafe_slugs:
            return RepositoryResolution(reason="repository_mirror_identity_unresolved")
        if repo not in self.observed_repo_slugs(result.key) or self._claims.get(
            repo
        ) != frozenset((result.key.identity,)):
            return RepositoryResolution(reason="repository_mirror_identity_unresolved")
        return result


def _rename_claims(renames, org_id, boundary):
    """Reject contradictory primary/delivery identities without choosing an edge."""
    rows = {}
    groups = {}
    signatures = {}
    conflicts = set()
    for row in renames:
        if row.org_id != org_id or row.captured_at.astimezone(UTC) > boundary:
            continue
        signature = (
            repository_identity_of(row),
            row.old_repo,
            row.new_repo,
            row.source_event_id,
            row.occurred_at.astimezone(UTC) if row.occurred_at else None,
            row.captured_at.astimezone(UTC),
        )
        if row.rename_id in signatures and signatures[row.rename_id] != signature:
            conflicts.add(row.rename_id)
        signatures[row.rename_id] = signature
        rows.setdefault(row.rename_id, []).append(row)
        if row.source_event_id is not None:
            delivery = (
                row.repository_provider,
                row.repository_host,
                row.source_event_id,
            )
            groups.setdefault(delivery, []).append(row)
    for group in groups.values():
        # Capture time and retained primary ID can differ on a redelivery.
        if (
            len(
                {
                    (
                        repository_identity_of(row),
                        row.old_repo,
                        row.new_repo,
                        row.occurred_at.astimezone(UTC) if row.occurred_at else None,
                    )
                    for row in group
                }
            )
            > 1
        ):
            conflicts.update(row.rename_id for row in group)
    valid, claims, unsafe = [], {}, set()
    for row_id, copies in rows.items():
        for row in copies:
            identity = repository_identity_of(row)
            for slug in (row.old_repo, row.new_repo):
                claims.setdefault(slug, set()).add(identity)
                if row_id in conflicts:
                    unsafe.add(slug)
            if row_id not in conflicts:
                valid.append((identity, row.old_repo, row.new_repo, row.occurred_at))
    return valid, claims, unsafe, conflicts


def _current_name(
    names: set[RequiredRepoSlug],
    renames: set[tuple[RequiredRepoSlug, RequiredRepoSlug, datetime | None]],
) -> tuple[RequiredRepoSlug, bool]:
    """Return a Repository's label and whether the evidence establishes it.

    Rename edges give the direction. The forge's own event times order them
    when every edge has a distinct one. Capture time orders nothing: a delayed
    old-name Push can arrive after the rename.
    """
    if len(names) == 1:
        return next(iter(names)), True
    proposals = set()
    if renames:
        out_edges: dict[str, set[str]] = {}
        in_edges: dict[str, set[str]] = {}
        nodes: set[str] = set()
        for old, new, _ in renames:
            out_edges.setdefault(old, set()).add(new)
            in_edges.setdefault(new, set()).add(old)
            nodes.update((old, new))
        roots = [node for node in nodes if not in_edges.get(node)]
        terminals = [node for node in nodes if not out_edges.get(node)]
        is_single_chain = (
            len(roots) == 1
            and len(terminals) == 1
            and all(len(targets) <= 1 for targets in out_edges.values())
            and all(len(sources) <= 1 for sources in in_edges.values())
        )
        if is_single_chain:
            try:
                TopologicalSorter(in_edges).prepare()
            except CycleError:
                is_single_chain = False
        chain_consistent = True
        if is_single_chain:
            # Walk the single chain from root to terminal so any observed event
            # times can be checked for order contradictions even when some
            # timestamps repeat or are absent.
            pos: dict[str, int] = {}
            cursor = roots[0]
            index = 0
            while True:
                pos[cursor] = index
                next_nodes = out_edges.get(cursor)
                if not next_nodes:
                    break
                cursor = next(iter(next_nodes))
                index += 1
            if len(pos) != len(nodes):
                is_single_chain = False
            else:
                timed_steps = sorted(
                    (pos[old], occurred_at)
                    for old, _, occurred_at in renames
                    if occurred_at is not None
                )
                for left_idx, (left_pos, left_time) in enumerate(timed_steps):
                    for right_pos, right_time in timed_steps[left_idx + 1 :]:
                        if left_pos < right_pos and left_time > right_time:
                            chain_consistent = False
                            break
                    if not chain_consistent:
                        break
        if is_single_chain and chain_consistent:
            proposals.add(terminals[0])
        times = {occurred_at for _, _, occurred_at in renames}
        if None not in times and len(times) == len(renames):
            proposals.add(max(renames, key=lambda edge: edge[2])[1])
        if is_single_chain and not chain_consistent:
            return min(names), False
    if len(proposals) == 1:
        return proposals.pop(), True
    return min(names), False


def build_repository_context(
    evidence: Iterable[RepositoryIdentityEvidence],
    renames: Iterable[RepositoryRename],
    org_id: OrgId,
    *,
    as_of: datetime,
) -> RepositoryContext:
    """Validate caller-supplied evidence before resolving repository identities."""

    def checked_renames():
        for row in renames:
            try:
                yield RepositoryRename.model_validate(vars(row))
            except (ValueError, TypeError, AttributeError):
                raise ValueError("invalid repository rename evidence") from None

    return resolve_repository_rows(
        map(_validate_evidence, evidence), checked_renames(), org_id, as_of=as_of
    )


def resolve_repository_rows(
    evidence: Iterable[RepositoryIdentityEvidence],
    renames: Iterable[RepositoryRename],
    org_id: OrgId,
    *,
    as_of: datetime,
) -> RepositoryContext:
    """Resolve validated FactStore projections or decoded bundle records."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of must be an aware datetime")
    org_id = _ORG.validate_python(org_id)
    boundary = as_of.astimezone(UTC)
    sources, conflicts, source_copies = {}, set(), {}
    for row in evidence:
        _check_role(row)
        if row.org_id != org_id or row.captured_at.astimezone(UTC) > boundary:
            continue
        key = _source_key(row)
        if key in sources and _evidence_signature(sources[key]) != _evidence_signature(
            row
        ):
            conflicts.add(key)
        if key not in sources or _evidence_representation_key(
            row
        ) < _evidence_representation_key(sources[key]):
            sources[key] = row
        source_copies.setdefault(key, []).append(row)
    valid_renames, claims, unsafe, rename_conflicts = _rename_claims(
        renames, org_id, boundary
    )
    # Request-local caches avoid re-validating the same repository triples/keys.
    identities: dict[tuple[object, object, object], RepositoryIdentity] = {}
    repo_keys: dict[RepositoryIdentity, RepositoryKey] = {}

    def _identity_for(row: RepositoryIdentityEvidence) -> RepositoryIdentity:
        raw = (row.repository_provider, row.repository_host, row.repository_id)
        cached = identities.get(raw)
        if cached is None:
            cached = repository_identity_of(row)
            identities[raw] = cached
        return cached

    def _key_for(identity: RepositoryIdentity) -> RepositoryKey:
        cached = repo_keys.get(identity)
        if cached is None:
            cached = RepositoryKey(org_id, identity)
            repo_keys[identity] = cached
        return cached

    names, edges = {}, {}
    for identity, old_repo, new_repo, occurred_at in valid_renames:
        key = _key_for(identity)
        names.setdefault(key, set()).update((old_repo, new_repo))
        edges.setdefault(key, set()).add(
            (old_repo, new_repo, occurred_at and occurred_at.astimezone(UTC))
        )
    for key, copies in source_copies.items():
        for row in copies:
            identity = _identity_for(row)
            if row.repo:
                claims.setdefault(row.repo, set()).add(identity)
                if key in conflicts:
                    unsafe.add(row.repo)
    sources = {key: row for key, row in sources.items() if key not in conflicts}
    resolved = {}
    for source_key, row in sources.items():
        identity = _identity_for(row)
        proof: tuple[RepositoryIdentityEvidence, ...] = (row,)
        reason = None
        if (
            row.source_table == FactTable.SESSION_COMMIT_OBSERVATIONS
            and not row.source_push_id.startswith("local-post-commit:")
        ):
            push_key = (FactTable.PUSHES, row.source_push_id, "repo")
            if push_key in conflicts:
                identity, reason = None, "repository_identity_conflict"
            else:
                push = sources.get(push_key)
                if push is None:
                    reason = "repository_source_absent"
                else:
                    proof = tuple(sorted((row, push), key=_evidence_sort_key))
                    source_identity = _identity_for(push)
                    if source_identity != identity:
                        identity, reason = None, "repository_identity_conflict"
                    else:
                        identity = source_identity
        resolved[source_key] = (identity, proof, reason)
        if reason is not None or not row.repo:
            continue
        key = _key_for(identity)
        names.setdefault(key, set()).add(row.repo)
        claims.setdefault(row.repo, set()).add(identity)
    names_map = {key: tuple(sorted(value)) for key, value in names.items()}
    current = {
        key: _current_name(value, edges.get(key, set())) for key, value in names.items()
    }
    keys_by_identity = {key.identity: key for key in names_map}
    context = RepositoryContext(
        org_id,
        boundary,
        MappingProxyType({}),
        MappingProxyType(
            {"repository_identity_conflict": len(rename_conflicts)}
            if rename_conflicts
            else {}
        ),
        MappingProxyType(sources),
        MappingProxyType({}),
        MappingProxyType(names_map),
        MappingProxyType({key: label for key, (label, _) in current.items()}),
        MappingProxyType({key: frozenset(value) for key, value in claims.items()}),
        frozenset(unsafe),
        frozenset(key for key, (_, established) in current.items() if not established),
        MappingProxyType(keys_by_identity),
    )
    results = {
        key: RepositoryResolution(reason="repository_identity_conflict")
        for key in conflicts
    }
    for source_key, (identity, proof, reason) in resolved.items():
        if reason is not None:
            results[source_key] = RepositoryResolution(reason=reason, evidence=proof)
            continue
        row = sources[source_key]
        result = context.resolve_reference(
            org_id, row.repo, repository_identity=identity
        )
        results[source_key] = replace(result, evidence=proof)
    skipped = Counter(
        result.reason for result in results.values() if result.reason is not None
    )
    return replace(
        context,
        skipped=MappingProxyType(dict(sorted(skipped.items()))),
        _resolutions=MappingProxyType(results),
    )
