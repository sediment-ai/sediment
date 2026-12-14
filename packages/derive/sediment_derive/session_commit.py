# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure historical Session-to-commit observation binding (ADR 0014)."""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
from types import MappingProxyType

from sediment_core import NonEmptyId, OrgId, SessionCommitObservation

from .repository_identity import (
    CommitKey,
    RepositoryContext,
    RepositoryIdentitySkipReason,
    commit_sort_key,
)

SESSION_COMMIT_UNOBSERVED = "session_commit_unobserved"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionCommitBindingResult:
    """Qualified edges and declined observation counts, retaining exact Facts."""

    bindings: Mapping[
        tuple[CommitKey, NonEmptyId], tuple[SessionCommitObservation, ...]
    ]
    skipped: Mapping[RepositoryIdentitySkipReason, int]


def bind_session_commit_keys_result(
    observations: Iterable[SessionCommitObservation],
    org_id: OrgId,
    *,
    as_of: datetime,
    repository_context: RepositoryContext,
) -> SessionCommitBindingResult:
    """Resolve each eligible observation once through its captured source proof."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of must be an aware datetime")
    boundary = as_of.astimezone(UTC)
    if repository_context.org_id != org_id or repository_context.as_of != boundary:
        raise ValueError("repository context must match organization and boundary")
    grouped = {}
    skipped = Counter()
    for item in observations:
        if item.org_id != org_id or item.captured_at.astimezone(UTC) > boundary:
            continue
        resolved = repository_context.resolve_fact(item)
        if resolved.key is None:
            skipped[resolved.reason] += 1
            continue
        key = (CommitKey(resolved.key, item.commit_sha), item.session_id)
        grouped.setdefault(key, []).append(item)
    bindings = {
        key: tuple(
            sorted(
                grouped[key],
                key=lambda item: (
                    item.captured_at.astimezone(UTC),
                    item.observation_id,
                ),
            )
        )
        for key in sorted(grouped, key=lambda key: (commit_sort_key(key[0]), key[1]))
    }
    for reason, count in sorted(skipped.items()):
        logger.warning(
            "Session commit binding declined reason=%s count=%d", reason, count
        )
    return SessionCommitBindingResult(
        MappingProxyType(bindings), MappingProxyType(dict(sorted(skipped.items())))
    )
