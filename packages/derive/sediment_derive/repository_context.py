# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repository evidence reads within a caller-owned Fact snapshot."""

import logging
from collections.abc import Callable, Iterable, Set
from datetime import UTC, datetime

from sediment_core import (
    CIOutcome,
    FactStore,
    FactTable,
    OrgId,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RepositoryIdentityEvidence,
    RepositoryReadKey,
    RepositoryRename,
    RepositorySourceReadKey,
    RequiredRepoSlug,
    SessionCommitObservation,
)

from .repository_identity import (
    RepositoryContext,
    project_validated_fact_evidence,
    resolve_repository_rows,
)

logger = logging.getLogger(__name__)


def validate_context_boundary(
    org_id: OrgId,
    as_of: datetime | None,
    repository_context: RepositoryContext | None,
) -> datetime | None:
    """Validate optional explicit boundary and context alignment."""
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError("as_of must be an aware datetime")
    if repository_context is None:
        return as_of
    if repository_context.org_id != org_id or (
        as_of is not None and repository_context.as_of != as_of.astimezone(UTC)
    ):
        raise ValueError("repository context must match organization and boundary")
    return repository_context.as_of


def resolve_derivation_context(
    snapshot: FactStore,
    org_id: OrgId,
    *,
    as_of: datetime | None = None,
    repository_context: RepositoryContext | None = None,
    implicit_latest: Callable[[RepositoryContext], datetime | None] | None = None,
) -> RepositoryContext:
    """Resolve one RepositoryContext, re-reading once only if an implicit boundary extends it."""
    validated_as_of = validate_context_boundary(org_id, as_of, repository_context)
    if repository_context is not None:
        return repository_context
    context = read_repository_context(snapshot, org_id, as_of=validated_as_of)
    if validated_as_of is None and implicit_latest is not None:
        extended = implicit_latest(context)
        if extended is not None and extended > context.as_of:
            context = read_repository_context(snapshot, org_id, as_of=extended)
    return context


def _resolve(evidence, renames, org_id: OrgId, as_of: datetime) -> RepositoryContext:
    context = resolve_repository_rows(evidence, renames, org_id, as_of=as_of)
    if context.ambiguous_labels:
        logger.info(
            "repository_label_ambiguous org_id=%s count=%s",
            org_id,
            len(context.ambiguous_labels),
        )
    return context


class ScopedRepositoryReader:
    """Resolve selected Facts beside every claim on their Repositories' names.

    The caller owns the snapshot. The context proves only the included Facts,
    so any other source resolves as ``repository_source_absent``.
    """

    def __init__(self, snapshot, org_id: OrgId, as_of: datetime):
        self.snapshot = snapshot
        self.org_id = org_id
        self.as_of = as_of
        self._loaded: set[RepositoryReadKey] = set()
        self._rows: dict[RepositorySourceReadKey, RepositoryIdentityEvidence] = {}
        self._renames: dict[str, RepositoryRename] = {}
        self.context = resolve_repository_rows([], [], org_id, as_of=as_of)

    @property
    def evidence(self) -> list[RepositoryIdentityEvidence]:
        return list(self._rows.values())

    @property
    def renames(self) -> list[RepositoryRename]:
        """Rename Facts in capture order."""
        return sorted(
            self._renames.values(),
            key=lambda row: (row.captured_at.astimezone(UTC), row.rename_id),
        )

    def read(
        self,
        *,
        repositories: Set[RepositoryReadKey] = frozenset(),
        names: Set[RequiredRepoSlug] = frozenset(),
        source_keys: Set[RepositorySourceReadKey] = frozenset(),
    ) -> RepositoryContext:
        """Add stored evidence for the selection and resolve all of it."""
        evidence, renames = self.snapshot.read_repository_evidence(
            self.org_id,
            captured_through=self.as_of,
            repositories=repositories,
            names=names,
            source_keys=source_keys,
        )
        self._rows.update(
            ((row.source_table, row.source_fact_id, row.role), row) for row in evidence
        )
        self._renames.update((row.rename_id, row) for row in renames)
        self._loaded.update(
            (row.repository_provider, row.repository_host, row.repository_id)
            for row in evidence
        )
        self.context = _resolve(
            self._rows.values(), self._renames.values(), self.org_id, self.as_of
        )
        return self.context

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
        """Resolve Facts that the caller loaded from the same snapshot."""
        before = len(self._rows)
        keys: set[RepositoryReadKey] = set()
        anchors: set[RepositorySourceReadKey] = set()
        for facts in populations:
            for fact in facts:
                if isinstance(
                    fact, SessionCommitObservation
                ) and not fact.source_push_id.startswith("local-post-commit:"):
                    anchors.add((FactTable.PUSHES, fact.source_push_id, "repo"))
                for role in ("repo", "head_repo"):
                    if role == "head_repo" and (
                        getattr(fact, "head_repository_id", None) is None
                    ):
                        continue
                    row = project_validated_fact_evidence(fact, role=role)
                    self._rows[row.source_table, row.source_fact_id, role] = row
                    keys.add(
                        (
                            row.repository_provider,
                            row.repository_host,
                            row.repository_id,
                        )
                    )
        keys -= self._loaded
        anchors -= self._rows.keys()
        if keys or anchors or len(self._rows) != before:
            self._loaded |= keys
            return self.read(repositories=keys, source_keys=anchors)
        return self.context


def read_scoped_repository_context(
    snapshot,
    org_id: OrgId,
    *,
    as_of: datetime,
    repositories: Set[RepositoryReadKey] = frozenset(),
    names: Set[RequiredRepoSlug] = frozenset(),
    source_keys: Set[RepositorySourceReadKey] = frozenset(),
) -> RepositoryContext:
    """Resolve selected sources, Repositories or names, not the organization."""
    return ScopedRepositoryReader(snapshot, org_id, as_of).read(
        repositories=repositories, names=names, source_keys=source_keys
    )


def read_repository_context(
    snapshot,
    org_id: OrgId,
    *,
    as_of: datetime | None = None,
) -> RepositoryContext:
    """Resolve every source for a Derivation over the whole organization.

    An explicit boundary remains authoritative. Without one, the newest visible
    repository Fact supplies the boundary. Work over selected Facts uses
    ``ScopedRepositoryReader`` instead.
    """
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError("as_of must be an aware datetime")
    boundary = (
        as_of
        or snapshot.repository_facts_as_of(org_id)
        or datetime.min.replace(tzinfo=UTC)
    )
    evidence, renames = snapshot.read_repository_evidence(
        org_id, captured_through=boundary, repositories=None
    )
    return _resolve(evidence, renames, org_id, boundary)
