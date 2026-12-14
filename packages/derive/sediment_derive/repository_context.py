# SPDX-License-Identifier: AGPL-3.0-or-later
"""Complete repository evidence reads within a caller-owned Fact snapshot."""

from collections.abc import Callable
from datetime import UTC, datetime

from sediment_core import (
    FactStore,
    OrgId,
    REPOSITORY_IDENTITY_LIMIT,
    RepositorySourceReadKey,
)

from .repository_identity import (
    RepositoryContext,
    build_repository_context,
)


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
) -> RepositoryContext:
    """Read one bounded population without starting a transaction or reading time.

    An explicit boundary remains authoritative. Without one, the last captured
    repository Fact supplies the boundary; this does not select other Fact families.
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
    boundary = as_of or max(
        (
            row.captured_at.astimezone(UTC)
            for row in (*evidence, *renames)
            if row.org_id == org_id
        ),
        default=datetime.min.replace(tzinfo=UTC),
    )
    return build_repository_context(evidence, renames, org_id, as_of=boundary)
