# SPDX-License-Identifier: AGPL-3.0-or-later
"""Complete repository evidence reads within a caller-owned Fact snapshot."""

import logging
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, datetime
from itertools import islice
from typing import TypeVar

from sediment_core import (
    FactStore,
    OperationalReportLimitExceeded,
    OrgId,
    PullRequestMerge,
    PullRequestRevision,
    REPOSITORY_IDENTITY_LIMIT,
    RepositoryIdentityEvidence,
    RepositorySourceReadKey,
)

from .repository_identity import (
    RepositoryContext,
    build_repository_context,
    repository_identity_evidence_of,
)

_T = TypeVar("_T")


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


def legacy_supplements_from(
    items: Iterable[object],
) -> list[RepositoryIdentityEvidence]:
    """Collect legacy (unidentified) repository witnesses from preloaded Facts."""
    supplements: list[RepositoryIdentityEvidence] = []
    for item in items:
        roles = (
            ("repo", "head_repo")
            if isinstance(item, (PullRequestMerge, PullRequestRevision))
            else ("repo",)
        )
        for role in roles:
            evidence = repository_identity_evidence_of(item, role=role)
            if evidence.repository_id is None:
                supplements.append(evidence)
    return supplements


def decline_preloaded_identified(
    items: Iterable[_T],
    org_id: OrgId,
    as_of: datetime,
    skipped: Counter[str],
    *,
    log: logging.Logger,
    message: str,
) -> list[_T]:
    """Filter preloaded observations when no explicit RepositoryContext was supplied."""
    cutoff = as_of.astimezone(UTC)
    in_scope = [
        item
        for item in items
        if item.org_id == org_id and item.captured_at.astimezone(UTC) <= cutoff
    ]
    declined = sum(item.repository_id is not None for item in in_scope)
    if declined:
        skipped["repository_identity_unresolved"] += declined
        log.warning(message, declined)
    return [item for item in in_scope if item.repository_id is None]


def resolve_derivation_context(
    snapshot: FactStore,
    org_id: OrgId,
    *,
    as_of: datetime | None = None,
    repository_context: RepositoryContext | None = None,
    supplemental_legacy_evidence: Iterable[RepositoryIdentityEvidence] = (),
    implicit_latest: Callable[[RepositoryContext], datetime | None] | None = None,
) -> RepositoryContext:
    """Resolve one RepositoryContext, re-reading once only if an implicit boundary extends it."""
    validated_as_of = validate_context_boundary(org_id, as_of, repository_context)
    if repository_context is not None:
        return repository_context
    supplements = tuple(supplemental_legacy_evidence)
    context = read_repository_context(
        snapshot,
        org_id,
        as_of=validated_as_of,
        supplemental_legacy_evidence=supplements,
    )
    if validated_as_of is None and implicit_latest is not None:
        extended = implicit_latest(context)
        if extended is not None and extended > context.as_of:
            context = read_repository_context(
                snapshot,
                org_id,
                as_of=extended,
                supplemental_legacy_evidence=supplements,
            )
    return context


def read_repository_witness_context(
    snapshot,
    org_id: OrgId,
    *,
    as_of: datetime,
    source_keys: set[RepositorySourceReadKey],
) -> RepositoryContext:
    """Resolve complete names/claims with exact requested source support.

    Compact metadata witnesses cannot replace complete bundle populations or
    their diagnostic counts. Only requested source keys and retained witnesses
    support exact Fact resolution; callers must not assume other source IDs
    are present. The caller owns the snapshot and its historical boundary.
    """
    evidence, renames = snapshot.read_repository_context_witnesses(
        org_id,
        captured_through=as_of,
        source_keys=source_keys,
        limit=REPOSITORY_IDENTITY_LIMIT,
    )
    return build_repository_context(evidence, renames, org_id, as_of=as_of)


def read_repository_context(
    snapshot,
    org_id: OrgId,
    *,
    as_of: datetime | None = None,
    supplemental_legacy_evidence: Iterable[RepositoryIdentityEvidence] = (),
) -> RepositoryContext:
    """Read one bounded population without starting a transaction or reading time.

    An explicit boundary remains authoritative. Without one, the last captured
    repository Fact supplies the boundary; this does not select other Fact families.
    Preloaded legacy APIs may supplement explicit identity absence. Supplements
    join the complete population before resolution, so source conflicts and later
    identified claims remain authoritative. Identified supplements are forbidden.
    """
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError("as_of must be an aware datetime")
    through = as_of or datetime.max.replace(tzinfo=UTC)
    evidence = snapshot.read_repository_identities(
        org_id, captured_through=through, limit=REPOSITORY_IDENTITY_LIMIT
    )
    renames = snapshot.read_repository_renames(
        org_id, captured_through=through, limit=REPOSITORY_IDENTITY_LIMIT
    )
    supplements = tuple(
        islice(supplemental_legacy_evidence, REPOSITORY_IDENTITY_LIMIT + 1)
    )
    if len(supplements) > REPOSITORY_IDENTITY_LIMIT:
        raise OperationalReportLimitExceeded(
            "repository identity supplement population exceeds limit"
        )
    supplements = tuple(
        repository_identity_evidence_of(row, role=row.role) for row in supplements
    )
    if any(
        item.repository_provider is not None
        or item.repository_host is not None
        or item.repository_id is not None
        for item in supplements
    ):
        raise ValueError("repository supplements must be legacy evidence")
    # A preload can repeat the same stored projection. Count that source once,
    # retaining contradictory copies for the resolver to reject. UTC equality
    # keeps distinct daylight-saving folds from concealing a changed timestamp.
    stored = {
        replace(row, captured_at=row.captured_at.astimezone(UTC)) for row in evidence
    }
    evidence = (
        *evidence,
        *(
            row
            for row in supplements
            if replace(row, captured_at=row.captured_at.astimezone(UTC)) not in stored
        ),
    )
    boundary = as_of or max(
        (
            row.captured_at.astimezone(UTC)
            for row in (*evidence, *renames)
            if row.org_id == org_id
        ),
        default=datetime.min.replace(tzinfo=UTC),
    )
    return build_repository_context(evidence, renames, org_id, as_of=boundary)
