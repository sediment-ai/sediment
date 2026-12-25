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
        if as_of.utcoffset() is None:
            raise ValueError("as_of must be an aware datetime")
        self.snapshot = snapshot
        self.org_id = org_id
        self.as_of = as_of
        self._boundary = as_of.astimezone(UTC)
        self._loaded: set[RepositoryReadKey] = set()
        self._rows: dict[
            tuple[RepositorySourceReadKey, tuple[object, ...]],
            RepositoryIdentityEvidence,
        ] = {}
        self._source_keys: set[RepositorySourceReadKey] = set()
        self._renames: dict[str, RepositoryRename] = {}
        self.context = resolve_repository_rows([], [], org_id, as_of=as_of)

    @staticmethod
    def _row_key(
        row: RepositoryIdentityEvidence,
    ) -> tuple[RepositorySourceReadKey, tuple[object, ...]]:
        source_key: RepositorySourceReadKey = (
            row.source_table,
            row.source_fact_id,
            row.role,
        )
        signature = (
            row.org_id,
            row.repo,
            row.repository_provider,
            row.repository_host,
            row.repository_id,
            row.captured_at.astimezone(UTC),
            row.source_push_id,
        )
        return source_key, signature

    @property
    def evidence(self) -> list[RepositoryIdentityEvidence]:
        return sorted(
            self._rows.values(),
            key=lambda row: (
                row.captured_at.astimezone(UTC),
                row.source_table,
                row.source_fact_id,
                row.role,
            ),
        )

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
        expand: bool = True,
    ) -> RepositoryContext:
        """Add stored evidence for the selection and resolve all of it."""
        evidence, renames = self.snapshot.read_repository_evidence(
            self.org_id,
            captured_through=self.as_of,
            repositories=repositories,
            names=names,
            source_keys=source_keys,
            expand=expand,
        )
        for row in evidence:
            key = self._row_key(row)
            self._rows[key] = row
            self._source_keys.add(key[0])
        self._renames.update((row.rename_id, row) for row in renames)
        if expand:
            self._loaded.update(
                (row.repository_provider, row.repository_host, row.repository_id)
                for row in evidence
            )
            self._loaded.update(repositories)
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
                if (
                    fact.org_id != self.org_id
                    or fact.captured_at.utcoffset() is None
                    or fact.captured_at.astimezone(UTC) > self._boundary
                ):
                    continue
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
                    row_key = self._row_key(row)
                    self._rows[row_key] = row
                    self._source_keys.add(row_key[0])
                    keys.add(
                        (
                            row.repository_provider,
                            row.repository_host,
                            row.repository_id,
                        )
                    )
        keys -= self._loaded
        anchors -= self._source_keys
        if keys or anchors:
            return self.read(repositories=keys, source_keys=anchors)
        if len(self._rows) != before:
            self.context = _resolve(
                self._rows.values(), self._renames.values(), self.org_id, self.as_of
            )
        return self.context


def read_scoped_repository_context(
    snapshot,
    org_id: OrgId,
    *,
    as_of: datetime,
    repositories: Set[RepositoryReadKey] = frozenset(),
    names: Set[RequiredRepoSlug] = frozenset(),
    source_keys: Set[RepositorySourceReadKey] = frozenset(),
    expand: bool = True,
) -> RepositoryContext:
    """Resolve selected sources, Repositories or names, not the organization."""
    return ScopedRepositoryReader(snapshot, org_id, as_of).read(
        repositories=repositories,
        names=names,
        source_keys=source_keys,
        expand=expand,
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
