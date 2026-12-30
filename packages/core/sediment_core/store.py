# SPDX-License-Identifier: AGPL-3.0-or-later
"""Complete private PostgreSQL fact store and bounded derivation reads."""

from __future__ import annotations

import copy
import json
import logging
import math
import time
from collections import Counter, defaultdict
from collections.abc import (
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Set,
)
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from itertools import groupby
from typing import Annotated, Literal, TypeVar, get_args

from pydantic import BaseModel, Field, TypeAdapter
from sqlalchemy import (
    Column,
    Integer,
    Table,
    Text,
    and_,
    bindparam,
    case,
    column as sql_column,
    event,
    false,
    func,
    inspect,
    literal,
    null,
    or_,
    select,
    text,
    tuple_,
    true,
    union,
    union_all,
)
from sqlalchemy.dialects.postgresql import (
    ARRAY,
    JSON,
    TSTZMULTIRANGE,
    Range,
    aggregate_order_by,
    array,
    distinct_on,
    insert,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from . import evidence
from .evidence import (
    ContextCommitAnchor,
    ContextCommitMatch,
    ContextScanMetadata,
    ContextScanSession,
    EvidenceCallMetadata,
    EvidenceInventory,
    EvidenceManifest,
    EvidencePartSource,
    EvidenceRead,
    EvidenceReadError,
    EvidenceReadItem,
    EvidenceReference,
    project_evidence_inventory,
    project_evidence_manifest,
    project_evidence_read,
    validate_evidence_references,
)
from .models import (
    AgentHarness,
    AttestationSource,
    AwareDatetime,
    CallRef,
    CallRefKind,
    CIOutcome,
    CIProvider,
    CIResult,
    CommitSha,
    ComputeAllocation,
    ComputeAllocationSource,
    DecisionVerdictKind,
    DeveloperDecision,
    EditObservation,
    FactTable,
    ForgeProvider,
    ForgeHost,
    ProviderRepositoryId,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InferenceMessagePart,
    InteractionMode,
    NonEmptyId,
    OrgId,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RequiredRepoSlug,
    RepositoryRename,
    QuarantineAction,
    QuarantineRecord,
    RejectedEdit,
    RetryLinkage,
    SessionCommitObservation,
    ToolCallObservation,
    ToolCallPart,
    TransformationReason,
    VendorRetentionMetric,
    VendorRetentionObservation,
)
from .postgres_engine import (
    create_postgres_engine,
    database_operation_error,
)
from . import postgres_schema as schema
from .postgres_schema import (
    compute_allocations,
    developer_decisions,
    edit_observations,
    fact_quarantine,
    inference_call_aliases,
    inference_calls,
    rejected_edits,
    repositories,
    retry_linkages,
    sessions,
    tool_call_observations,
    vendor_retention_observations,
)
from .redaction import redact_fact

_FACT_TABLE_BY_VALUE = {member.value: member for member in FactTable}
_GATEWAY_PROVIDER_BY_VALUE = {member.value: member for member in GatewayProvider}
_AGENT_HARNESS_BY_VALUE = {member.value: member for member in AgentHarness}
_INTERACTION_MODE_BY_VALUE = {member.value: member for member in InteractionMode}
_COMPUTE_ALLOCATION_SOURCE_BY_VALUE = {
    member.value: member for member in ComputeAllocationSource
}


def _repository_relation(table: Table):
    """One Fact table's public columns, with interned identities joined back.

    Reads use this relation, so ``repository_pk`` never leaves the store.
    PostgreSQL drops the outer joins when a read needs no identity column, and
    turns them into inner joins under an identity filter.
    """
    columns = [c for c in table.c if not c.name.endswith("repository_pk")]
    source = table
    for prefix in ("repository", "head_repository"):
        if f"{prefix}_pk" not in table.c:
            continue
        interned = repositories.alias(f"{table.name}_{prefix}")
        source = source.outerjoin(
            interned,
            and_(
                interned.c.org_id == table.c.org_id,
                interned.c.repository_pk == table.c[f"{prefix}_pk"],
            ),
        )
        columns.extend(
            (
                interned.c.provider.label(f"{prefix}_provider"),
                interned.c.host.label(f"{prefix}_host"),
                interned.c.provider_repository_id.label(f"{prefix}_id"),
            )
        )
        if prefix == "repository" and table in (
            schema.pushes,
            schema.pull_request_merges,
            schema.pull_request_revisions,
        ):
            columns.append(interned.c.provider.label("provider"))
    if table is schema.pushes:
        listed = schema.push_commits.c
        columns.append(
            func.coalesce(
                select(
                    func.array_agg(
                        aggregate_order_by(listed.commit_sha, listed.ordinal)
                    )
                )
                .where(
                    listed.org_id == table.c.org_id,
                    listed.repository_pk == table.c.repository_pk,
                    listed.push_id == table.c.push_id,
                )
                .scalar_subquery(),
                literal([], type_=ARRAY(Text)),
            ).label("commit_shas")
        )
    return select(*columns).select_from(source).subquery(table.name)


ci_outcomes = _repository_relation(schema.ci_outcomes)
pushes = _repository_relation(schema.pushes)
session_commit_observations = _repository_relation(schema.session_commit_observations)
pull_request_merges = _repository_relation(schema.pull_request_merges)
pull_request_revisions = _repository_relation(schema.pull_request_revisions)
repository_renames = _repository_relation(schema.repository_renames)


def _active_quarantined_select(org_id: str):
    latest_actions = (
        select(
            fact_quarantine.c.fact_table,
            fact_quarantine.c.fact_id,
            fact_quarantine.c.action,
        )
        .ext(distinct_on(fact_quarantine.c.fact_table, fact_quarantine.c.fact_id))
        .where(fact_quarantine.c.org_id == org_id)
        .order_by(
            fact_quarantine.c.fact_table,
            fact_quarantine.c.fact_id,
            fact_quarantine.c.quarantine_revision.desc(),
        )
        .subquery()
    )
    return select(latest_actions.c.fact_table, latest_actions.c.fact_id).where(
        latest_actions.c.action == QuarantineAction.QUARANTINE.value
    )


def _active_quarantined_cte(org_id: str, name: str = "active_quarantined"):
    return _active_quarantined_select(org_id).cte(name)


_FACT_TABLES = {
    FactTable.INFERENCE_CALLS: inference_calls,
    FactTable.DEVELOPER_DECISIONS: developer_decisions,
    FactTable.EDIT_OBSERVATIONS: edit_observations,
    FactTable.REJECTED_EDITS: rejected_edits,
    FactTable.RETRY_LINKAGES: retry_linkages,
    FactTable.VENDOR_RETENTION_OBSERVATIONS: vendor_retention_observations,
    FactTable.TOOL_CALL_OBSERVATIONS: tool_call_observations,
    FactTable.SESSION_COMMIT_OBSERVATIONS: session_commit_observations,
    FactTable.CI_OUTCOMES: ci_outcomes,
    FactTable.PUSHES: pushes,
    FactTable.PULL_REQUEST_MERGES: pull_request_merges,
    FactTable.PULL_REQUEST_REVISIONS: pull_request_revisions,
    FactTable.REPOSITORY_RENAMES: repository_renames,
    FactTable.COMPUTE_ALLOCATIONS: compute_allocations,
}

# Tables as stored, for writes, counts and reads by ``repository_pk``.
_STORED_TABLES = {
    fact_table: schema.metadata.tables[fact_table.value] for fact_table in FactTable
}

# Rows of one Fact family that a training read may load.
TRAINING_FACT_ROW_LIMIT = 50_000
# A tool call has two halves, and most shell commands turn out not to be edits.
# Bounded reads omit their content.
TOOL_CALL_OBSERVATION_ROW_LIMIT = 200_000
TOOL_CALL_CONTENT_BYTES_LIMIT = 256 * 1024 * 1024

# Encoded TEXT budgets precede transfer and canonical Python decoding. These
# are execution capacity limits, independent of Derivation policy versions.
INFERENCE_REPORT_ROW_LIMIT = 50_000
INFERENCE_CALL_ROW_BYTES_LIMIT = 64 * 1024 * 1024
INFERENCE_SESSION_BYTES_LIMIT = 256 * 1024 * 1024
INFERENCE_PROJECTION_BYTES_LIMIT = 256 * 1024 * 1024
INFERENCE_ALIAS_BYTES_LIMIT = 256 * 1024 * 1024


class RepositoryIdentityConflict(ValueError):
    """A retained repository Fact contradicts the submitted identity."""


@dataclass(frozen=True)
class RepositoryFactReceipt:
    fact_id: NonEmptyId
    stored: bool
    fact: (
        Push
        | CIOutcome
        | SessionCommitObservation
        | PullRequestMerge
        | PullRequestRevision
        | RepositoryRename
    )


@dataclass(frozen=True)
class RepositoryIdentityEvidence:
    """One captured repository role and its exact source Fact."""

    source_table: Literal[
        FactTable.PUSHES,
        FactTable.CI_OUTCOMES,
        FactTable.SESSION_COMMIT_OBSERVATIONS,
        FactTable.PULL_REQUEST_MERGES,
        FactTable.PULL_REQUEST_REVISIONS,
    ]
    source_fact_id: NonEmptyId
    role: Literal["repo", "head_repo"]
    org_id: OrgId
    repo: RequiredRepoSlug | None
    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId
    captured_at: AwareDatetime


RepositorySourceReadKey = tuple[FactTable, NonEmptyId, Literal["repo", "head_repo"]]
_REPOSITORY_SOURCE_KEY = TypeAdapter(RepositorySourceReadKey)
_REPOSITORY_SOURCE_ROLES: tuple[tuple[FactTable, str], ...] = (
    (FactTable.PUSHES, "repo"),
    (FactTable.CI_OUTCOMES, "repo"),
    (FactTable.SESSION_COMMIT_OBSERVATIONS, "repo"),
    (FactTable.PULL_REQUEST_MERGES, "repo"),
    (FactTable.PULL_REQUEST_MERGES, "head_repo"),
    (FactTable.PULL_REQUEST_REVISIONS, "repo"),
    (FactTable.PULL_REQUEST_REVISIONS, "head_repo"),
)
_REPOSITORY_FACT_TABLES = frozenset(
    {
        FactTable.REPOSITORY_RENAMES,
        *(fact_table for fact_table, _ in _REPOSITORY_SOURCE_ROLES),
    }
)


_IDENTITY_PARTS = ("provider", "host", "id")
_REPOSITORY_COMPONENTS = tuple(f"repository_{part}" for part in _IDENTITY_PARTS)


_REPO_FACT_CONFLICT_FIELDS: dict[type, tuple[str, ...]] = {
    Push: (
        "provider",
        "ref",
        "before_sha",
        "after_sha",
        "commit_shas",
        "commit_coverage",
        "declared_commit_count",
    ),
    SessionCommitObservation: ("commit_sha", "session_id", "attestation"),
    # Delivery metadata, the display name and the run location can differ
    # between retries. Any other difference contradicts the retained attempt.
    CIOutcome: (
        "provider",
        "ci_instance_host",
        "run_id",
        "run_attempt",
        "attestation",
        "commit_sha",
        "branch",
        "result",
        "workflow_id",
        "workflow_path",
        "workflow_name",
        "provider_result",
        "error_type",
        "reason",
        "pr_numbers",
        "occurred_at",
    ),
    PullRequestMerge: (
        "provider",
        "pr_number",
        "head_sha",
        "base_sha",
        "head_repository_provider",
        "head_repository_host",
        "head_repository_id",
        "merge_commit_sha",
    ),
    PullRequestRevision: (
        "provider",
        "pr_number",
        "head_sha",
        "base_sha",
        "head_repository_provider",
        "head_repository_host",
        "head_repository_id",
    ),
    RepositoryRename: ("old_repo", "new_repo", "source_event_id", "occurred_at"),
}
_REPO_FACT_NATURAL_COLS: dict[type, tuple[str, ...]] = {
    Push: ("ref", "before_sha", "after_sha"),
    SessionCommitObservation: ("commit_sha", "session_id", "attestation"),
    PullRequestMerge: ("pr_number",),
    PullRequestRevision: ("pr_number", "head_sha", "base_sha"),
}


def _forge_scoped(fact: object) -> bool:
    """A run or rename delivery ID belongs to one Repository in its forge."""
    return isinstance(fact, CIOutcome) or (
        isinstance(fact, RepositoryRename) and fact.source_event_id is not None
    )


def _repository_natural_conditions(table, fact: object) -> list[object]:
    conditions: list[object] = [table.c.org_id == fact.org_id]
    if isinstance(fact, RepositoryRename) and fact.source_event_id is None:
        return [*conditions, table.c.rename_id == fact.rename_id]
    components = (
        _REPOSITORY_COMPONENTS[:2] if _forge_scoped(fact) else _REPOSITORY_COMPONENTS
    )
    conditions.extend(table.c[c] == getattr(fact, c) for c in components)
    if isinstance(fact, RepositoryRename):
        conditions.append(table.c.source_event_id == fact.source_event_id)
    elif isinstance(fact, CIOutcome):
        conditions.extend(
            (
                table.c.provider == fact.provider,
                table.c.ci_instance_host.is_not_distinct_from(fact.ci_instance_host),
                table.c.run_id == fact.run_id,
                table.c.run_attempt.is_not_distinct_from(fact.run_attempt),
                table.c.attestation == fact.attestation,
            )
        )
    else:
        conditions.extend(
            table.c[c].is_not_distinct_from(getattr(fact, c))
            for c in _REPO_FACT_NATURAL_COLS.get(type(fact), ())
        )
    return conditions


def _intern_repository(
    connection: Connection, org_id: OrgId, key: RepositoryReadKey
) -> int:
    """Return one identity's internal key, inserting it when it is new.

    A conflicting insert waits for the other writer. The writer's READ
    COMMITTED transaction then sees that row in the following statement.
    """
    identity = dict(
        zip(
            ("org_id", "provider", "host", "provider_repository_id"),
            (org_id, *key),
            strict=True,
        )
    )
    inserted = connection.execute(
        insert(repositories)
        .values(**identity)
        .on_conflict_do_nothing(
            index_elements=("org_id", "provider", "host", "provider_repository_id")
        )
        .returning(repositories.c.repository_pk)
    ).scalar_one_or_none()
    if inserted is not None:
        return inserted
    return connection.execute(
        select(repositories.c.repository_pk).where(
            *(repositories.c[name] == value for name, value in identity.items())
        )
    ).scalar_one()


def _repository_row(
    connection: Connection, fact: object, table: Table, values: dict[str, object]
) -> dict[str, object]:
    """Replace a Fact's public identities with keys interned in its transaction."""
    keys = {
        prefix: tuple(getattr(fact, f"{prefix}_{part}") for part in _IDENTITY_PARTS)
        for prefix in ("repository", "head_repository")
        if getattr(fact, f"{prefix}_id", None) is not None
    }
    # One order for every writer, so two pull requests can't deadlock.
    interned = {
        key: _intern_repository(connection, fact.org_id, key)
        for key in sorted(set(keys.values()))
    }
    return {name: values[name] for name in values if name in table.c} | {
        f"{prefix}_pk": interned[key] for prefix, key in keys.items()
    }


def _repository_receipt(
    connection: Connection,
    fact: object,
    fact_table: FactTable,
    values: dict[str, object],
) -> RepositoryFactReceipt:
    table, stored_table = _FACT_TABLES[fact_table], _STORED_TABLES[fact_table]
    primary_key = _FACT_PRIMARY_KEYS[fact_table].name
    natural = and_(*_repository_natural_conditions(table, fact))
    claimed = False
    if _forge_scoped(fact):
        # The UNIQUE index covers one Repository. Serialize writers of this forge
        # ID, so a second Repository can't also claim it.
        scope = [fact_table.value, fact.org_id, *_repository_forge_id(fact)]
        connection.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(json.dumps(scope), literal(0))
                )
            )
        )
        claimed = connection.execute(select(1).where(natural)).first() is not None
    if not claimed:
        # Roll back any newly interned Repository key when the Fact itself is a
        # non-conflicting duplicate (e.g. a deleted-fork redelivery carrying a
        # previously unseen head_repository_id), so stored=False leaves no
        # unreferenced row in `repositories`.
        savepoint = connection.begin_nested()
        stored = connection.execute(
            insert(stored_table)
            .values(**_repository_row(connection, fact, stored_table, values))
            .on_conflict_do_nothing()
            .returning(stored_table.c[primary_key])
        ).scalar_one_or_none()
        if stored is not None:
            if isinstance(fact, Push) and fact.commit_shas:
                connection.execute(
                    _INSERT_PUSH_COMMITS,
                    {"push_id": stored, "commits": fact.commit_shas},
                )
            savepoint.commit()
            return RepositoryFactReceipt(getattr(fact, primary_key), True, fact)
        savepoint.rollback()
    rows = (
        connection.execute(
            select(table).where(
                or_(table.c[primary_key] == getattr(fact, primary_key), natural)
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != 1:
        raise RepositoryIdentityConflict(
            "repository Fact identity conflicts with retained evidence"
        )
    retained = type(fact).model_validate(dict(rows[0]))
    fields = [
        "org_id",
        *_REPOSITORY_COMPONENTS,
        *_REPO_FACT_CONFLICT_FIELDS.get(type(fact), ()),
    ]
    if isinstance(fact, (PullRequestMerge, PullRequestRevision)) and None in (
        fact.head_repository_id,
        retained.head_repository_id,
    ):
        # A redelivery after the fork's deletion lacks its head; it doesn't
        # contradict the retained one.
        fields = [name for name in fields if not name.startswith("head_repository_")]
    if any(getattr(fact, name) != getattr(retained, name) for name in fields):
        raise RepositoryIdentityConflict(
            "repository Fact identity conflicts with retained evidence"
        )
    return RepositoryFactReceipt(getattr(retained, primary_key), False, retained)


def _repository_forge_id(fact: CIOutcome | RepositoryRename) -> tuple[object, ...]:
    forge = (fact.repository_provider, fact.repository_host)
    if isinstance(fact, CIOutcome):
        return (
            *forge,
            fact.provider,
            fact.ci_instance_host,
            fact.run_id,
            fact.run_attempt,
            fact.attestation,
        )
    return *forge, fact.source_event_id


# Two bound values per key leave headroom below PostgreSQL's 65,535
# bind-parameter ceiling for tenancy and time-bound predicates.
COMPOSITE_FILTER_KEY_LIMIT = 30_000
RepositoryReadKey = tuple[ForgeProvider, ForgeHost, ProviderRepositoryId]
RepositoryCommitReadKey = tuple[RepositoryReadKey, CommitSha]
RepositoryPRReadKey = tuple[
    RepositoryReadKey, Annotated[int, Field(ge=1, le=2**63 - 1, strict=True)]
]
_COMMIT_SHA = TypeAdapter(CommitSha)
_REQUIRED_REPO_SLUG = TypeAdapter(RequiredRepoSlug)
_REPOSITORY_READ_KEY = TypeAdapter(RepositoryReadKey)
_REPOSITORY_COMMIT_READ_KEY = TypeAdapter(RepositoryCommitReadKey)
_REPOSITORY_PR_READ_KEY = TypeAdapter(RepositoryPRReadKey)


class RepositoryReadAmbiguous(ValueError):
    """A read selector identifies more than one retained repository namespace."""


def _in_rows(columns, rows):
    """Match composite keys through one array per column, whatever their number."""
    if not rows:
        return false()
    arrays = zip(columns, zip(*rows, strict=True), strict=True)
    return tuple_(*columns).in_(
        select(
            *(
                func.unnest(literal(list(items), type_=ARRAY(column.type)))
                for column, items in arrays
            )
        )
    )


def _repository_filter(table, keys: set[RepositoryReadKey]):
    """Match Repositories by public identity."""
    return _in_rows(
        [table.c[name] for name in _REPOSITORY_COMPONENTS],
        sorted(_REPOSITORY_READ_KEY.validate_python(key) for key in keys),
    )


def _repository_selector_condition(table, key: RepositoryReadKey):
    try:
        provider, host, repository_id = _REPOSITORY_READ_KEY.validate_python(key)
    except (ValueError, TypeError):
        raise ValueError("invalid repository selector") from None
    return and_(
        table.c.repository_provider == provider,
        table.c.repository_host == host,
        table.c.repository_id == repository_id,
    )


def _repository_value_filter(table, value_column, qualified_keys, *, pr: bool = False):
    """Match (Repository, commit) or (Repository, pull request) keys."""
    adapter = _REPOSITORY_PR_READ_KEY if pr else _REPOSITORY_COMMIT_READ_KEY
    try:
        rows = {
            (*key, value) for key, value in map(adapter.validate_python, qualified_keys)
        }
    except (ValueError, TypeError):
        raise ValueError("invalid qualified repository filter") from None
    return _in_rows(
        [*(table.c[name] for name in _REPOSITORY_COMPONENTS), value_column],
        sorted(rows),
    )


def _ci_run_namespace(columns) -> tuple[object, ...]:
    """Columns that identify one run whatever Repository or source it names."""
    return (
        columns.repository_provider,
        columns.repository_host,
        columns.provider,
        # Row comparison drops NULLs, and no host is empty.
        func.coalesce(columns.ci_instance_host, ""),
        columns.run_id,
    )


class OperationalReportLimitExceeded(ValueError):
    """A bounded operational read exceeded its fixed evidence limit."""


_SESSION_FACT_TABLE_ORDER = (
    FactTable.INFERENCE_CALLS,
    FactTable.DEVELOPER_DECISIONS,
    FactTable.EDIT_OBSERVATIONS,
    FactTable.REJECTED_EDITS,
    FactTable.RETRY_LINKAGES,
    FactTable.VENDOR_RETENTION_OBSERVATIONS,
    FactTable.TOOL_CALL_OBSERVATIONS,
    FactTable.COMPUTE_ALLOCATIONS,
    FactTable.SESSION_COMMIT_OBSERVATIONS,
)
_SESSION_FACT_TABLES = frozenset(_SESSION_FACT_TABLE_ORDER)
_FACT_PRIMARY_KEYS = {
    FactTable.REPOSITORY_RENAMES: repository_renames.c.rename_id,
    FactTable.INFERENCE_CALLS: inference_calls.c.inference_call_id,
    FactTable.DEVELOPER_DECISIONS: developer_decisions.c.decision_id,
    FactTable.EDIT_OBSERVATIONS: edit_observations.c.observation_id,
    FactTable.REJECTED_EDITS: rejected_edits.c.rejection_id,
    FactTable.RETRY_LINKAGES: retry_linkages.c.retry_linkage_id,
    FactTable.VENDOR_RETENTION_OBSERVATIONS: (
        vendor_retention_observations.c.retention_observation_id
    ),
    FactTable.TOOL_CALL_OBSERVATIONS: tool_call_observations.c.observation_id,
    FactTable.SESSION_COMMIT_OBSERVATIONS: session_commit_observations.c.observation_id,
    FactTable.CI_OUTCOMES: ci_outcomes.c.outcome_id,
    FactTable.PUSHES: pushes.c.push_id,
    FactTable.PULL_REQUEST_MERGES: pull_request_merges.c.merge_id,
    FactTable.PULL_REQUEST_REVISIONS: pull_request_revisions.c.revision_id,
    FactTable.COMPUTE_ALLOCATIONS: compute_allocations.c.allocation_id,
}
# Derived from a Fact at insert; never part of it.
_PHYSICAL_CALL_COLUMNS = (
    "input_messages_bytes",
    "output_messages_bytes",
    "raw_bytes",
)
# A retry can differ in these and still report the same event.
_RECEIPT_COLUMNS = frozenset({"captured_at", "raw", "ingest_transformations"})

logger = logging.getLogger(__name__)


def _log_redaction(
    table: FactTable,
    fact_id: str,
    counts: Mapping[TransformationReason, int],
    stored: bool,
) -> None:
    if not counts:
        return
    summary = ",".join(
        f"{reason.value}:{counts[reason]}"
        for reason in TransformationReason
        if counts.get(reason)
    )
    logger.info(
        "fact_redacted fact_table=%s fact_id=%s stored=%s counts=%s",
        table.value,
        fact_id,
        stored,
        summary,
    )


@dataclass(frozen=True)
class SessionRecord:
    """Metadata derived from Session Facts in one snapshot."""

    org_id: str
    session_id: str
    user_id: str | None
    user_id_conflict: bool
    first_observed_at: datetime
    last_observed_at: datetime


@dataclass(frozen=True)
class InferenceCallSummary:
    """Typed inference metadata without message or raw TEXT columns."""

    inference_call_id: str
    org_id: str
    session_id: str
    user_id: str | None
    gateway_provider: GatewayProvider
    model_provider: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int | None
    model_call_id: str | None
    observed_at: datetime
    captured_at: datetime


@dataclass(frozen=True)
class ReportInferenceCall(InferenceCallSummary):
    """Report evidence without request histories or raw capture payloads."""

    output_messages: list[InferenceMessage]


@dataclass(frozen=True)
class InferenceCallIdentity:
    """One call and the typed references that name it, without message bodies."""

    inference_call_id: NonEmptyId
    org_id: OrgId
    session_id: NonEmptyId
    observed_at: AwareDatetime
    captured_at: AwareDatetime
    model_call_id: NonEmptyId | None
    tool_call_ids: tuple[NonEmptyId, ...]


@dataclass(frozen=True)
class SessionFactCoverage:
    """Visible and quarantined counts for one Session Fact type."""

    total: int
    visible: int
    quarantined: int


@dataclass(frozen=True)
class SessionTimelineProjection:
    """One content-free Session event for an investigation timeline."""

    event_type: str
    fact_id: str
    # None when the source documents no event time. Such events sort last.
    occurred_at: datetime | None = None
    gateway_provider: GatewayProvider | None = None
    model_provider: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int | None = None
    model_call_id: str | None = None
    agent_harness: AgentHarness | None = None
    verdict_kind: DecisionVerdictKind | None = None
    interaction_mode: InteractionMode | None = None
    has_file_path: bool | None = None
    call_ref_kind: CallRefKind | None = None
    call_ref_id: str | None = None
    commit_sha: str | None = None
    metric_kind: VendorRetentionMetric | None = None
    score: float | None = None
    observation_delay_ms: int | None = None
    external_lines_added_present: bool | None = None
    external_lines_removed_present: bool | None = None
    external_lines_added: int | None = None
    external_lines_removed: int | None = None
    tool_name: str | None = None
    rejected_call_id: str | None = None
    accepted_call_id: str | None = None
    # The Facts behind a derived decision. Its own ID can't be quarantined.
    tool_call_observation_ids: tuple[str, ...] | None = None
    allocation_source: ComputeAllocationSource | None = None
    cpu_millicores: int | None = None
    memory_bytes: int | None = None


def timeline_order(row: SessionTimelineProjection) -> tuple[bool, datetime, str, str]:
    """Order by event time. Events without one sort last."""
    return (
        row.occurred_at is None,
        row.occurred_at or datetime.min.replace(tzinfo=UTC),
        row.event_type,
        row.fact_id,
    )


@dataclass(frozen=True)
class SessionDossierProjection:
    """Bounded Session metadata read from one database transaction."""

    session_id: str
    first_observed_at: datetime
    last_observed_at: datetime
    coverage: Mapping[str, SessionFactCoverage]
    timeline: tuple[SessionTimelineProjection, ...]


@dataclass(frozen=True)
class PushSummary:
    """Push metadata for navigation, Attribution and Mirror retention."""

    provider: str
    push_id: NonEmptyId
    org_id: OrgId
    repo: RequiredRepoSlug | None
    before_sha: CommitSha | None
    after_sha: CommitSha
    forced: bool
    captured_at: AwareDatetime
    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId
    ref: NonEmptyId | None = None  # Only delivery navigation needs the ref.


@dataclass(frozen=True)
class CompatibilityInferenceEvidence:
    """Response tool-call join ids without captured Inference call content."""

    tool_call_ids: tuple[NonEmptyId, ...]


@dataclass(frozen=True)
class CompatibilityEditEvidence:
    """Edit-observation join fields for one disposable compatibility Session."""

    agent_harness: AgentHarness
    call_ref_kind: CallRefKind
    call_ref_id: NonEmptyId


@dataclass(frozen=True)
class InferenceCallReceipt:
    """Database insertion disposition and the retained Inference call identity."""

    fact_id: NonEmptyId
    stored: bool


@dataclass(frozen=True)
class ComputeAllocationReceipt:
    """Database insertion disposition and the retained Compute allocation ID."""

    fact_id: NonEmptyId
    stored: bool


@dataclass(frozen=True)
class SessionFactReceipt:
    """One Session Fact's insertion result and the Fact that storage retains.

    ``conflict`` means that the producer reused an event ID for different
    content. Nothing was stored, and ``fact_id`` names the earlier Fact.
    """

    fact_id: NonEmptyId
    stored: bool
    conflict: bool = False


class SourceEventConflict(ValueError):
    """A producer reused one event ID for different content."""


class InferenceCallIdentityConflict(ValueError):
    """An attempted Inference call conflicts with incompatible stored identity."""


class _FactReadMixin:
    """Shared read surface inherited by FactStore and _FactSnapshot."""

    @contextmanager
    def _conn(self) -> Iterator[Connection]:
        raise NotImplementedError

    @contextmanager
    def _snap(self) -> Iterator[_FactSnapshot]:
        raise NotImplementedError

    def read_evidence_inventory(
        self, org_id: OrgId, session_id: NonEmptyId
    ) -> EvidenceInventory:
        org_id, session_id = _evidence_scope(org_id, session_id)
        with self._snap() as snapshot:
            params = {"tenant": org_id, "requested_session": session_id}
            revision, found, total, count, size = snapshot._connection.execute(
                _INVENTORY_STATS, params
            ).one()
            revision = int(revision)
            found = bool(found)
            calls = []
            quarantined = 0
            if found:
                count_int = int(count)
                _check_inventory_limit(count_int)
                _check_evidence_bytes(int(size))
                quarantined = int(total) - count_int
                if count_int > 0:
                    rows = snapshot._connection.execute(
                        _INVENTORY_METADATA, params
                    ).mappings()
                    calls = [_evidence_metadata(row) for row in rows]
            return project_evidence_inventory(
                session_id,
                revision,
                found=found,
                calls=calls,
                quarantined_inference_calls=quarantined,
            )

    def read_evidence_manifest(
        self, org_id: OrgId, session_id: NonEmptyId, inference_call_id: NonEmptyId
    ) -> EvidenceManifest:
        org_id, session_id = _evidence_scope(org_id, session_id)
        inference_call_id = _EVIDENCE_ID.validate_python(inference_call_id)
        with self._snap() as snapshot:
            params = {
                "tenant": org_id,
                "requested_session": session_id,
                "requested_call": inference_call_id,
            }
            count, size, revision = snapshot._connection.execute(
                _MANIFEST_STATS, params
            ).one()
            if not count:
                raise EvidenceReadError("evidence_unavailable")
            _check_evidence_bytes(int(size))
            row = (
                snapshot._connection.execute(_MANIFEST_CONTENT, params).mappings().one()
            )
            return project_evidence_manifest(
                session_id,
                revision,
                _evidence_metadata(row),
                _messages(row["input_messages"]),
                _messages(row["output_messages"]),
            )

    def read_evidence_parts(
        self,
        org_id: OrgId,
        session_id: NonEmptyId,
        references: Sequence[EvidenceReference],
    ) -> EvidenceRead:
        org_id, session_id = _evidence_scope(org_id, session_id)
        references = validate_evidence_references(references)
        with self._snap() as snapshot:
            rows = snapshot._connection.execute(
                _EVIDENCE_PARTS,
                {
                    "tenant": org_id,
                    "requested_session": session_id,
                    "calls": [item.inference_call_id for item in references],
                    "sides": [item.side for item in references],
                    "messages": [
                        _json_index(item.message_index) for item in references
                    ],
                    "parts": [_json_index(item.part_index) for item in references],
                    "byte_limit": evidence.EVIDENCE_SOURCE_BYTES_LIMIT,
                },
            ).mappings()
            sources: dict[EvidenceReference, EvidencePartSource | None] = {}
            for row in rows:
                _check_evidence_bytes(int(row["total_bytes"]))
                sources[references[row["position"] - 1]] = (
                    EvidencePartSource(
                        row["observed_at"],
                        row["role"],
                        row["finish_reason"],
                        _MESSAGE_PART.validate_python(row["part"]),
                    )
                    if row["part"] is not None
                    else None
                )
            return project_evidence_read(
                session_id, snapshot.quarantine_revision(org_id), references, sources
            )

    def read_repository_renames(
        self,
        org_id: str,
        *,
        captured_through=None,
        limit=None,
        include_quarantined=False,
    ):
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, limit, "Repository rename")
            conditions = (
                [repository_renames.c.captured_at <= captured_through]
                if captured_through is not None
                else []
            )
            return _query_fact_models(
                connection,
                org_id,
                FactTable.REPOSITORY_RENAMES,
                include_quarantined,
                RepositoryRename,
                conditions=conditions,
                order_by=(
                    repository_renames.c.captured_at,
                    repository_renames.c.rename_id,
                ),
                limit=limit,
                label="Repository rename",
            )

    def read_repository_evidence(
        self,
        org_id: OrgId,
        *,
        captured_through: datetime,
        repositories: Set[RepositoryReadKey] | None = frozenset(),
        names: Set[str] = frozenset(),
        source_keys: Set[RepositorySourceReadKey] = frozenset(),
        expand: bool = True,
    ) -> tuple[list[RepositoryIdentityEvidence], list[RepositoryRename]]:
        """Read the visible evidence that names Repositories at one boundary.

        A selection returns each requested source, then follows Repositories to
        their names and reused names to every Repository that claims them. One
        source Fact represents each repeated name, so the result proves names
        and claims, not source counts. ``repositories=None`` returns every
        source in the organization, for a Derivation over all its Facts.
        ``expand=False`` reads only direct matches for the requested selection
        without following transitive renames or competing repositories.
        """
        org_id = _EVIDENCE_ORG.validate_python(org_id)
        if captured_through.utcoffset() is None:
            raise ValueError("captured_through must be timezone-aware")
        evidence: dict[RepositorySourceReadKey, RepositoryIdentityEvidence] = {}
        renames: dict[str, RepositoryRename] = {}
        with self._snap() as snapshot:
            connection = snapshot._connection

            def read(filters) -> list[RepositoryIdentityEvidence]:
                branches = [
                    _evidence_select(org_id, captured_through, *key).where(condition)
                    for key, condition in filters.items()
                ]
                if not branches:
                    return []
                rows = connection.execute(union_all(*branches)).mappings()
                found = [_repository_evidence(row) for row in rows]
                evidence.update(
                    ((row.source_table, row.source_fact_id, row.role), row)
                    for row in found
                )
                return found

            def read_sources(keys) -> list[RepositoryIdentityEvidence]:
                requested: dict[tuple[FactTable, str], set[str]] = {}
                for fact_table, fact_id, role in keys:
                    requested.setdefault((fact_table, role), set()).add(fact_id)
                return read(
                    {
                        key: _in_values(_FACT_PRIMARY_KEYS[key[0]], ids)
                        for key, ids in sorted(requested.items())
                    }
                )

            def read_renames(condition) -> list[RepositoryRename]:
                rows = _query_fact_models(
                    connection,
                    org_id,
                    FactTable.REPOSITORY_RENAMES,
                    False,
                    RepositoryRename,
                    conditions=(
                        repository_renames.c.captured_at <= captured_through,
                        condition,
                    ),
                    order_by=(repository_renames.c.rename_id,),
                )
                renames.update((row.rename_id, row) for row in rows)
                return rows

            if repositories is None:
                read(dict.fromkeys(_REPOSITORY_SOURCE_ROLES, true()))
                read_renames(true())
            else:
                for key in source_keys:
                    fact_table, _, role = _REPOSITORY_SOURCE_KEY.validate_python(key)
                    if (fact_table, role) not in _REPOSITORY_SOURCE_ROLES:
                        raise ValueError("invalid repository source role")
                normalized_names = {
                    _REQUIRED_REPO_SLUG.validate_python(name) for name in names
                }
                sources = read_sources(source_keys)
                seen_keys: set[RepositoryReadKey] = set()
                seen_names: set[str] = set()
                next_keys = {
                    *map(_REPOSITORY_READ_KEY.validate_python, repositories),
                    *map(_repository_components, sources),
                }
                next_names = {
                    *normalized_names,
                    *(row.repo for row in sources if row.repo),
                }
                while next_keys or next_names:
                    seen_keys |= next_keys
                    seen_names |= next_names
                    interned = _interned_keys(connection, org_id, next_keys)
                    if not interned and not next_names:
                        break
                    rep_branches = [
                        branch
                        for key in _REPOSITORY_SOURCE_ROLES
                        for branch in _name_representatives(
                            org_id, captured_through, *key, interned, next_names
                        )
                    ]
                    named = (
                        connection.execute(union_all(*rep_branches))
                        if rep_branches
                        else ()
                    )
                    found = read_sources(
                        {
                            (_FACT_TABLE_BY_VALUE[fact_table], fact_id, role)
                            for fact_table, fact_id, role in named
                        }
                        - evidence.keys()
                    )
                    rename_condition = _rename_filter(org_id, interned, next_names)
                    edges = (
                        read_renames(rename_condition)
                        if rename_condition is not None
                        else []
                    )
                    if not expand:
                        break
                    next_keys = {
                        _repository_components(row) for row in (*found, *edges)
                    } - seen_keys
                    next_names = {
                        *(row.repo for row in found if row.repo),
                        *(
                            name
                            for row in edges
                            for name in (row.old_repo, row.new_repo)
                        ),
                    } - seen_names
        return (
            sorted(
                evidence.values(),
                key=lambda item: (
                    item.captured_at.astimezone(UTC),
                    item.source_table,
                    item.source_fact_id,
                    item.role,
                ),
            ),
            sorted(
                renames.values(),
                key=lambda item: (item.captured_at.astimezone(UTC), item.rename_id),
            ),
        )

    def read_inference_calls(
        self,
        org_id: str,
        since: datetime | None = None,
        include_quarantined: bool = False,
        *,
        include_raw: bool = True,
        inference_call_ids: set[str] | None = None,
    ) -> list[InferenceCall]:
        """Read calls captured at or after ``since``, an instant the caller names."""
        if since is not None:
            _require_aware(since, "since must be timezone-aware")
        with self._snap() as snapshot:
            return _read_inference_calls(
                snapshot._connection,
                org_id,
                include_quarantined,
                include_raw=include_raw,
                inference_call_ids=inference_call_ids,
                captured_after=since,
            )

    def quarantine_revision(self, org_id: str) -> int:
        with self._conn() as connection:
            return _quarantine_revision(connection, org_id)

    def iter_session_acceptance(
        self,
        org_id: str,
        *,
        captured_through: datetime,
        exclude_session_ids: set[str],
    ) -> Iterator[tuple[str, bool]]:
        """Stream one flag per remaining Session with stored decisions, by Session ID.

        ``sediment_derive.tool_decisions`` adds decisions from split tool calls.
        """
        _require_aware(captured_through, "captured_through must be timezone-aware")
        session = developer_decisions.c.session_id
        statement = (
            select(
                session,
                func.bool_or(
                    developer_decisions.c.verdict_kind.in_(
                        [kind.value for kind in DecisionVerdictKind if kind.applied]
                    )
                ),
            )
            .where(
                *_fact_conditions(org_id, FactTable.DEVELOPER_DECISIONS, False),
                developer_decisions.c.captured_at <= captured_through,
            )
            .group_by(session)
            # Code point order, so a caller can merge another sorted stream.
            .order_by(session.collate("C"))
        )
        if exclude_session_ids:
            statement = statement.where(session.not_in(sorted(exclude_session_ids)))
        with (
            self._conn() as connection,
            connection.execute(statement.execution_options(yield_per=256)) as rows,
        ):
            yield from rows

    def read_decisions(
        self,
        org_id: str,
        *,
        include_raw: bool = True,
        decision_ids: set[str] | None = None,
        captured_through: datetime | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[DeveloperDecision]:
        with self._conn() as connection:
            return _read_decisions(
                connection,
                org_id,
                include_quarantined,
                include_raw=include_raw,
                decision_ids=decision_ids,
                captured_through=captured_through,
                session_ids=session_ids,
                limit=limit,
            )

    def read_edit_observations(
        self,
        org_id: str,
        *,
        include_raw: bool = True,
        captured_through: datetime | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[EditObservation]:
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, limit, "Edit observation")
            if session_ids is not None and not session_ids:
                return []
            conditions = []
            if captured_through is not None:
                conditions.append(edit_observations.c.captured_at <= captured_through)
            if session_ids is not None:
                conditions.append(
                    edit_observations.c.session_id.in_(sorted(session_ids))
                )
            return _query_fact_models(
                connection,
                org_id,
                FactTable.EDIT_OBSERVATIONS,
                include_quarantined,
                EditObservation,
                conditions=conditions,
                include_raw=include_raw,
                order_by=(
                    edit_observations.c.occurred_at,
                    edit_observations.c.observation_id,
                ),
                limit=limit,
                label="Edit observation",
            )

    def read_rejected_edits(
        self, org_id: str, *, include_quarantined: bool = False
    ) -> list[RejectedEdit]:
        with self._conn() as connection:
            return _query_fact_models(
                connection,
                org_id,
                FactTable.REJECTED_EDITS,
                include_quarantined,
                RejectedEdit,
                order_by=(rejected_edits.c.occurred_at, rejected_edits.c.rejection_id),
            )

    def read_retry_linkages(
        self,
        org_id: str,
        *,
        captured_through: datetime | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[RetryLinkage]:
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, limit, "Retry linkage")
            if session_ids is not None and not session_ids:
                return []
            conditions = []
            if captured_through is not None:
                conditions.append(retry_linkages.c.captured_at <= captured_through)
            if session_ids is not None:
                conditions.append(retry_linkages.c.session_id.in_(sorted(session_ids)))
            return _query_fact_models(
                connection,
                org_id,
                FactTable.RETRY_LINKAGES,
                include_quarantined,
                RetryLinkage,
                conditions=conditions,
                order_by=(
                    retry_linkages.c.occurred_at,
                    retry_linkages.c.retry_linkage_id,
                ),
                limit=limit,
                label="Retry linkage",
            )

    def read_vendor_retention_observations(
        self,
        org_id: str,
        *,
        include_raw: bool = True,
        captured_through: datetime | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[VendorRetentionObservation]:
        c = vendor_retention_observations.c
        with self._conn() as connection:
            _validate_bounded_fact_read(
                captured_through, limit, "Vendor retention observation"
            )
            if session_ids is not None and not session_ids:
                return []
            conditions = []
            if captured_through is not None:
                conditions.append(c.captured_at <= captured_through)
            if session_ids is not None:
                conditions.append(c.session_id.in_(sorted(session_ids)))
            return _query_fact_models(
                connection,
                org_id,
                FactTable.VENDOR_RETENTION_OBSERVATIONS,
                include_quarantined,
                VendorRetentionObservation,
                conditions=conditions,
                include_raw=include_raw,
                order_by=(c.occurred_at, c.retention_observation_id),
                limit=limit,
                label="Vendor retention observation",
            )

    def read_tool_call_observations(
        self,
        org_id: str,
        *,
        include_raw: bool = True,
        captured_through: datetime | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
        observation_ids: set[str] | None = None,
    ) -> list[ToolCallObservation]:
        """Read tool-call halves. ``include_raw=False`` also omits the tool input."""
        c = tool_call_observations.c
        with self._conn() as connection:
            _validate_bounded_fact_read(
                captured_through, limit, "Tool-call observation"
            )
            if session_ids is not None and not session_ids:
                return []
            conditions = []
            if captured_through is not None:
                conditions.append(c.captured_at <= captured_through)
            if session_ids is not None:
                conditions.append(c.session_id.in_(sorted(session_ids)))
            if observation_ids is not None:
                if not observation_ids:
                    return []
                conditions.append(
                    c.observation_id
                    == func.any(literal(sorted(observation_ids), type_=ARRAY(Text)))
                )
            statement = (
                _tool_call_select(include_raw)
                .where(
                    *_fact_conditions(
                        org_id, FactTable.TOOL_CALL_OBSERVATIONS, include_quarantined
                    ),
                    *conditions,
                )
                .order_by(c.occurred_at, c.submicrosecond_ns, c.observation_id)
            )
            if include_raw and observation_ids is not None:
                size = func.octet_length(c.raw.cast(Text)) + func.coalesce(
                    func.octet_length(c.tool_input), 0
                )
                total = connection.scalar(
                    statement.order_by(None).with_only_columns(func.sum(size))
                )
                if total is not None and total > TOOL_CALL_CONTENT_BYTES_LIMIT:
                    raise OperationalReportLimitExceeded(
                        f"Tool-call content exceeds {TOOL_CALL_CONTENT_BYTES_LIMIT} bytes"
                    )
            return [
                ToolCallObservation.model_validate(row)
                for row in _bounded_fact_rows(
                    connection, statement, limit, "Tool-call observation"
                )
            ]

    def iter_tool_call_observations(
        self,
        org_id: str,
        *,
        captured_through: datetime,
        exclude_session_ids: set[str],
    ) -> Iterator[ToolCallObservation]:
        """Stream visible halves without content, grouped by Session ID."""
        _require_aware(captured_through, "captured_through must be timezone-aware")
        c = tool_call_observations.c
        statement = (
            _tool_call_select(include_raw=False)
            .where(
                *_fact_conditions(org_id, FactTable.TOOL_CALL_OBSERVATIONS, False),
                c.captured_at <= captured_through,
            )
            .order_by(c.session_id.collate("C"), c.observation_id)
        )
        if exclude_session_ids:
            statement = statement.where(
                c.session_id.not_in(sorted(exclude_session_ids))
            )
        with (
            self._conn() as connection,
            connection.execute(statement.execution_options(yield_per=256)) as rows,
        ):
            for row in rows.mappings():
                yield ToolCallObservation.model_validate(row)

    def read_compute_allocations(
        self,
        org_id: str,
        *,
        captured_through: datetime | None = None,
        captured_between: tuple[datetime, datetime] | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[ComputeAllocation]:
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, limit, "Compute allocation")
            if session_ids is not None and not session_ids:
                return []
            conditions = []
            if captured_through is not None:
                conditions.append(compute_allocations.c.captured_at <= captured_through)
            if captured_between is not None:
                conditions.extend(
                    _captured_between_conditions(
                        compute_allocations.c.captured_at, captured_between
                    )
                )
            if session_ids is not None:
                conditions.append(
                    compute_allocations.c.session_id.in_(sorted(session_ids))
                )
            return _query_fact_models(
                connection,
                org_id,
                FactTable.COMPUTE_ALLOCATIONS,
                include_quarantined,
                ComputeAllocation,
                conditions=conditions,
                order_by=(
                    compute_allocations.c.session_id,
                    compute_allocations.c.occurred_at,
                    compute_allocations.c.allocation_id,
                ),
                limit=limit,
                label="Compute allocation",
            )

    def read_ci_outcome_by_run(
        self,
        org_id: str,
        provider: CIProvider,
        run_id: str,
        *,
        run_attempt: int | None,
        repository_key: RepositoryReadKey | None = None,
        captured_through: datetime | None = None,
    ) -> CIOutcome | None:
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, None, "CI outcome")
            conditions = [
                *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                ci_outcomes.c.provider == provider.value,
                ci_outcomes.c.run_id == run_id,
                ci_outcomes.c.run_attempt.is_not_distinct_from(run_attempt),
            ]
            if repository_key is not None:
                conditions.append(
                    _repository_selector_condition(ci_outcomes, repository_key)
                )
            if captured_through is not None:
                conditions.append(ci_outcomes.c.captured_at <= captured_through)
            rows = (
                connection.execute(
                    select(*_columns_except(ci_outcomes, "raw")).where(*conditions)
                )
                .mappings()
                .all()
            )

            def distinct(*names: str) -> int:
                return len({tuple(row[name] for name in names) for row in rows})

            if distinct(*_REPOSITORY_COMPONENTS, "ci_instance_host") > 1:
                raise RepositoryReadAmbiguous("repository_selector_ambiguous")
            # Independent receipts of one attempt answer as one when they agree.
            occurred = {
                row["occurred_at"].astimezone(UTC)
                for row in rows
                if row["occurred_at"] is not None
            }
            if (
                distinct("commit_sha", "branch", "result") > 1
                or len(occurred) > 1
                or any(
                    len({row[field] for row in rows if row[field]}) > 1
                    for field in ("workflow_id", "workflow_name", "workflow_path")
                )
            ):
                raise RepositoryReadAmbiguous("contradictory_ci_receipts")
            if not rows:
                return None
            trust_order = {
                AttestationSource.FORGE: 0,
                AttestationSource.CI: 1,
                AttestationSource.GATEWAY: 2,
                AttestationSource.PLATFORM: 3,
                AttestationSource.CLIENT: 4,
            }
            verified_sources = {AttestationSource.FORGE, AttestationSource.CI}
            return CIOutcome.model_validate(
                min(
                    rows,
                    key=lambda row: (
                        row["attestation"] not in verified_sources,
                        row["occurred_at"] is None,
                        trust_order[AttestationSource(row["attestation"])],
                        row["outcome_id"],
                    ),
                )
            )

    def read_ci_outcome_summaries(
        self,
        org_id: str,
        *,
        repository_key: RepositoryReadKey,
        result: CIResult,
        captured_between: tuple[datetime, datetime],
        limit: int,
        captured_through: datetime | None = None,
        before: tuple[datetime, str] | None = None,
        workflow_name: str | None = None,
        pr_number: int | None = None,
    ) -> list[CIOutcome]:
        with self._conn() as connection:
            if not 1 <= limit <= 101:
                raise ValueError("limit must be between 1 and 101")
            captured_after, captured_before = captured_between
            _validate_bounded_fact_read(captured_after, None, "CI outcome")
            _validate_bounded_fact_read(captured_before, None, "CI outcome")
            if captured_after >= captured_before:
                raise ValueError("captured_after must precede captured_before")
            conditions = [
                *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                _repository_selector_condition(ci_outcomes, repository_key),
                ci_outcomes.c.result == result.value,
                ci_outcomes.c.captured_at >= captured_after,
                ci_outcomes.c.captured_at < captured_before,
            ]
            _validate_bounded_fact_read(captured_through, None, "CI outcome")
            if captured_through is not None:
                conditions.append(ci_outcomes.c.captured_at <= captured_through)
            if before is not None:
                _validate_bounded_fact_read(before[0], None, "CI outcome")
                conditions.append(
                    tuple_(ci_outcomes.c.captured_at, ci_outcomes.c.outcome_id) < before
                )
            if workflow_name is not None:
                conditions.append(ci_outcomes.c.workflow_name == workflow_name)
            if pr_number is not None:
                conditions.append(ci_outcomes.c.pr_numbers.contains([pr_number]))
            rows = (
                connection.execute(
                    select(*_columns_except(ci_outcomes, "raw"))
                    .where(*conditions)
                    .order_by(
                        ci_outcomes.c.captured_at.desc(),
                        ci_outcomes.c.outcome_id.desc(),
                    )
                    .limit(limit)
                )
                .mappings()
                .all()
            )
            return [CIOutcome.model_validate(row) for row in rows]

    def read_ci_outcomes(
        self,
        org_id: str,
        *,
        include_raw: bool = True,
        outcome_ids: set[str] | None = None,
        captured_through: datetime | None = None,
        commit_sha: CommitSha | None = None,
        repository_commits: set[RepositoryCommitReadKey] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[CIOutcome]:
        with self._conn() as connection:
            return _read_ci_outcomes(
                connection,
                org_id,
                include_quarantined,
                include_raw=include_raw,
                outcome_ids=outcome_ids,
                captured_through=captured_through,
                commit_sha=commit_sha,
                repository_commits=repository_commits,
                limit=limit,
            )

    def read_pushes(
        self,
        org_id: str,
        *,
        captured_between: tuple[datetime, datetime] | None = None,
        repository_commits: set[RepositoryCommitReadKey] | None = None,
        captured_through: datetime | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[Push]:
        with self._conn() as connection:
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError("Push cohort limit must be positive")
            _validate_bounded_fact_read(captured_through, limit, "Push")
            conditions = []
            if repository_commits is not None:
                conditions.append(
                    _repository_value_filter(
                        pushes, pushes.c.after_sha, repository_commits
                    )
                )
            if captured_through is not None:
                conditions.append(pushes.c.captured_at <= captured_through)
            if captured_between is not None:
                conditions.extend(
                    _captured_between_conditions(pushes.c.captured_at, captured_between)
                )
            return _query_fact_models(
                connection,
                org_id,
                FactTable.PUSHES,
                include_quarantined,
                Push,
                conditions=conditions,
                order_by=(pushes.c.captured_at, pushes.c.push_id),
                limit=limit,
                label="Push",
            )

    def iter_attribution_pushes(
        self,
        org_id: str,
        *,
        captured_through: datetime,
        repository_key: RepositoryReadKey,
    ) -> Iterator[PushSummary]:
        """Stream source fields only; closing the iterator releases its cursor."""
        with self._snap() as snapshot:
            org_id = _EVIDENCE_ORG.validate_python(org_id)
            if captured_through.utcoffset() is None:
                raise ValueError("captured_through must be timezone-aware")
            statement = (
                _select_push_summary()
                .where(
                    *_fact_conditions(org_id, FactTable.PUSHES, False),
                    pushes.c.captured_at <= captured_through,
                    _repository_selector_condition(pushes, repository_key),
                )
                # Match the full Derivation's Python ID tie-break in every locale.
                .order_by(pushes.c.captured_at, pushes.c.push_id.collate("C"))
            )
            with snapshot._connection.execute(
                statement.execution_options(yield_per=256)
            ) as rows:
                for row in rows.mappings():
                    yield _push_summary(row)

    def read_session_commit_observations(
        self,
        org_id: str,
        *,
        as_of: datetime | None = None,
        commit_sha: CommitSha | None = None,
        repository_commits: set[RepositoryCommitReadKey] | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[SessionCommitObservation]:
        with self._conn() as connection:
            if as_of is not None and as_of.tzinfo is None:
                raise ValueError("as_of must be timezone-aware")
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError("Session commit observation limit must be positive")
            conditions = []
            if repository_commits is not None:
                conditions.append(
                    _repository_value_filter(
                        session_commit_observations,
                        session_commit_observations.c.commit_sha,
                        repository_commits,
                    )
                )
            if as_of is not None:
                conditions.append(session_commit_observations.c.captured_at <= as_of)
            if commit_sha is not None:
                conditions.append(
                    session_commit_observations.c.commit_sha
                    == _COMMIT_SHA.validate_python(commit_sha)
                )
            if session_ids is not None:
                conditions.append(
                    session_commit_observations.c.session_id.in_(sorted(session_ids))
                )
            return _query_fact_models(
                connection,
                org_id,
                FactTable.SESSION_COMMIT_OBSERVATIONS,
                include_quarantined,
                SessionCommitObservation,
                conditions=conditions,
                order_by=(
                    session_commit_observations.c.captured_at,
                    session_commit_observations.c.repo,
                    session_commit_observations.c.commit_sha,
                    session_commit_observations.c.session_id,
                    session_commit_observations.c.observation_id,
                ),
                limit=limit,
                label="Session commit observation",
            )

    def read_sessions(
        self,
        org_id: str,
        *,
        as_of: datetime | None = None,
        include_quarantined: bool = False,
    ) -> list[SessionRecord]:
        summary = _session_summary(org_id, as_of, include_quarantined)
        with self._conn() as connection:
            rows = connection.execute(
                summary.order_by("first_observed_at", "session_id")
            ).mappings()
            return [SessionRecord(**row) for row in rows]

    def read_session_dossier(
        self,
        org_id: str,
        session_id: str,
        *,
        limit: int = 500,
        as_of: datetime | None = None,
        include_quarantined: bool = False,
    ) -> SessionDossierProjection | None:
        with self._snap() as snapshot:
            if not 1 <= limit <= 1000:
                raise ValueError("Session dossier limit must be between 1 and 1000")
            connection = snapshot._connection
            summary = _session_summary(
                org_id, as_of, include_quarantined, session_id
            ).subquery()
            session = (
                connection.execute(
                    select(
                        summary.c.session_id,
                        summary.c.first_observed_at,
                        summary.c.last_observed_at,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if session is None:
                return None
            coverage = _session_dossier_coverage(connection, org_id, session_id, as_of)
            # Commit observations and tool-call halves stay out of the timeline and
            # its limit. Callers add the decisions derived from the halves.
            admitted = sum(
                row.total if include_quarantined else row.visible
                for kind, row in coverage.items()
                if kind
                not in (
                    FactTable.SESSION_COMMIT_OBSERVATIONS,
                    FactTable.TOOL_CALL_OBSERVATIONS,
                )
            )
            if admitted > limit:
                raise ValueError("Session exceeds the dossier limit")
            timeline = _session_dossier_timeline(
                connection, org_id, session_id, coverage, as_of, include_quarantined
            )
            return SessionDossierProjection(
                **session,
                coverage=coverage,
                timeline=tuple(
                    sorted(
                        timeline,
                        key=timeline_order,
                    )
                ),
            )

    def read_delivery_summaries(
        self,
        org_id: str,
        *,
        repository_commits: set[RepositoryCommitReadKey],
        captured_through: datetime | None = None,
        limit: int = 500,
    ) -> tuple[list[PushSummary], list[CIOutcome]]:
        with self._snap() as snapshot:
            if not 1 <= limit <= 1000:
                raise ValueError("delivery summary limit must be between 1 and 1000")
            _validate_bounded_fact_read(captured_through, None, "delivery summary")
            push_condition = _repository_value_filter(
                pushes, pushes.c.after_sha, repository_commits
            )
            ci_condition = _repository_value_filter(
                ci_outcomes, ci_outcomes.c.commit_sha, repository_commits
            )
            if len(repository_commits) > limit:
                raise ValueError("Session exceeds the delivery summary limit")
            push_bounds, ci_bounds = [], []
            if captured_through is not None:
                push_bounds.append(pushes.c.captured_at <= captured_through)
                ci_bounds.append(ci_outcomes.c.captured_at <= captured_through)
            push_statement = (
                _select_push_summary(include_ref=True)
                .where(
                    *_fact_conditions(org_id, FactTable.PUSHES, False),
                    push_condition,
                    *push_bounds,
                )
                .order_by(pushes.c.captured_at, pushes.c.push_id)
                .limit(limit + 1)
            )
            ci_statement = (
                select(*_columns_except(ci_outcomes, "raw"))
                .where(
                    *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                    ci_condition,
                    *ci_bounds,
                )
                .order_by(ci_outcomes.c.captured_at, ci_outcomes.c.outcome_id)
                .limit(limit + 1)
            )
            push_rows = snapshot._connection.execute(push_statement).mappings().all()
            ci_rows = snapshot._connection.execute(ci_statement).mappings().all()
            if len(push_rows) > limit or len(ci_rows) > limit:
                raise ValueError("Session exceeds the delivery summary limit")
            return (
                [_push_summary(row) for row in push_rows],
                [CIOutcome.model_validate(row) for row in ci_rows],
            )

    def read_pull_request_merges(
        self,
        org_id: str,
        *,
        captured_through: datetime | None = None,
        merged_through: datetime | None = None,
        repositories: set[RepositoryReadKey] | None = None,
        repository_prs: set[RepositoryPRReadKey] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[PullRequestMerge]:
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, limit, "Pull request merge")
            if merged_through is not None and merged_through.tzinfo is None:
                raise ValueError("merged_through must be timezone-aware")
            conditions = []
            if repository_prs is not None:
                conditions.append(
                    _repository_value_filter(
                        pull_request_merges,
                        pull_request_merges.c.pr_number,
                        repository_prs,
                        pr=True,
                    )
                )
            if repositories is not None:
                conditions.append(_repository_filter(pull_request_merges, repositories))
            if captured_through is not None:
                conditions.append(pull_request_merges.c.captured_at <= captured_through)
            if merged_through is not None:
                conditions.append(pull_request_merges.c.merged_at <= merged_through)
            return _query_fact_models(
                connection,
                org_id,
                FactTable.PULL_REQUEST_MERGES,
                include_quarantined,
                PullRequestMerge,
                conditions=conditions,
                order_by=(
                    pull_request_merges.c.merged_at,
                    pull_request_merges.c.repo,
                    pull_request_merges.c.pr_number,
                    pull_request_merges.c.merge_id,
                ),
                limit=limit,
                label="Pull request merge",
            )

    def read_pull_request_revisions(
        self,
        org_id: str,
        *,
        captured_through: datetime | None = None,
        repository_prs: set[RepositoryPRReadKey] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[PullRequestRevision]:
        with self._conn() as connection:
            _validate_bounded_fact_read(
                captured_through, limit, "Pull request revision"
            )
            conditions = []
            if repository_prs is not None:
                conditions.append(
                    _repository_value_filter(
                        pull_request_revisions,
                        pull_request_revisions.c.pr_number,
                        repository_prs,
                        pr=True,
                    )
                )
            if captured_through is not None:
                conditions.append(
                    pull_request_revisions.c.captured_at <= captured_through
                )
            return _query_fact_models(
                connection,
                org_id,
                FactTable.PULL_REQUEST_REVISIONS,
                include_quarantined,
                PullRequestRevision,
                conditions=conditions,
                order_by=(
                    pull_request_revisions.c.repo,
                    pull_request_revisions.c.pr_number,
                    pull_request_revisions.c.head_sha,
                    pull_request_revisions.c.base_sha,
                    pull_request_revisions.c.revision_id,
                ),
                limit=limit,
                label="Pull request revision",
            )

    def training_as_of(self, org_id: str) -> datetime | None:
        """Newest visible input across the bundle source tables, independent of scope."""
        return self._newest_visible(
            org_id,
            {
                FactTable.INFERENCE_CALLS,
                FactTable.DEVELOPER_DECISIONS,
                FactTable.EDIT_OBSERVATIONS,
                FactTable.VENDOR_RETENTION_OBSERVATIONS,
                FactTable.TOOL_CALL_OBSERVATIONS,
                *_REPOSITORY_FACT_TABLES,
            },
        )

    def repository_facts_as_of(self, org_id: str) -> datetime | None:
        """Newest visible repository-scoped Fact, the implicit context boundary."""
        return self._newest_visible(org_id, _REPOSITORY_FACT_TABLES)

    def _newest_visible(
        self, org_id: str, fact_tables: Set[FactTable]
    ) -> datetime | None:
        latest = []
        for kind in sorted(fact_tables):
            table = _FACT_TABLES[kind]
            timestamp = table.c.captured_at
            latest.append(
                select(timestamp)
                .where(*_fact_conditions(org_id, kind, False))
                .order_by(timestamp.desc())
                .limit(1)
                .scalar_subquery()
            )
        with self._conn() as connection:
            return connection.scalar(select(func.greatest(*latest)))

    def read_training_sessions(
        self,
        org_id: str,
        *,
        since: datetime | None,
        until: datetime | None,
        users: tuple[str, ...] | None,
    ) -> list[InferenceCallSummary]:
        """Expand matching visible calls to complete visible Sessions."""
        c = inference_calls.c
        filters = []
        if since is not None:
            _require_aware(since, "since must be timezone-aware")
            filters.append(c.observed_at >= since)
        if until is not None:
            _require_aware(until, "until must be timezone-aware")
            filters.append(c.observed_at < until)
        if users is not None:
            filters.append(c.user_id.in_(_validated_identity_filter(set(users))))
        with self._snap() as snapshot:
            sessions = None
            if filters:
                statement = (
                    select(c.session_id)
                    .where(
                        *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
                        *filters,
                    )
                    .limit(INFERENCE_REPORT_ROW_LIMIT + 1)
                )
                ids = snapshot._connection.scalars(statement).all()
                if len(ids) > INFERENCE_REPORT_ROW_LIMIT:
                    raise OperationalReportLimitExceeded(
                        "Inference call cohort exceeds 50000"
                    )
                sessions = set(ids)
                if not sessions:
                    return []
            return snapshot.read_inference_call_summaries(
                org_id, session_ids=sessions, limit=INFERENCE_REPORT_ROW_LIMIT
            )

    def read_training_pushes(
        self, org_id: str, windows: list[tuple[datetime, datetime]]
    ) -> list[Push]:
        """Include earlier Pushes in each eligible repository for first-claim replay."""
        if not windows:
            return []
        c = pushes.c
        bounds = _time_windows(windows, c.captured_at)
        identity = [c[name] for name in _REPOSITORY_COMPONENTS]
        eligible = (
            select(*identity, func.max(c.captured_at).label("last_push"))
            .select_from(
                bounds.join(pushes, c.captured_at.between(bounds.c.lo, bounds.c.hi))
            )
            .where(*_fact_conditions(org_id, FactTable.PUSHES, False))
            .group_by(*identity)
            .subquery()
        )
        matches = (
            select(1)
            .select_from(eligible)
            .where(
                *(column == eligible.c[column.name] for column in identity),
                c.captured_at <= eligible.c.last_push,
            )
            .exists()
        )
        with self._conn() as connection:
            return _query_fact_models(
                connection,
                org_id,
                FactTable.PUSHES,
                False,
                Push,
                conditions=[matches],
                order_by=(c.captured_at, c.push_id),
                limit=TRAINING_FACT_ROW_LIMIT,
                label="Push",
            )

    def read_training_ci(
        self, org_id: str, commits: set[RepositoryCommitReadKey]
    ) -> list[CIOutcome]:
        """Include conflicting attempts even when they name another commit or repository."""
        if not commits:
            return []
        c = ci_outcomes.c
        match = _repository_value_filter(ci_outcomes, c.commit_sha, commits)
        run_key = _ci_run_namespace(c)
        runs = (
            select(*run_key)
            .where(*_fact_conditions(org_id, FactTable.CI_OUTCOMES, False), match)
            .correlate(None)
        )
        with self._conn() as connection:
            return _query_fact_models(
                connection,
                org_id,
                FactTable.CI_OUTCOMES,
                False,
                CIOutcome,
                include_raw=False,
                conditions=[tuple_(*run_key).in_(runs)],
                order_by=(c.captured_at, c.outcome_id),
                limit=TRAINING_FACT_ROW_LIMIT,
                label="CI outcome",
            )

    def read_training_candidates(
        self,
        org_id: str,
        windows: list[tuple[datetime, datetime]],
        *,
        note_windows: list[tuple[datetime, datetime]] | None = None,
    ) -> list[ReportInferenceCall]:
        """Read scoring competitors once, including wider windows only for observed Sessions."""
        if not windows:
            return []
        if len(windows) == 1 and not note_windows:
            return self.read_attribution_candidates(
                org_id, observed_between=windows[0], limit=INFERENCE_REPORT_ROW_LIMIT
            )
        c = inference_calls.c

        def matching_ids(intervals):
            query = (
                select(c.inference_call_id).where(c.org_id == org_id).correlate(None)
            )
            if len(intervals) == 1:
                return query.where(c.observed_at.between(*intervals[0]))
            bounds = _time_windows(intervals, c.observed_at)
            return query.select_from(
                bounds.join(
                    inference_calls, c.observed_at.between(bounds.c.lo, bounds.c.hi)
                )
            )

        # Deduplicate window matches before joining back to calls. With stale
        # statistics PostgreSQL can otherwise rescan the windows per org call.
        probes = matching_ids(windows)
        if note_windows:
            observed = select(session_commit_observations.c.session_id).where(
                *_fact_conditions(org_id, FactTable.SESSION_COMMIT_OBSERVATIONS, False)
            )
            probes = union(
                probes, matching_ids(note_windows).where(c.session_id.in_(observed))
            )
        else:
            probes = probes.distinct()
        with self._conn() as connection:
            return _read_report_calls(
                connection,
                [
                    *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
                    c.inference_call_id.in_(probes),
                ],
                INFERENCE_REPORT_ROW_LIMIT,
                "Attribution candidate cohort",
            )

    def read_inference_call_summaries(
        self,
        org_id: str,
        *,
        observed_between: tuple[datetime, datetime] | None = None,
        captured_through: datetime | None = None,
        inference_call_ids: set[str] | None = None,
        session_ids: set[str] | None = None,
        limit: int | None = None,
    ) -> list[InferenceCallSummary]:
        with self._snap() as snapshot:
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError("Inference call cohort limit must be positive")
            params: dict[str, object] = {"tenant": org_id}
            if inference_call_ids is not None:
                params["requested_calls"] = _validated_identity_filter(
                    inference_call_ids
                )
            if session_ids is not None:
                params["requested_sessions"] = _validated_single_column_ids(
                    session_ids,
                    limit=INFERENCE_REPORT_ROW_LIMIT,
                    label="Inference call session filter",
                )
            if observed_between is not None:
                lower, upper = observed_between
                if lower.tzinfo is None or upper.tzinfo is None:
                    raise ValueError("observed_between bounds must be timezone-aware")
                if lower >= upper:
                    raise ValueError(
                        "observed_between lower bound must precede upper bound"
                    )
                params.update(observed_from=lower, observed_until=upper)
            if captured_through is not None:
                _require_aware(
                    captured_through, "captured_through must be timezone-aware"
                )
                params["captured_through"] = captured_through
            # Validate all filters before short-circuiting an empty selection.
            if (
                params.get("requested_calls") == ()
                or params.get("requested_sessions") == ()
            ):
                return []
            if limit is not None:
                params["row_limit"] = limit + 1
            statement = _inference_summary_statement(
                by_time=observed_between is not None,
                by_through=captured_through is not None,
                by_call=inference_call_ids is not None,
                by_session=session_ids is not None,
                bounded=limit is not None,
            )
            rows = snapshot._connection.execute(statement, params).mappings().all()
            if limit is not None and len(rows) > limit:
                raise OperationalReportLimitExceeded(
                    f"Inference call cohort exceeds {limit}"
                )
            return [
                InferenceCallSummary(
                    **{
                        **row,
                        "gateway_provider": GatewayProvider(row["gateway_provider"]),
                    }
                )
                for row in rows
            ]

    def read_inference_call_identity_witnesses(
        self, org_id: str, *, call_refs: set[CallRef], captured_through: datetime
    ) -> list[InferenceCallIdentity]:
        """Read at most two visible owners per typed reference in this snapshot.

        Each reference names its own Session, so the search covers every visible
        call there, whatever cohort the caller selected. Two owners prove
        ambiguity. The returned identities hold only the requested references.
        """
        with self._snap() as snapshot:
            org_id = _EVIDENCE_ORG.validate_python(org_id)
            references = _validated_call_refs(call_refs)
            if captured_through.utcoffset() is None:
                raise ValueError("captured_through must be timezone-aware")
            captured_through = captured_through.astimezone(UTC)
            if not references:
                return []
            aliases = inference_call_aliases.c
            columns = (aliases.session_id, aliases.alias_kind, aliases.call_ref_id)
            requested = (
                func.unnest(
                    *(
                        literal(list(values), type_=ARRAY(column.type))
                        for column, values in zip(
                            columns, zip(*references, strict=True), strict=True
                        )
                    )
                )
                .table_valued(*(sql_column(c.name, c.type) for c in columns))
                .render_derived(name="requested_aliases")
            )
            owners = (
                select(
                    inference_calls.c.inference_call_id,
                    inference_calls.c.org_id,
                    inference_calls.c.session_id,
                    inference_calls.c.observed_at,
                    inference_calls.c.captured_at,
                )
                .select_from(inference_call_aliases.join(inference_calls))
                .where(
                    array([aliases.org_id, *columns])
                    == array([org_id, *requested.c]).cast(
                        ARRAY(aliases.call_ref_id.type)
                    ),
                    *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
                    inference_calls.c.captured_at <= captured_through,
                )
                .distinct()
                .order_by(inference_calls.c.inference_call_id)
                .limit(2)
                .correlate(requested)
                .lateral("alias_owners")
            )
            statement = select(
                *owners.c, requested.c.alias_kind, requested.c.call_ref_id
            ).select_from(requested.join(owners, true()))
            identities = {}
            witnessed = defaultdict(list)
            for row in snapshot._connection.execute(statement).mappings():
                fact_id = row["inference_call_id"]
                identities[fact_id] = {col.name: row[col.name] for col in owners.c}
                witnessed[fact_id].append((row["alias_kind"], row["call_ref_id"]))
            return sorted(
                (
                    InferenceCallIdentity(
                        **row, **_identity_aliases(witnessed[fact_id])
                    )
                    for fact_id, row in identities.items()
                ),
                key=lambda item: (
                    item.observed_at.astimezone(UTC),
                    item.inference_call_id,
                ),
            )

    def read_inference_call_identities(
        self,
        org_id: str,
        *,
        captured_through: datetime,
        limit: int,
        inference_call_ids: set[str] | None = None,
    ) -> list[InferenceCallIdentity]:
        """Read all aliases for selected visible Facts, including alias-free calls."""
        with self._snap() as snapshot:
            if type(limit) is not int or limit <= 0:
                raise ValueError("Inference call identity limit must be positive")
            _require_aware(captured_through, "captured_through must be timezone-aware")
            conditions = _inference_content_conditions(
                org_id,
                inference_call_ids=inference_call_ids,
                captured_through=captured_through,
            )
            population = (
                select(
                    inference_calls.c.inference_call_id,
                    inference_calls.c.org_id,
                    inference_calls.c.session_id,
                    inference_calls.c.observed_at,
                    inference_calls.c.captured_at,
                )
                .where(*conditions)
                .limit(limit + 1)
                .subquery()
            )
            aliases = inference_call_aliases.c
            sources = population.outerjoin(
                inference_call_aliases,
                and_(
                    aliases.inference_call_id == population.c.inference_call_id,
                    aliases.org_id == population.c.org_id,
                ),
            )
            # Count parents, including those without aliases. Charge the length
            # prefix too, so a large number of short identifiers has a cost.
            sizes = (
                select(
                    func.coalesce(
                        func.sum(func.octet_length(aliases.call_ref_id) + 4), 0
                    ).label("bytes")
                )
                .select_from(sources)
                .group_by(population.c.inference_call_id)
                .subquery()
            )
            count, largest, total = snapshot._connection.execute(
                select(func.count(), func.max(sizes.c.bytes), func.sum(sizes.c.bytes))
            ).one()
            if count > limit:
                raise OperationalReportLimitExceeded(
                    f"Inference call identity population exceeds {limit}"
                )
            if not count:
                return []
            if (
                largest > INFERENCE_CALL_ROW_BYTES_LIMIT
                or total > INFERENCE_ALIAS_BYTES_LIMIT
            ):
                raise OperationalReportLimitExceeded(
                    "Inference call aliases exceed encoded byte budget"
                )

            # Capture assigns ordinals in Python lexical order.
            statement = (
                select(population, aliases.alias_kind, aliases.call_ref_id)
                .select_from(sources)
                .order_by(
                    population.c.observed_at,
                    population.c.inference_call_id,
                    aliases.ordinal,
                )
            )
            with snapshot._connection.execute(
                statement.execution_options(yield_per=64)
            ) as rows:
                return [
                    InferenceCallIdentity(
                        *identity,
                        **_identity_aliases(
                            (row.alias_kind, row.call_ref_id)
                            for row in group
                            if row.call_ref_id is not None
                        ),
                    )
                    for identity, group in groupby(rows, key=lambda row: row[:5])
                ]

    def read_attribution_candidates(
        self,
        org_id: str,
        *,
        observed_between: tuple[datetime, datetime],
        captured_through: datetime | None = None,
        limit: int | None = None,
        note_session_ids: set[str] | None = None,
        notes_observed_between: tuple[datetime, datetime] | None = None,
        check_only: bool = False,
    ) -> list[ReportInferenceCall]:
        with self._snap() as snapshot:
            org_id = _EVIDENCE_ORG.validate_python(org_id)
            lower, upper = observed_between
            if lower.utcoffset() is None or upper.utcoffset() is None:
                raise ValueError("observed_between bounds must be timezone-aware")
            if lower > upper:
                raise ValueError("observed_between lower bound must not exceed upper")
            _validate_bounded_fact_read(
                captured_through, limit, "Attribution candidate"
            )
            population = and_(
                inference_calls.c.observed_at >= lower,
                inference_calls.c.observed_at <= upper,
            )
            if (note_session_ids is None) != (notes_observed_between is None):
                raise ValueError(
                    "note Sessions and their observation window are required together"
                )
            if note_session_ids is not None:
                identifiers = _validated_identity_filter(note_session_ids)
                note_lower, note_upper = notes_observed_between
                if note_lower.utcoffset() is None or note_upper.utcoffset() is None:
                    raise ValueError(
                        "notes_observed_between bounds must be timezone-aware"
                    )
                if note_lower > note_upper:
                    raise ValueError(
                        "notes_observed_between lower bound must not exceed upper"
                    )
                if identifiers:
                    population = or_(
                        population,
                        and_(
                            inference_calls.c.session_id.in_(identifiers),
                            inference_calls.c.observed_at >= note_lower,
                            inference_calls.c.observed_at <= note_upper,
                        ),
                    )
            conditions = [
                *_inference_content_conditions(
                    org_id, captured_through=captured_through
                ),
                population,
            ]
            return _read_report_calls(
                snapshot._connection,
                conditions,
                limit,
                "Attribution candidate cohort",
                check_only=check_only,
            )

    def read_report_inference_calls(
        self,
        org_id: str,
        *,
        inference_call_ids: set[str] | None = None,
        captured_through: datetime | None = None,
        limit: int | None = None,
    ) -> list[ReportInferenceCall]:
        """Read report evidence without retaining decoded output in the snapshot."""
        with self._snap() as snapshot:
            if limit is None:
                limit = INFERENCE_REPORT_ROW_LIMIT
            _validate_bounded_fact_read(
                captured_through, limit, "Inference call report"
            )
            if inference_call_ids is not None and not inference_call_ids:
                return []
            conditions = _inference_content_conditions(
                org_id,
                inference_call_ids=inference_call_ids,
                captured_through=captured_through,
            )
            return _read_report_calls(
                snapshot._connection, conditions, limit, "Inference call report cohort"
            )

    def read_session_inference_calls(
        self,
        org_id: str,
        session_id: str,
        *,
        captured_through: datetime | None = None,
    ) -> list[InferenceCall]:
        """Read every visible call in one Session, without a cohort lower bound.

        Encoded input/output size is checked before any content is transferred.
        The snapshot retains no decoded content after the caller releases it.
        """
        with self._snap() as snapshot:
            _validate_bounded_fact_read(
                captured_through, None, "Inference call Session"
            )
            statement = (
                select(
                    *_columns_except(inference_calls, "raw", *_PHYSICAL_CALL_COLUMNS)
                )
                .where(
                    *_inference_content_conditions(
                        org_id, captured_through=captured_through
                    ),
                    inference_calls.c.session_id == session_id,
                )
                .order_by(
                    inference_calls.c.observed_at, inference_calls.c.inference_call_id
                )
            )
            _check_inference_payload_budget(
                snapshot._connection,
                statement,
                ("input_messages", "output_messages"),
                label="Inference call Session",
                total_bytes_limit=INFERENCE_SESSION_BYTES_LIMIT,
            )
            with snapshot._connection.execute(
                statement.execution_options(yield_per=1)
            ) as rows:
                return [_inference_call_from_row(row) for row in rows.mappings()]

    def iter_push_gc_rows(
        self, org_id: str, *, batch_size: int = 1000
    ) -> Iterator[PushSummary]:
        with self._snap() as snapshot:
            if batch_size < 1:
                raise ValueError("batch_size must be at least 1")
            cursor: tuple[datetime, str] | None = None
            while True:
                conditions = list(_fact_conditions(org_id, FactTable.PUSHES, False))
                if cursor is not None:
                    conditions.append(
                        tuple_(pushes.c.captured_at, pushes.c.push_id) > cursor
                    )
                rows = (
                    snapshot._connection.execute(
                        _select_push_summary()
                        .where(*conditions)
                        .order_by(pushes.c.captured_at, pushes.c.push_id)
                        .limit(batch_size)
                    )
                    .mappings()
                    .all()
                )
                if not rows:
                    return
                for row in rows:
                    yield _push_summary(row)
                last = rows[-1]
                cursor = (last["captured_at"], last["push_id"])

    def iter_inference_calls_by_ids(
        self, org_id: str, inference_call_ids: set[str]
    ) -> Iterator[InferenceCall]:
        """Yield full Facts in observation/identity order with one row buffered.

        Close a partially consumed iterator before leaving the snapshot. The
        snapshot owns consistency across preflight, iteration, and other reads.
        """
        with self._snap() as snapshot:
            if not inference_call_ids:
                return
            statement = (
                select(*_columns_except(inference_calls, *_PHYSICAL_CALL_COLUMNS))
                .where(
                    *_inference_content_conditions(
                        org_id, inference_call_ids=inference_call_ids
                    )
                )
                .order_by(
                    inference_calls.c.observed_at, inference_calls.c.inference_call_id
                )
            )
            _check_inference_payload_budget(
                snapshot._connection,
                statement,
                ("input_messages", "output_messages", "raw"),
                label="Inference call",
            )
            with snapshot._connection.execute(
                statement.execution_options(yield_per=1)
            ) as rows:
                for row in rows.mappings():
                    yield _inference_call_from_row(row)

    def read_compatibility_inference_evidence(
        self, org_id: str, session_id: str, *, limit: int = 50
    ) -> list[CompatibilityInferenceEvidence]:
        """Read response tool-call IDs from the typed index, never from content."""
        calls = inference_calls.c
        aliases = inference_call_aliases.c
        tool_ids = (
            select(
                func.array_agg(aggregate_order_by(aliases.call_ref_id, aliases.ordinal))
            )
            .where(
                aliases.inference_call_id == calls.inference_call_id,
                aliases.alias_kind == "tool_call",
            )
            .scalar_subquery()
        )
        statement = (
            select(tool_ids)
            .where(
                *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
                calls.session_id == session_id,
            )
            .order_by(calls.observed_at, calls.inference_call_id)
            .limit(limit + 1)
        )
        with self._conn() as connection:
            rows = connection.scalars(statement).all()
        if len(rows) > limit:
            raise ValueError("Session exceeds the compatibility limit")
        return [CompatibilityInferenceEvidence(tuple(ids or ())) for ids in rows]

    def read_compatibility_edits(
        self, org_id: str, session_id: str, *, limit: int = 1000
    ) -> list[CompatibilityEditEvidence]:
        observation_statement = (
            select(
                edit_observations.c.agent_harness,
                edit_observations.c.call_ref_kind,
                edit_observations.c.call_ref_id,
            )
            .where(
                *_fact_conditions(
                    org_id, FactTable.EDIT_OBSERVATIONS, include_quarantined=False
                ),
                edit_observations.c.session_id == session_id,
            )
            .order_by(
                edit_observations.c.occurred_at,
                edit_observations.c.observation_id,
            )
            .limit(limit + 1)
        )
        with self._conn() as connection:
            observations = connection.execute(observation_statement).mappings().all()
        if len(observations) > limit:
            raise ValueError("Session exceeds the compatibility limit")
        return [CompatibilityEditEvidence(**row) for row in observations]


def _statement_deadline_exceeded() -> OperationalError:
    """Raise the same cancel shape PostgreSQL uses for statement_timeout."""
    import psycopg

    return OperationalError(
        "statement deadline exceeded",
        {},
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
    )


# The stored parent supplies the scope, so an alias can't name another Session.
_INSERT_CALL_ALIASES = text(
    "INSERT INTO inference_call_aliases "
    "(inference_call_id, ordinal, org_id, session_id, alias_kind, call_ref_id) "
    "SELECT inference_call_id, :start + position - 1, org_id, session_id, kind, alias "
    "FROM inference_calls, "
    "unnest(CAST(:kinds AS text[]), CAST(:ids AS text[])) "
    "WITH ORDINALITY AS ids(kind, alias, position) "
    "WHERE inference_call_id = :fact_id"
)


def _call_aliases(call: InferenceCall) -> list[tuple[CallRefKind, str]]:
    """Every distinct reference that names this call, in stable order."""
    aliases: set[tuple[CallRefKind, str]] = {
        ("tool_call", part.id)
        for message in call.output_messages
        for part in message.parts
        if isinstance(part, ToolCallPart)
    }
    if call.model_call_id is not None:
        aliases.add(("model_call", call.model_call_id))
    return sorted(aliases)


_AttestedT = TypeVar(
    "_AttestedT",
    CIOutcome,
    ComputeAllocation,
    SessionCommitObservation,
    ToolCallObservation,
)


def _attested(fact: _AttestedT, source: AttestationSource | None) -> _AttestedT:
    """Stamp the verified source, whatever the submitted Fact claims."""
    return fact.model_copy(update={"attestation": source or AttestationSource.CLIENT})


# Order matches the forge's list; the parent Push supplies its own scope.
_INSERT_PUSH_COMMITS = text(
    "INSERT INTO push_commits "
    "(org_id, repository_pk, push_id, ordinal, commit_sha) "
    "SELECT org_id, repository_pk, push_id, position - 1, commit_sha "
    "FROM pushes, unnest(CAST(:commits AS text[])) "
    "WITH ORDINALITY AS listed(commit_sha, position) WHERE push_id = :push_id"
)


_CLIENT_FACT_TABLES: dict[type, FactTable] = {
    DeveloperDecision: FactTable.DEVELOPER_DECISIONS,
    EditObservation: FactTable.EDIT_OBSERVATIONS,
    RejectedEdit: FactTable.REJECTED_EDITS,
    RetryLinkage: FactTable.RETRY_LINKAGES,
    VendorRetentionObservation: FactTable.VENDOR_RETENTION_OBSERVATIONS,
    ToolCallObservation: FactTable.TOOL_CALL_OBSERVATIONS,
}
type _SessionFact = (
    DeveloperDecision
    | EditObservation
    | RejectedEdit
    | RetryLinkage
    | VendorRetentionObservation
    | ToolCallObservation
)


def _identity_columns(table: Table, primary_key: str) -> list[Column]:
    """The columns that any key of this table reads, including its predicate."""
    names = {primary_key} | {
        name for key in schema.SESSION_FACT_KEYS[table.name] for name in key.columns
    }
    # The predicates read these, and no index needs to hold them all.
    names |= {
        "source_event_id",
        "occurred_at",
        "call_ref_kind",
        "verdict_kind",
        "phase",
    }
    return [column for column in table.c if column.name in names]


def _retained_session_facts(
    connection: Connection,
    table: Table,
    primary_key: str,
    missed: Mapping[int, Mapping[str, object]],
) -> dict[int, tuple[str, bool]]:
    """Find the row that kept each Fact out, and whether its content differs.

    One statement per key joins every missed Fact, so a full retry of a large
    batch doesn't add a round trip per Fact. A primary-key fallback matches
    only within the same tenant; a foreign-tenant ID stays unresolved so the
    caller rejects it as an identity conflict.
    """
    keys = schema.SESSION_FACT_KEYS[table.name]
    content = [
        column
        for column in table.c
        if column.name != primary_key and column.name not in _RECEIPT_COLUMNS
    ]
    identity = _identity_columns(table, primary_key)
    positions = list(missed)
    retained: dict[int, tuple[str, bool]] = {}
    for key in keys:
        if key.source and not any(
            row["source_event_id"] is not None for row in missed.values()
        ):
            continue
        columns = content if key.source else identity
        incoming = (
            func.unnest(
                *(
                    literal(
                        [row[c.name] for row in missed.values()], type_=ARRAY(c.type)
                    )
                    for c in columns
                )
            )
            .table_valued(
                *(sql_column(c.name, c.type) for c in columns),
                with_ordinality="position",
            )
            .render_derived(name="incoming")
        )
        # Compare on the server. Many small retries can name the same large snapshot.
        conflict = (
            or_(
                *(
                    column.is_distinct_from(incoming.c[column.name])
                    for column in content
                )
            )
            if key.source
            else false()
        )
        applies = [
            condition
            for relation in (incoming, table)
            if (condition := key.applies(relation.c)) is not None
        ]
        statement = (
            select(
                incoming.c.position,
                table.c[primary_key].label("retained_id"),
                conflict.label("conflict"),
            )
            .select_from(incoming)
            .join(
                table,
                and_(
                    *(
                        table.c[name].is_not_distinct_from(incoming.c[name])
                        if name in key.optional
                        else table.c[name] == incoming.c[name]
                        for name in key.columns
                    ),
                    *applies,
                ),
            )
        )
        for row in connection.execute(statement).mappings():
            position = positions[row["position"] - 1]
            retained.setdefault(position, (row["retained_id"], row["conflict"]))
    remaining = {pos: row for pos, row in missed.items() if pos not in retained}
    if remaining:
        rem_positions = list(remaining)
        pk_columns = [table.c[primary_key], table.c["org_id"]]
        incoming = (
            func.unnest(
                *(
                    literal(
                        [row[c.name] for row in remaining.values()], type_=ARRAY(c.type)
                    )
                    for c in pk_columns
                )
            )
            .table_valued(
                *(sql_column(c.name, c.type) for c in pk_columns),
                with_ordinality="position",
            )
            .render_derived(name="incoming")
        )
        statement = (
            select(
                incoming.c.position,
                table.c[primary_key].label("retained_id"),
            )
            .select_from(incoming)
            .join(
                table,
                and_(
                    table.c[primary_key] == incoming.c[primary_key],
                    table.c["org_id"] == incoming.c["org_id"],
                ),
            )
        )
        for row in connection.execute(statement).mappings():
            position = rem_positions[row["position"] - 1]
            retained.setdefault(position, (row["retained_id"], False))
    return retained


def _insert_session_rows(
    connection: Connection, fact_table: FactTable, rows: list[dict[str, object]]
) -> list[SessionFactReceipt]:
    """Insert one table's rows and resolve duplicates inside the batch transaction."""
    table = _STORED_TABLES[fact_table]
    primary_key = _FACT_PRIMARY_KEYS[fact_table].name
    identity = _identity_columns(table, primary_key)
    # Every prepared field emits one bind; DO NOTHING and RETURNING add none.
    # Leave headroom below PostgreSQL's 65,535-parameter protocol limit.
    rows_per_statement = 60_000 // len(rows[0])
    stored: list[bool] = []
    retained: dict[int, tuple[str, bool]] = {}
    for offset in range(0, len(rows), rows_per_statement):
        chunk = rows[offset : offset + rows_per_statement]
        # Two inputs can share a Fact ID when only the second one is new.
        returned = Counter(
            tuple(map(_instant, row))
            for row in connection.execute(
                insert(table)
                .values(chunk)
                .on_conflict_do_nothing()
                .returning(*identity)
            )
        )
        for values in chunk:
            key = tuple(_instant(values[column.name]) for column in identity)
            stored.append(returned[key] > 0)
            returned[key] -= 1
    missed = {
        position: rows[position]
        for position, did_store in enumerate(stored)
        if not did_store
    }
    if missed:
        retained = _retained_session_facts(connection, table, primary_key, missed)
    receipts = []
    for position, did_store in enumerate(stored):
        if did_store:
            receipts.append(SessionFactReceipt(rows[position][primary_key], True))
        else:
            if position not in retained:
                raise ValueError(
                    f"{fact_table.value} ID conflicts with a retained Fact"
                )
            retained_id, conflict = retained[position]
            receipts.append(SessionFactReceipt(retained_id, False, conflict))
    return receipts


class FactStore(_FactReadMixin):
    """The PostgreSQL fact store over a process-owned SQLAlchemy engine."""

    def __init__(
        self,
        engine: Engine,
        *,
        statement_timeout_ms: int | None = None,
        statement_deadline: float | None = None,
    ) -> None:
        if statement_timeout_ms is not None and (
            type(statement_timeout_ms) is not int or statement_timeout_ms <= 0
        ):
            raise ValueError("statement_timeout_ms must be a positive integer")
        self._engine = engine
        self._statement_timeout_ms = statement_timeout_ms
        self._statement_deadline = statement_deadline
        self._source_required = False

    def requiring_source(self) -> FactStore:
        """Return a view that refuses writes without a Verified source."""
        view = copy.copy(self)
        view._source_required = True
        return view

    def _check_source(
        self, source: AttestationSource | None, *allowed: AttestationSource
    ) -> None:
        """Only direct offline writers may omit the source."""
        if source is None and not self._source_required:
            return
        if not any(source is candidate for candidate in allowed):
            raise ValueError("verified source cannot write this Fact")

    def _resolved_statement_timeout_ms(self, override: int | None) -> int | None:
        if override is not None:
            timeout_ms = override
        elif self._statement_deadline is not None:
            remaining_ms = math.ceil(
                (self._statement_deadline - time.monotonic()) * 1000
            )
            if remaining_ms <= 0:
                raise _statement_deadline_exceeded()
            timeout_ms = remaining_ms
        else:
            timeout_ms = self._statement_timeout_ms
        if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms <= 0):
            raise ValueError("statement_timeout_ms must be a positive integer")
        return timeout_ms

    @contextmanager
    def _conn(self) -> Iterator[Connection]:
        with self._engine.connect() as connection:
            yield connection

    @contextmanager
    def _snap(self) -> Iterator[_FactSnapshot]:
        with self.read_snapshot() as snapshot:
            yield snapshot

    def store_inference_call(self, call: InferenceCall) -> bool:
        return self.store_inference_call_receipt(call).stored

    def store_inference_call_receipt(
        self, call: InferenceCall, *, source: AttestationSource | None = None
    ) -> InferenceCallReceipt:
        """Insert a call or return the row retained by database uniqueness.

        The conflict lookup runs after INSERT, so PostgreSQL has waited for
        concurrent insertions and a READ COMMITTED statement sees their rows.
        Exact primary/natural-key matches include quarantine; replay cannot
        release an existing Fact. Conflicting identities expose no retained ID.
        """
        self._check_source(source, AttestationSource.GATEWAY)
        call, redaction_counts = redact_fact(call)
        aliases = _call_aliases(call)
        values = _stored_values(call)
        statement = (
            insert(inference_calls)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(inference_calls.c.inference_call_id)
        )
        with self._engine.begin() as connection:
            stored = connection.execute(statement).scalar_one_or_none() is not None
            if stored:
                connection.execute(_session_insert(call.org_id, call.session_id))
                for start in range(0, len(aliases), 1000):
                    kinds, ids = zip(*aliases[start : start + 1000], strict=True)
                    connection.execute(
                        _INSERT_CALL_ALIASES,
                        {
                            "fact_id": call.inference_call_id,
                            "start": start,
                            "kinds": list(kinds),
                            "ids": list(ids),
                        },
                    )
                fact_id = call.inference_call_id
            else:
                identity = inference_calls.c.inference_call_id == call.inference_call_id
                if call.model_call_id is not None:
                    identity = or_(
                        identity,
                        and_(
                            inference_calls.c.org_id == call.org_id,
                            inference_calls.c.session_id == call.session_id,
                            inference_calls.c.gateway_provider == call.gateway_provider,
                            inference_calls.c.model_call_id == call.model_call_id,
                        ),
                    )
                matches = (
                    connection.execute(
                        select(
                            inference_calls.c.inference_call_id,
                            inference_calls.c.org_id,
                            inference_calls.c.session_id,
                            inference_calls.c.gateway_provider,
                            inference_calls.c.model_call_id,
                        ).where(identity)
                    )
                    .mappings()
                    .all()
                )
                if len(matches) != 1 or (
                    matches[0]["org_id"],
                    matches[0]["session_id"],
                    matches[0]["gateway_provider"],
                    matches[0]["model_call_id"],
                ) != (
                    call.org_id,
                    call.session_id,
                    call.gateway_provider,
                    call.model_call_id,
                ):
                    raise InferenceCallIdentityConflict(
                        "Inference call identity conflicts with stored evidence"
                    )
                fact_id = matches[0]["inference_call_id"]
        _log_redaction(
            table=FactTable.INFERENCE_CALLS,
            fact_id=call.inference_call_id,
            counts=redaction_counts,
            stored=stored,
        )
        return InferenceCallReceipt(fact_id=fact_id, stored=stored)

    def read_inference_call_reconciliation(
        self, org_id: str, session_id: str, *, limit: int = 1000
    ) -> list[InferenceCallSummary]:
        if limit < 1:
            raise ValueError("Session exceeds the reconciliation limit")
        try:
            return self.read_inference_call_summaries(
                org_id, session_ids={session_id}, limit=limit
            )
        except OperationalReportLimitExceeded as exc:
            raise ValueError("Session exceeds the reconciliation limit") from exc

    def store_session_facts(
        self,
        facts: Sequence[_SessionFact],
        *,
        source: AttestationSource | None = None,
    ) -> list[SessionFactReceipt]:
        """Store client Facts atomically and return receipts in input order.

        A UNIQUE index decides every duplicate. The lookup of the retained row
        runs after INSERT, so PostgreSQL has waited for a concurrent writer.
        """
        self._check_source(source, AttestationSource.CLIENT)
        if not facts:
            return []
        redacted = [
            redact_fact(
                _attested(fact, source)
                if isinstance(fact, ToolCallObservation)
                else fact
            )
            for fact in facts
        ]
        rows = [_stored_values(fact) for fact, _counts in redacted]
        groups: dict[FactTable, list[int]] = defaultdict(list)
        for position, fact in enumerate(facts):
            groups[_CLIENT_FACT_TABLES[type(fact)]].append(position)
        results: dict[int, SessionFactReceipt] = {}
        with self._engine.begin() as connection:
            for fact_table, positions in sorted(groups.items()):
                receipts = _insert_session_rows(
                    connection, fact_table, [rows[i] for i in positions]
                )
                results.update(zip(positions, receipts, strict=True))
            identities = {
                (fact.org_id, fact.session_id)
                for i, fact in enumerate(facts)
                if results[i].stored
            }
            for org_id, session_id in sorted(identities):
                connection.execute(_session_insert(org_id, session_id))
        ordered = []
        for i, (fact, counts) in enumerate(redacted):
            receipt = results[i]
            ordered.append(receipt)
            fact_table = _CLIENT_FACT_TABLES[type(fact)]
            _log_redaction(
                table=fact_table,
                fact_id=rows[i][_FACT_PRIMARY_KEYS[fact_table].name],
                counts=counts,
                stored=receipt.stored,
            )
            if receipt.conflict:
                logger.warning(
                    "source_event_conflict fact_table=%s fact_id=%s",
                    fact_table.value,
                    receipt.fact_id,
                )
        return ordered

    @contextmanager
    def _repository_write_tx(self) -> Iterator[Connection]:
        """Run repository interning and forge-scoped checks under READ COMMITTED."""
        with self._engine.begin() as connection:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            yield connection

    def _store_repository_receipt(
        self, fact: object, fact_table: FactTable
    ) -> RepositoryFactReceipt:
        with self._repository_write_tx() as connection:
            return _repository_receipt(
                connection, fact, fact_table, _stored_values(fact)
            )

    def _store_or_raise(self, facts: Sequence[_SessionFact]) -> list[bool]:
        """Offline writes: valid siblings commit, then a conflict raises."""
        receipts = self.store_session_facts(facts)
        if any(receipt.conflict for receipt in receipts):
            raise SourceEventConflict("source event ID names different content")
        return [receipt.stored for receipt in receipts]

    def store_decision(self, decision: DeveloperDecision) -> bool:
        return self._store_or_raise([decision])[0]

    def store_decisions(self, decisions: list[DeveloperDecision]) -> list[bool]:
        return self._store_or_raise(decisions)

    def store_edit_observation(self, observation: EditObservation) -> bool:
        return self._store_or_raise([observation])[0]

    def store_edit_observations(
        self, observations: list[EditObservation]
    ) -> list[bool]:
        return self._store_or_raise(observations)

    def store_rejected_edit(self, rejected: RejectedEdit) -> bool:
        return self._store_or_raise([rejected])[0]

    def store_rejected_edits(self, rejected: list[RejectedEdit]) -> list[bool]:
        return self._store_or_raise(rejected)

    def store_retry_linkage(self, linkage: RetryLinkage) -> bool:
        return self._store_or_raise([linkage])[0]

    def store_retry_linkages(self, linkages: list[RetryLinkage]) -> list[bool]:
        return self._store_or_raise(linkages)

    def store_vendor_retention_observation(
        self, observation: VendorRetentionObservation
    ) -> bool:
        return self._store_or_raise([observation])[0]

    def store_tool_call_observation(self, observation: ToolCallObservation) -> bool:
        return self._store_or_raise([observation])[0]

    def store_compute_allocation(self, allocation: ComputeAllocation) -> bool:
        return self.store_compute_allocation_receipt(allocation).stored

    def store_compute_allocation_receipt(
        self, allocation: ComputeAllocation, *, source: AttestationSource | None = None
    ) -> ComputeAllocationReceipt:
        self._check_source(source, AttestationSource.PLATFORM)
        # No content field and no raw payload: Basic redaction has nothing to
        # inspect, like SessionCommitObservation.
        allocation = _attested(allocation, source)
        values = _stored_values(allocation)
        with self._engine.begin() as connection:
            stored = (
                connection.execute(
                    insert(compute_allocations)
                    .values(**values)
                    .on_conflict_do_nothing()
                    .returning(compute_allocations.c.allocation_id)
                ).scalar_one_or_none()
                is not None
            )
            if stored:
                connection.execute(
                    _session_insert(allocation.org_id, allocation.session_id)
                )
                return ComputeAllocationReceipt(allocation.allocation_id, True)
            retained = connection.execute(
                select(compute_allocations.c.allocation_id).where(
                    compute_allocations.c.org_id == allocation.org_id,
                    compute_allocations.c.session_id == allocation.session_id,
                    compute_allocations.c.occurred_at == allocation.occurred_at,
                    compute_allocations.c.allocation_source
                    == allocation.allocation_source.value,
                    compute_allocations.c.attestation == allocation.attestation.value,
                    *(
                        compute_allocations.c[name].is_not_distinct_from(values[name])
                        for name in ("allocation_seq", "cpu_millicores", "memory_bytes")
                    ),
                )
            ).scalar_one_or_none()
        if retained is None:
            # Only a reused primary key with different content gets here; the
            # ingest route always mints a fresh ID.
            raise ValueError("Compute allocation ID conflicts with a retained Fact")
        return ComputeAllocationReceipt(retained, False)

    def store_ci_outcome(self, outcome: CIOutcome) -> bool:
        return self.store_ci_outcome_receipt(outcome).stored

    def store_ci_outcome_receipt(
        self, outcome: CIOutcome, *, source: AttestationSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, AttestationSource.CI, AttestationSource.FORGE)
        outcome, redaction_counts = redact_fact(_attested(outcome, source))
        with self._repository_write_tx() as connection:
            receipt = _repository_receipt(
                connection, outcome, FactTable.CI_OUTCOMES, _stored_values(outcome)
            )
        _log_redaction(
            table=FactTable.CI_OUTCOMES,
            fact_id=outcome.outcome_id,
            counts=redaction_counts,
            stored=receipt.stored,
        )
        return receipt

    def store_push(self, push: Push) -> bool:
        return self.store_push_receipt(push).stored

    def store_push_receipt(
        self, push: Push, *, source: AttestationSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, AttestationSource.FORGE)
        push, redaction_counts = redact_fact(push)
        receipt = self._store_repository_receipt(push, FactTable.PUSHES)
        _log_redaction(
            table=FactTable.PUSHES,
            fact_id=push.push_id,
            counts=redaction_counts,
            stored=receipt.stored,
        )
        return receipt

    def store_session_commit_observation(
        self,
        observation: SessionCommitObservation,
        *,
        source: AttestationSource | None = None,
    ) -> bool:
        self._check_source(source, AttestationSource.CLIENT)
        observation = _attested(observation, source)
        with self._repository_write_tx() as connection:
            receipt = _repository_receipt(
                connection,
                observation,
                FactTable.SESSION_COMMIT_OBSERVATIONS,
                _stored_values(observation),
            )
            if receipt.stored:
                connection.execute(
                    _session_insert(observation.org_id, observation.session_id)
                )
            return receipt.stored

    def store_pull_request_merge(self, merge: PullRequestMerge) -> bool:
        return self.store_pull_request_merge_receipt(merge).stored

    def store_pull_request_merge_receipt(
        self, merge: PullRequestMerge, *, source: AttestationSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, AttestationSource.FORGE)
        return self._store_repository_receipt(merge, FactTable.PULL_REQUEST_MERGES)

    def store_pull_request_revision(self, revision: PullRequestRevision) -> bool:
        return self.store_pull_request_revision_receipt(revision).stored

    def store_pull_request_revision_receipt(
        self, revision: PullRequestRevision, *, source: AttestationSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, AttestationSource.FORGE)
        return self._store_repository_receipt(
            revision, FactTable.PULL_REQUEST_REVISIONS
        )

    def store_repository_rename(self, rename: RepositoryRename) -> bool:
        return self.store_repository_rename_receipt(rename).stored

    def store_repository_rename_receipt(
        self, rename: RepositoryRename, *, source: AttestationSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, AttestationSource.FORGE)
        return self._store_repository_receipt(rename, FactTable.REPOSITORY_RENAMES)

    def available_fact_tables(self) -> tuple[FactTable, ...]:
        """Known physical Fact tables, for inspection before a schema upgrade."""
        with self._engine.connect() as connection:
            names = set(inspect(connection).get_table_names())
        return tuple(
            fact_table
            for fact_table, table in _FACT_TABLES.items()
            if table.name in names
        )

    def count_facts(
        self,
        org_id: str,
        fact_table: FactTable,
        *,
        include_quarantined: bool = False,
    ) -> int:
        fact_table = FactTable(fact_table)
        with self._engine.connect() as connection:
            return _count_facts(
                connection, org_id, fact_table, include_quarantined=include_quarantined
            )

    def count_sessions(self, org_id: str) -> int:
        with self._engine.connect() as connection:
            return _count_sessions(connection, org_id)

    def count_fact_inventory(
        self, org_id: str, *, tables: Sequence[FactTable] = tuple(FactTable)
    ) -> dict[str, object]:
        """Count Facts on one connection. The CLI can inspect a pre-upgrade schema."""
        with self._engine.connect() as connection:
            if tuple(tables) == tuple(FactTable):
                counts, session_count, revision = _count_org_fact_inventory(
                    connection, org_id
                )
            else:
                counts = (
                    _count_table_totals_and_visible(connection, org_id, tables)
                    if tables
                    else {}
                )
                session_count = _count_sessions(connection, org_id, tables)
                revision = _quarantine_revision(connection, org_id)
            inventory = {
                table.value: {"total": total, "visible": visible}
                for table, (total, visible) in counts.items()
            }
            return {
                "sessions": session_count,
                "tables": inventory,
                "quarantine_revision": revision,
            }

    def count_session_fact_inventory(
        self, org_id: str, session_id: str
    ) -> dict[str, dict[str, int]]:
        """Return Session Fact counts for ``GET /v1/facts/session/{id}``."""
        with self._engine.connect() as connection:
            counts = _count_table_totals_and_visible(
                connection, org_id, _SESSION_FACT_TABLE_ORDER, session_id=session_id
            )
            return {
                table.value: {"total": counts[table][0], "visible": counts[table][1]}
                for table in _SESSION_FACT_TABLE_ORDER
            }

    def quarantine_fact(
        self,
        org_id: str,
        fact_table: FactTable | str,
        fact_id: str,
        *,
        reason: str,
    ) -> None:
        self._append_quarantine(
            org_id, fact_table, fact_id, QuarantineAction.QUARANTINE, reason
        )

    def release_fact(
        self,
        org_id: str,
        fact_table: FactTable | str,
        fact_id: str,
        *,
        reason: str,
    ) -> None:
        self._append_quarantine(
            org_id, fact_table, fact_id, QuarantineAction.RELEASE, reason
        )

    def _append_quarantine(
        self,
        org_id: str,
        fact_table: FactTable | str,
        fact_id: str,
        action: QuarantineAction,
        reason: str,
    ) -> None:
        record = QuarantineRecord(
            org_id=org_id,
            fact_table=fact_table,
            fact_id=fact_id,
            action=action,
            reason=reason,
        )
        table = FactTable(record.fact_table)
        target = _FACT_TABLES[table]
        primary_key = _FACT_PRIMARY_KEYS[table]
        with self._engine.begin() as connection:
            exists = connection.execute(
                select(1)
                .where(
                    target.c.org_id == record.org_id,
                    primary_key == record.fact_id,
                )
                .limit(1)
            ).first()
            if exists is None:
                logger.warning(
                    "quarantine_target_not_found table=%s fact_id=%s action=%s",
                    table,
                    record.fact_id[:100],
                    record.action,
                )
            connection.execute(
                insert(fact_quarantine).values(**record.model_dump(mode="python"))
            )

    def read_quarantine_log(
        self,
        org_id: str,
        *,
        limit: int | None = None,
    ) -> list[QuarantineRecord]:
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("quarantine log limit must be positive")
        statement = (
            select(
                fact_quarantine.c.quarantine_id,
                fact_quarantine.c.org_id,
                fact_quarantine.c.fact_table,
                fact_quarantine.c.fact_id,
                fact_quarantine.c.action,
                fact_quarantine.c.reason,
                fact_quarantine.c.recorded_at,
            )
            .where(fact_quarantine.c.org_id == org_id)
            .order_by(
                fact_quarantine.c.quarantine_revision.desc()
                if limit is not None
                else fact_quarantine.c.quarantine_revision
            )
        )
        if limit is not None:
            statement = statement.limit(limit)
        with self._engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        records = [QuarantineRecord.model_validate(row) for row in rows]
        if limit is not None:
            records.reverse()
        return records

    def count_quarantine_log(self, org_id: str) -> int:
        statement = (
            select(func.count())
            .select_from(fact_quarantine)
            .where(fact_quarantine.c.org_id == org_id)
        )
        with self._engine.connect() as connection:
            return int(connection.execute(statement).scalar_one())

    @contextmanager
    def read_snapshot(
        self, *, statement_timeout_ms: int | None = None
    ) -> Iterator[_FactSnapshot]:
        timeout_ms = self._resolved_statement_timeout_ms(statement_timeout_ms)
        # A call-site override is a fixed budget. The store deadline refreshes
        # remaining time before every statement so later queries cannot inherit
        # the full opening budget after the caller already timed out.
        deadline = (
            None if statement_timeout_ms is not None else self._statement_deadline
        )
        connection = self._engine.connect()
        transaction = None
        listening = False

        def _refresh_remaining_timeout(
            conn: Connection,
            cursor: object,
            statement: object,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            assert deadline is not None
            remaining_ms = math.ceil((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                raise _statement_deadline_exceeded()
            # Use a separate client-side cursor. The event cursor may be a named
            # server-side cursor (yield_per); executing set_config on it would
            # declare that name before the real statement runs.
            dbapi = cursor.connection
            with dbapi.cursor() as timeout_cursor:
                timeout_cursor.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(remaining_ms),),
                )
                timeout_cursor.fetchone()

        try:
            transaction = connection.begin()
            connection.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
            if deadline is not None:
                event.listen(
                    connection, "before_cursor_execute", _refresh_remaining_timeout
                )
                listening = True
            elif timeout_ms is not None:
                connection.execute(
                    text("SELECT set_config('statement_timeout', :ms, true)"),
                    {"ms": str(timeout_ms)},
                ).scalar_one()
            # Establish the database view at context entry, before a caller can
            # allow a concurrent writer to commit.
            connection.execute(select(1)).scalar_one()
            yield _FactSnapshot(connection, deadline=deadline)
        finally:
            if listening:
                event.remove(
                    connection, "before_cursor_execute", _refresh_remaining_timeout
                )
            if transaction is not None and transaction.is_active:
                transaction.rollback()
            connection.close()

    def quarantine_inference_calls_where(
        self,
        org_id: str,
        *,
        captured_between: tuple[datetime, datetime] | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        reason: str,
        dry_run: bool = False,
    ) -> int:
        # Validate every caller-controlled audit field before checking out a
        # connection. The ghost id is legal and is never inserted.
        QuarantineRecord(
            org_id=org_id,
            fact_table=FactTable.INFERENCE_CALLS,
            fact_id="bulk-validation",
            action=QuarantineAction.QUARANTINE,
            reason=reason,
        )
        conditions = [inference_calls.c.org_id == org_id]
        if captured_between is not None:
            lower, upper = captured_between
            if lower.tzinfo is None or upper.tzinfo is None:
                raise ValueError("captured_between bounds must be timezone-aware")
            conditions.extend(
                [
                    inference_calls.c.captured_at >= lower,
                    inference_calls.c.captured_at <= upper,
                ]
            )
        if session_id is not None:
            conditions.append(inference_calls.c.session_id == session_id)
        if provider is not None:
            conditions.append(inference_calls.c.gateway_provider == provider)
        matches_statement = (
            select(inference_calls.c.inference_call_id)
            .where(*conditions)
            .order_by(inference_calls.c.inference_call_id)
        )
        with self._engine.begin() as connection:
            fact_ids = list(connection.execute(matches_statement).scalars())
            if dry_run or not fact_ids:
                return len(fact_ids)
            records = [
                QuarantineRecord(
                    org_id=org_id,
                    fact_table=FactTable.INFERENCE_CALLS,
                    fact_id=fact_id,
                    action=QuarantineAction.QUARANTINE,
                    reason=reason,
                ).model_dump(mode="python")
                for fact_id in fact_ids
            ]
            connection.execute(insert(fact_quarantine).values(records))
        return len(fact_ids)


class _FactSnapshot(_FactReadMixin):
    """One borrowed connection's immutable PostgreSQL fact view."""

    def report_model_pushes(
        self,
        org_id: OrgId,
        attribution: tuple[datetime, datetime],
        current_start: datetime,
        upper: datetime,
        limit: int,
    ) -> list[Push]:
        """Load the union of current and attribution windows once."""
        _validate_bounded_fact_read(upper, limit, "Push")
        c = pushes.c
        return _query_fact_models(
            self._connection,
            org_id,
            FactTable.PUSHES,
            False,
            Push,
            conditions=(
                or_(
                    and_(*_captured_between_conditions(c.captured_at, attribution)),
                    and_(c.captured_at >= current_start, c.captured_at < upper),
                ),
            ),
            order_by=(c.captured_at, c.push_id),
            limit=limit,
            label="Push",
        )

    def report_baseline_pushes(
        self,
        org_id: OrgId,
        repositories: set[RepositoryReadKey],
        bounds: tuple[datetime, datetime],
        already_loaded: set[str],
        limit: int,
    ) -> list[Push]:
        """Only current share rows can require earlier Pushes for comparison."""
        _validate_bounded_fact_read(bounds[1], limit, "Push")
        c = pushes.c
        return _query_fact_models(
            self._connection,
            org_id,
            FactTable.PUSHES,
            False,
            Push,
            conditions=(
                *_captured_between_conditions(c.captured_at, bounds),
                _repository_filter(pushes, repositories),
                c.repo.is_not(None),
                ~c.push_id.in_(sorted(already_loaded)),
            ),
            order_by=(c.captured_at, c.push_id),
            limit=limit,
            label="Push",
        )

    def report_share_candidates(
        self,
        org_id: OrgId,
        activity: list[tuple[datetime, datetime]],
        note_activity: list[tuple[datetime, datetime]],
        sessions: set[str],
        limit: int | None,
        *,
        captured_through: datetime,
        check_only: bool = False,
    ) -> list[ReportInferenceCall]:
        """Apply inclusive scoring windows and Session eligibility before byte and row limits."""
        _validate_bounded_fact_read(captured_through, limit, "Attribution candidate")
        c = inference_calls.c

        def within(spans):
            lower = min(lo for lo, _ in spans)
            upper = max(hi for _, hi in spans)
            # Keep an indexable time bound and exclude gaps between Pushes.
            condition = c.observed_at.between(lower, upper)
            if len(spans) == 1:
                return condition
            ranges = [Range(lo, hi, bounds="[]") for lo, hi in spans]
            return and_(
                condition,
                c.observed_at.bool_op("<@")(literal(ranges, type_=TSTZMULTIRANGE)),
            )

        population = within(activity)
        if sessions:
            population = or_(
                population,
                and_(
                    within(note_activity),
                    c.session_id
                    == func.any(
                        literal(sorted(sessions), type_=ARRAY(c.session_id.type))
                    ),
                ),
            )
        return _read_report_calls(
            self._connection,
            (
                *_inference_content_conditions(
                    org_id, captured_through=captured_through
                ),
                population,
            ),
            limit,
            "Attribution candidate cohort",
            check_only=check_only,
        )

    def report_missing_pushes(
        self, org_id: OrgId, start: datetime, end: datetime
    ) -> int:
        """Retain missing-name diagnostics even outside the scoring windows."""
        return self._connection.scalar(
            select(func.count())
            .select_from(pushes)
            .where(
                *_fact_conditions(org_id, FactTable.PUSHES, False),
                pushes.c.captured_at >= start,
                pushes.c.captured_at < end,
                pushes.c.repo.is_(None),
            )
        )

    def report_share_notes(
        self,
        org_id: OrgId,
        windows: dict[RepositoryCommitReadKey, set[tuple[datetime, datetime]]],
        as_of: datetime,
        limit: int,
    ) -> list[SessionCommitObservation]:
        """Only Sessions with visible calls eligible for this commit can affect notes share."""
        _validate_bounded_fact_read(as_of, limit, "Session commit observation")
        rows = []
        for raw, spans in windows.items():
            key, sha = _REPOSITORY_COMMIT_READ_KEY.validate_python(raw)
            # Union inclusive intervals per qualified commit before joining
            # observations. Distinct pushes can list the same commit repeatedly.
            merged: list[tuple[datetime, datetime]] = []
            for start, end in sorted(spans):
                end = min(end, as_of)
                if start > end:
                    continue
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            rows.extend((*key, sha, start, end) for start, end in merged)
        if not rows:
            return []
        n, c = session_commit_observations.c, inference_calls.c
        names = (*_REPOSITORY_COMPONENTS, "commit_sha")
        columns = [n[name] for name in names]
        bounds = select(
            *(
                func.unnest(literal(list(items), type_=ARRAY(column.type))).label(name)
                for column, name, items in zip(
                    [*columns, c.observed_at, c.observed_at],
                    (*names, "lo", "hi"),
                    zip(*rows, strict=True),
                    strict=True,
                )
            )
        ).subquery()
        # Match notes before probing Session activity. The materialized keys
        # prevent PostgreSQL from expanding every window against every call.
        notes = session_commit_observations.alias("candidate_note")
        matched = (
            select(notes.c.observation_id, notes.c.session_id, bounds.c.lo, bounds.c.hi)
            .select_from(
                notes.join(
                    bounds, and_(*(notes.c[name] == bounds.c[name] for name in names))
                )
            )
            .where(notes.c.org_id == org_id, notes.c.captured_at <= as_of)
            .cte("matched_notes")
            .prefix_with("MATERIALIZED")
        )
        visible_call = select(literal(1)).where(
            *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
            c.session_id == matched.c.session_id,
            c.captured_at <= as_of,
            c.observed_at.between(matched.c.lo, matched.c.hi),
            c.observed_at.between(
                min(row[-2] for row in rows), max(row[-1] for row in rows)
            ),
        )
        eligible = select(matched.c.observation_id).where(visible_call.exists())
        return _query_fact_models(
            self._connection,
            org_id,
            FactTable.SESSION_COMMIT_OBSERVATIONS,
            False,
            SessionCommitObservation,
            conditions=(
                n.captured_at <= as_of,
                n.observation_id.in_(eligible),
            ),
            order_by=(n.captured_at, n.observation_id),
            limit=limit,
            label="Session commit observation",
        )

    def report_ci_attempts(
        self,
        org_id: OrgId,
        repository_commits: set[RepositoryCommitReadKey],
        as_of: datetime,
        limit: int,
    ) -> list[CIOutcome]:
        """Close selected commits over the forge run namespace, including conflicts."""
        _validate_bounded_fact_read(as_of, limit, "CI outcome")
        c = ci_outcomes.c
        condition = _repository_value_filter(
            ci_outcomes, c.commit_sha, repository_commits
        )
        if not repository_commits:
            return []
        namespace = _ci_run_namespace(c)
        runs = select(*namespace).where(
            *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
            c.captured_at <= as_of,
            condition,
        )
        return _query_fact_models(
            self._connection,
            org_id,
            FactTable.CI_OUTCOMES,
            False,
            CIOutcome,
            include_raw=False,
            conditions=(c.captured_at <= as_of, tuple_(*namespace).in_(runs)),
            order_by=(c.captured_at, c.outcome_id),
            limit=limit,
            label="CI outcome",
        )

    def count_unnamed_ci_outcomes(self, org_id: OrgId, as_of: datetime) -> int:
        """Count visible receipts without a repository slug."""
        org_id = _EVIDENCE_ORG.validate_python(org_id)
        _require_aware(as_of, "as_of must be timezone-aware")
        c = ci_outcomes.c
        return (
            self._connection.scalar(
                select(func.count())
                .select_from(ci_outcomes)
                .where(
                    *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                    c.captured_at <= as_of,
                    c.repo.is_(None),
                )
            )
            or 0
        )

    def stream_ci_attempts(self, org_id: OrgId, as_of: datetime) -> Iterator[CIOutcome]:
        """Keep runs contiguous even when their receipts name different commits.

        Window minima are sort coordinates only. Every receipt retains its own
        fields. Consistent runs arrive together by commit and workflow definition.
        """
        org_id = _EVIDENCE_ORG.validate_python(org_id)
        _require_aware(as_of, "as_of must be timezone-aware")
        deadline = self._deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise _statement_deadline_exceeded()
        c = ci_outcomes.c
        namespace = _ci_run_namespace(c)

        def coordinate(column):
            return func.min(column.collate("C")).over(partition_by=namespace)

        statement = (
            select(
                c.org_id,
                c.outcome_id,
                c.repository_provider,
                c.repository_host,
                c.repository_id,
                c.repo,
                c.commit_sha,
                c.branch,
                c.provider,
                c.ci_instance_host,
                c.run_id,
                c.run_attempt,
                c.workflow_id,
                c.workflow_path,
                c.workflow_name,
                c.result,
                c.attestation,
                c.occurred_at,
                c.captured_at,
            )
            .where(
                *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                c.captured_at <= as_of,
            )
            .order_by(
                c.repository_provider.collate("C"),
                c.repository_host.collate("C"),
                coordinate(c.repository_id),
                coordinate(c.commit_sha),
                c.provider.collate("C"),
                c.ci_instance_host.collate("C"),
                coordinate(c.branch),
                coordinate(c.workflow_id),
                coordinate(c.workflow_path),
                c.run_id.collate("C"),
                c.run_attempt.nulls_first(),
                c.outcome_id.collate("C"),
            )
        )
        with self._connection.execute(
            statement.execution_options(yield_per=256)
        ) as rows:
            for index, row in enumerate(rows.mappings()):
                if (
                    deadline is not None
                    and (index & 255) == 0
                    and time.monotonic() >= deadline
                ):
                    raise _statement_deadline_exceeded()
                yield CIOutcome.model_construct(
                    schema_version=2,
                    org_id=row["org_id"],
                    outcome_id=row["outcome_id"],
                    repository_provider=ForgeProvider(row["repository_provider"]),
                    repository_host=row["repository_host"],
                    repository_id=row["repository_id"],
                    repo=row["repo"],
                    commit_sha=row["commit_sha"],
                    branch=row["branch"],
                    provider=CIProvider(row["provider"]),
                    ci_instance_host=row["ci_instance_host"],
                    run_id=row["run_id"],
                    run_attempt=row["run_attempt"],
                    workflow_id=row["workflow_id"],
                    workflow_path=row["workflow_path"],
                    workflow_name=row["workflow_name"],
                    result=CIResult(row["result"]),
                    attestation=AttestationSource(row["attestation"]),
                    occurred_at=row["occurred_at"],
                    captured_at=row["captured_at"],
                    run_url=None,
                    provider_result=None,
                    error_type=None,
                    reason=None,
                    source_event_type=None,
                    source_spec_version=None,
                    source_event_id=None,
                    pr_numbers=[],
                    raw={},
                    ingest_transformations=[],
                )

    @contextmanager
    def stream_context_source(
        self, org_id: OrgId, session_id: NonEmptyId
    ) -> Iterator[
        tuple[ContextScanMetadata, Iterator[tuple[NonEmptyId, EvidenceReadItem]]]
    ]:
        """Consume a complete keyword source before leaving this snapshot."""
        org_id, session_id = _evidence_scope(org_id, session_id)
        with self._stream_context_scan(
            org_id, (session_id,), None, singleton_id=session_id
        ) as source:
            yield source

    @contextmanager
    def stream_context_discovery_source(
        self,
        org_id: OrgId,
        session_ids: Sequence[NonEmptyId] | set[NonEmptyId],
        commit: ContextCommitAnchor | None = None,
    ) -> Iterator[
        tuple[ContextScanMetadata, Iterator[tuple[NonEmptyId, EvidenceReadItem]]]
    ]:
        """Stream one complete authorized grant with aggregate keyword limits."""
        org_id, session_ids = _context_discovery_scope(org_id, session_ids, commit)
        with self._stream_context_scan(org_id, session_ids, commit) as source:
            yield source

    @contextmanager
    def _stream_context_scan(self, org_id, session_ids, commit, *, singleton_id=None):
        if singleton_id is None:
            headers = _visible_sessions(org_id, session_ids).subquery("session_headers")
            # A fully hidden Session contributes no call counts to discovery.
            scope = select(headers.c.session_id).cte("visible_sessions")
        conditions = [
            *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
            inference_calls.c.session_id.in_(session_ids),
        ]
        metadata_names = _EVIDENCE_METADATA_TEXT_COLUMNS
        columns = _evidence_metadata_columns()
        if singleton_id is None:
            metadata_names = ("session_id", *metadata_names)
            columns.insert(0, inference_calls.c.session_id)
        metadata_bytes = sum(
            func.coalesce(_encoded_bytes(name), 0) for name in metadata_names
        )
        row_bytes = metadata_bytes + sum(
            _encoded_bytes(name) for name in ("input_messages", "output_messages")
        )
        active_ic_q = (
            select(
                fact_quarantine.c.fact_id,
                fact_quarantine.c.action,
            )
            .ext(distinct_on(fact_quarantine.c.fact_id))
            .where(
                fact_quarantine.c.org_id == org_id,
                fact_quarantine.c.fact_table == FactTable.INFERENCE_CALLS.value,
            )
            .order_by(
                fact_quarantine.c.fact_id,
                fact_quarantine.c.quarantine_revision.desc(),
            )
            .subquery()
        )
        visible_filter = inference_calls.c.inference_call_id.not_in(
            select(active_ic_q.c.fact_id).where(
                active_ic_q.c.action == QuarantineAction.QUARANTINE.value
            )
        )
        calls_stats = (
            select(
                func.count().filter(visible_filter).label("visible_count"),
                func.coalesce(func.sum(row_bytes).filter(visible_filter), 0).label(
                    "visible_size"
                ),
                func.coalesce(func.max(row_bytes).filter(visible_filter), 0).label(
                    "visible_largest"
                ),
                func.coalesce(func.sum(metadata_bytes).filter(visible_filter), 0).label(
                    "visible_metadata_size"
                ),
                func.count().label("total_count"),
            )
            .select_from(inference_calls)
            .where(
                inference_calls.c.org_id == org_id,
                inference_calls.c.session_id.in_(
                    session_ids
                    if singleton_id is not None
                    else select(scope.c.session_id)
                ),
            )
            .subquery("calls_stats")
        )
        rev_subq = (
            select(func.coalesce(func.max(fact_quarantine.c.quarantine_revision), 0))
            .where(fact_quarantine.c.org_id == org_id)
            .scalar_subquery()
            .label("revision")
        )
        if singleton_id is not None:
            session_col_a = _session_present(
                org_id, singleton_id, calls_stats.c.visible_count
            ).label("session_a")
            session_col_b = literal(0).label("session_b")
        else:
            header_bytes = func.octet_length(scope.c.session_id)
            session_stats = select(
                func.coalesce(func.sum(header_bytes), 0).label("header_size"),
                func.coalesce(func.max(header_bytes), 0).label("header_largest"),
            ).subquery("session_stats")
            session_col_a = session_stats.c.header_size.label("session_a")
            session_col_b = session_stats.c.header_largest.label("session_b")
        matches_statement = None
        if commit is not None:
            matches_statement = _context_commit_matches(org_id, session_ids, commit)
            match_source = matches_statement.subquery("match_source")
            match_bytes = sum(
                func.octet_length(match_source.c[name])
                for name in ("session_id", "observation_id")
            )
            match_stats = select(
                func.coalesce(func.sum(match_bytes), 0).label("match_size"),
                func.coalesce(func.max(match_bytes), 0).label("match_largest"),
            ).subquery("match_stats")
            match_col_a = match_stats.c.match_size.label("match_a")
            match_col_b = match_stats.c.match_largest.label("match_b")
        else:
            match_col_a = literal(0).label("match_a")
            match_col_b = literal(0).label("match_b")
        from_clause = calls_stats
        if singleton_id is None:
            from_clause = from_clause.join(session_stats, true())
        if commit is not None:
            from_clause = from_clause.join(match_stats, true())
        preflight = select(
            rev_subq,
            session_col_a,
            session_col_b,
            calls_stats.c.visible_count,
            calls_stats.c.visible_size,
            calls_stats.c.visible_largest,
            calls_stats.c.visible_metadata_size,
            calls_stats.c.total_count,
            match_col_a,
            match_col_b,
        ).select_from(from_clause)
        (
            revision,
            session_a,
            session_b,
            count,
            size,
            largest,
            metadata_size,
            total,
            match_size,
            match_largest,
        ) = self._connection.execute(preflight).one()
        revision = int(revision)
        self._quarantine_revisions[org_id] = revision
        if singleton_id is not None:
            if not session_a:
                raise EvidenceReadError("evidence_unavailable")
            found = (singleton_id,)
            header_size = len(singleton_id.encode("utf-8"))
            header_largest = 0
        else:
            header_size, header_largest = int(session_a), int(session_b)
        count, size, largest, metadata_size, total = map(
            int, (count, size, largest, metadata_size, total)
        )
        metadata_size += header_size
        if singleton_id is None:
            size += header_size
            largest = max(largest, header_largest)
        _check_inventory_limit(count)
        if commit is not None:
            size += int(match_size)
            metadata_size += int(match_size)
            largest = max(largest, int(match_largest))
        for amount, limit in (
            (size, evidence.CONTEXT_SCAN_SOURCE_BYTES_LIMIT),
            (largest, evidence.CONTEXT_SCAN_ROW_BYTES_LIMIT),
            (metadata_size, evidence.CONTEXT_SCAN_METADATA_BYTES_LIMIT),
        ):
            if amount > limit:
                raise EvidenceReadError(
                    "evidence_source_limit", bytes=amount, limit=limit
                )
        matches = {}
        if singleton_id is None:
            if matches_statement is not None:
                m = matches_statement.subquery("commit_matches")
                found_list: list[str] = []
                seen_found: set[str] = set()
                with self._connection.execute(
                    select(
                        headers.c.session_id,
                        m.c.observation_id,
                        m.c.captured_at,
                    )
                    .select_from(
                        headers.outerjoin(m, m.c.session_id == headers.c.session_id)
                    )
                    .order_by(headers.c.session_id)
                ) as rows:
                    for sid, obs_id, cap_at in rows:
                        if sid not in seen_found:
                            seen_found.add(sid)
                            found_list.append(sid)
                        if obs_id is not None:
                            matches[sid] = ContextCommitMatch(obs_id, cap_at)
                found = tuple(found_list)
            else:
                with self._connection.execute(
                    select(headers.c.session_id).order_by(headers.c.session_id)
                ) as rows:
                    found = tuple(rows.scalars())
        elif matches_statement is not None:
            with self._connection.execute(matches_statement) as rows:
                matches = {
                    row["session_id"]: ContextCommitMatch(
                        row["observation_id"], row["captured_at"]
                    )
                    for row in rows.mappings()
                }
        metadata = ContextScanMetadata(
            authorized_sessions=len(session_ids),
            quarantine_revision=revision,
            visible_inference_calls=count,
            quarantined_inference_calls=total - count,
            sessions=tuple(
                ContextScanSession(identifier, matches.get(identifier))
                for identifier in found
            ),
            commit=commit,
        )
        statement = (
            select(
                *columns,
                inference_calls.c.input_messages,
                inference_calls.c.output_messages,
            )
            .where(*conditions)
            .order_by(
                inference_calls.c.session_id,
                inference_calls.c.observed_at,
                inference_calls.c.inference_call_id,
            )
        )
        exhausted = False
        with self._connection.execute(statement.execution_options(yield_per=1)) as rows:

            def iterate():
                nonlocal exhausted
                part_count = 0
                for row in rows.mappings():
                    if singleton_id is not None:
                        # Preserve the singleton inventory's metadata validation.
                        _evidence_metadata(row)
                    session_id = singleton_id or row["session_id"]
                    for side in ("input", "output"):
                        part_count = yield from _context_scan_side(
                            row, session_id, side, part_count
                        )
                    # No decoded side or preceding row survives the next fetch.
                    del row
                if part_count > evidence.CONTEXT_SCAN_PART_LIMIT:
                    raise EvidenceReadError(
                        "retrieval_part_limit",
                        count=part_count,
                        limit=evidence.CONTEXT_SCAN_PART_LIMIT,
                    )
                exhausted = True

            items = iterate()
            try:
                yield metadata, items
                if not exhausted:
                    raise RuntimeError("Keyword source must be completely consumed")
            finally:
                items.close()

    def __init__(
        self, connection: Connection, *, deadline: float | None = None
    ) -> None:
        self._connection = connection
        self._deadline = deadline
        self._quarantine_revisions: dict[str, int] = {}

    def quarantine_revision(self, org_id: str) -> int:
        # Immutable within one REPEATABLE READ READ ONLY transaction.
        cached = self._quarantine_revisions.get(org_id)
        if cached is not None:
            return cached
        revision = _quarantine_revision(self._connection, org_id)
        self._quarantine_revisions[org_id] = revision
        return revision

    @contextmanager
    def _conn(self) -> Iterator[Connection]:
        yield self._connection

    @contextmanager
    def _snap(self) -> Iterator[_FactSnapshot]:
        yield self

    @contextmanager
    def read_snapshot(self) -> Iterator[_FactSnapshot]:
        yield self


_EVIDENCE_ID = TypeAdapter(NonEmptyId)
_EVIDENCE_ORG = TypeAdapter(OrgId)
_EVIDENCE_METADATA = TypeAdapter(EvidenceCallMetadata)
_EVIDENCE_METADATA_TEXT_COLUMNS = ("inference_call_id", "model_provider", "model")


def _context_discovery_scope(org_id, session_ids, commit):
    if commit is not None and not isinstance(commit, ContextCommitAnchor):
        raise ValueError("invalid context commit anchor")
    return _EVIDENCE_ORG.validate_python(org_id), evidence.validate_context_session_ids(
        session_ids
    )


def _context_commit_matches(org_id, session_ids, commit):
    """Select direct identity witnesses; no repository-name resolution is implied.

    Each source that reported the edge has its own observation. The earliest
    one represents the Session's match.
    """
    observations = session_commit_observations
    return (
        select(
            observations.c.session_id,
            observations.c.observation_id,
            observations.c.captured_at,
        )
        .ext(distinct_on(observations.c.session_id))
        .where(
            *_fact_conditions(org_id, FactTable.SESSION_COMMIT_OBSERVATIONS, False),
            observations.c.session_id.in_(session_ids),
            observations.c.repository_provider == commit.repository_provider.value,
            observations.c.repository_host == commit.repository_host,
            observations.c.repository_id == commit.repository_id,
            observations.c.commit_sha == commit.commit_sha,
        )
        .order_by(
            observations.c.session_id,
            observations.c.captured_at,
            observations.c.observation_id,
        )
    )


def _evidence_scope(org_id: OrgId, session_id: NonEmptyId) -> tuple[OrgId, NonEmptyId]:
    return _EVIDENCE_ORG.validate_python(org_id), _EVIDENCE_ID.validate_python(
        session_id
    )


def _evidence_conditions(
    org_id: OrgId, session_id: NonEmptyId, identifiers: set[str] | None = None
) -> list:
    return [
        *_inference_content_conditions(org_id, inference_call_ids=identifiers),
        inference_calls.c.session_id == session_id,
    ]


def _evidence_metadata_columns() -> list:
    return [
        inference_calls.c[name]
        for name in (*_EVIDENCE_METADATA_TEXT_COLUMNS, "observed_at")
    ]


def _evidence_metadata(row: Mapping) -> EvidenceCallMetadata:
    return _EVIDENCE_METADATA.validate_python(
        {name: row[name] for name in (*_EVIDENCE_METADATA_TEXT_COLUMNS, "observed_at")}
    )


def _check_evidence_bytes(size: int) -> None:
    if size > evidence.EVIDENCE_SOURCE_BYTES_LIMIT:
        raise EvidenceReadError(
            "evidence_source_limit",
            bytes=size,
            limit=evidence.EVIDENCE_SOURCE_BYTES_LIMIT,
        )


def _check_inventory_limit(count: int) -> None:
    if count > evidence.EVIDENCE_INVENTORY_LIMIT:
        raise EvidenceReadError(
            "evidence_inventory_limit",
            count=count,
            limit=evidence.EVIDENCE_INVENTORY_LIMIT,
        )


def _read_inference_calls(
    connection: Connection,
    org_id: str,
    include_quarantined: bool,
    *,
    inference_call_ids: set[str] | None = None,
    include_raw: bool,
    captured_after: datetime | None = None,
) -> list[InferenceCall]:
    conditions = list(
        _fact_conditions(org_id, FactTable.INFERENCE_CALLS, include_quarantined)
    )
    if inference_call_ids is not None:
        if not inference_call_ids:
            return []
        conditions.append(
            inference_calls.c.inference_call_id.in_(sorted(inference_call_ids))
        )
    if captured_after is not None:
        conditions.append(inference_calls.c.captured_at >= captured_after)
    statement = (
        select(*_columns_except(inference_calls, *_PHYSICAL_CALL_COLUMNS))
        if include_raw
        else select(*_columns_except(inference_calls, "raw", *_PHYSICAL_CALL_COLUMNS))
    )
    statement = statement.where(*conditions).order_by(
        inference_calls.c.observed_at, inference_calls.c.inference_call_id
    )
    if not include_raw:
        _check_inference_payload_budget(
            connection,
            statement,
            ("input_messages", "output_messages"),
            label="Rollout Inference call",
        )
    with connection.execute(statement.execution_options(yield_per=1)) as rows:
        return [_inference_call_from_row(row) for row in rows.mappings()]


def _inference_call_from_row(row: Mapping) -> InferenceCall:
    return InferenceCall.model_validate(row)


def _validated_identity_filter(identifiers: set[str]) -> tuple[str, ...]:
    return _validated_single_column_ids(
        identifiers,
        limit=COMPOSITE_FILTER_KEY_LIMIT,
        label="Inference call identity filter",
        unit="keys",
    )


_CALL_REF = TypeAdapter(tuple[NonEmptyId, CallRefKind, NonEmptyId])


def _validated_call_refs(references: set[CallRef]) -> list[tuple[str, str, str]]:
    if len(references) > COMPOSITE_FILTER_KEY_LIMIT:
        raise OperationalReportLimitExceeded(
            f"Call reference filter exceeds {COMPOSITE_FILTER_KEY_LIMIT} keys"
        )
    return sorted({_CALL_REF.validate_python(tuple(ref)) for ref in references})


def _identity_aliases(aliases: Iterable[tuple[str, str]]) -> dict[str, object]:
    """Split typed aliases into the two identity fields."""
    by_kind: dict[str, list[str]] = {kind: [] for kind in get_args(CallRefKind)}
    for kind, identifier in aliases:
        by_kind[kind].append(identifier)
    return {
        "model_call_id": next(iter(by_kind["model_call"]), None),
        "tool_call_ids": tuple(sorted(by_kind["tool_call"])),
    }


def _validated_single_column_ids(
    identifiers: set[str], *, limit: int, label: str, unit: str = "IDs"
) -> tuple[str, ...]:
    if len(identifiers) > limit:
        raise OperationalReportLimitExceeded(f"{label} exceeds {limit} {unit}")
    return tuple(sorted({_EVIDENCE_ID.validate_python(value) for value in identifiers}))


def _time_windows(windows: list[tuple[datetime, datetime]], column):
    if len(windows) > INFERENCE_REPORT_ROW_LIMIT:
        raise OperationalReportLimitExceeded("Too many scoring windows")
    for lo, hi in windows:
        _require_aware(lo, "window start must be timezone-aware")
        _require_aware(hi, "window end must be timezone-aware")
        if lo > hi:
            raise ValueError("window end precedes start")
    return (
        func.unnest(
            literal([lo for lo, _ in windows], type_=ARRAY(column.type)),
            literal([hi for _, hi in windows], type_=ARRAY(column.type)),
        )
        .table_valued("lo", "hi")
        .render_derived()
    )


def _read_report_calls(
    connection: Connection,
    conditions: Sequence[object],
    limit: int | None,
    label: str,
    *,
    check_only: bool = False,
) -> list[ReportInferenceCall]:
    statement = (
        select(
            *(
                inference_calls.c[name]
                for name in ReportInferenceCall.__dataclass_fields__
            )
        )
        .where(*conditions)
        .order_by(inference_calls.c.observed_at, inference_calls.c.inference_call_id)
    )
    if limit is not None:
        statement = statement.limit(limit + 1)
    _check_inference_payload_budget(
        connection,
        statement,
        ("output_messages",),
        label=label,
        limit=limit,
        total_bytes_limit=INFERENCE_PROJECTION_BYTES_LIMIT,
    )
    if check_only:
        return []
    with connection.execute(statement.execution_options(yield_per=256)) as rows:
        return [
            ReportInferenceCall(
                inference_call_id=row[0],
                org_id=row[1],
                session_id=row[2],
                user_id=row[3],
                gateway_provider=_GATEWAY_PROVIDER_BY_VALUE[row[4]],
                model_provider=row[5],
                model=row[6],
                input_tokens=row[7],
                output_tokens=row[8],
                duration_ms=row[9],
                model_call_id=row[10],
                observed_at=row[11],
                captured_at=row[12],
                output_messages=_messages(row[13]),
            )
            for row in rows
        ]


def _inference_content_conditions(
    org_id: str,
    *,
    inference_call_ids: set[str] | None = None,
    captured_through: datetime | None = None,
) -> list:
    conditions = list(_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False))
    if inference_call_ids is not None:
        # Stay below PostgreSQL's parameter ceiling, including tenancy filters.
        if len(inference_call_ids) > 50_000:
            raise OperationalReportLimitExceeded(
                "Inference call selection exceeds 50000 IDs"
            )
        conditions.append(
            inference_calls.c.inference_call_id.in_(sorted(inference_call_ids))
        )
    if captured_through is not None:
        conditions.append(inference_calls.c.captured_at <= captured_through)
    return conditions


def _check_inference_payload_budget(
    connection: Connection,
    statement,
    content_columns: tuple[str, ...],
    *,
    label: str,
    limit: int | None = None,
    total_bytes_limit: int | None = None,
) -> None:
    """Check scalar byte lengths without transferring or interpreting JSON TEXT."""
    encoded_bytes = sum(_encoded_bytes(name) for name in content_columns)
    sizes = (
        statement.with_only_columns(encoded_bytes.label("encoded_bytes"))
        .order_by(None)
        .subquery()
    )
    count, largest, total = connection.execute(
        select(
            func.count(),
            func.max(sizes.c.encoded_bytes),
            func.sum(sizes.c.encoded_bytes),
        )
    ).one()
    if limit is not None and count > limit:
        raise OperationalReportLimitExceeded(f"{label} exceeds {limit}")
    if largest is not None and largest > INFERENCE_CALL_ROW_BYTES_LIMIT:
        raise OperationalReportLimitExceeded(
            f"{label} row exceeds {INFERENCE_CALL_ROW_BYTES_LIMIT} encoded content bytes"
        )
    if (
        total_bytes_limit is not None
        and total is not None
        and total > total_bytes_limit
    ):
        raise OperationalReportLimitExceeded(
            f"{label} exceeds {total_bytes_limit} encoded content bytes"
        )


def _messages(value: list[object]) -> list[InferenceMessage]:
    return [InferenceMessage.model_validate(message) for message in value]


def _context_scan_side(row, session_id, side, part_count):
    """Release one decoded side before its caller decodes another."""
    for message_index, message in enumerate(_messages(row[f"{side}_messages"])):
        part_count += len(message.parts)
        # Count the complete byte-bounded population after overflow, without
        # retaining further parts or reporting an invented complete count.
        if part_count > evidence.CONTEXT_SCAN_PART_LIMIT:
            continue
        for part_index, part in enumerate(message.parts):
            yield (
                session_id,
                EvidenceReadItem(
                    EvidenceReference(
                        row["inference_call_id"], side, message_index, part_index
                    ),
                    row["observed_at"],
                    message.role,
                    message.finish_reason,
                    part,
                ),
            )
    return part_count


def _columns_except(table, *excluded: str) -> list[object]:
    return [column for column in table.c if column.name not in excluded]


def _require_aware(value: datetime, message: str) -> None:
    if value.utcoffset() is None:
        raise ValueError(message)


def _validate_bounded_fact_read(
    captured_through: datetime | None, limit: int | None, label: str
) -> None:
    if captured_through is not None:
        _require_aware(captured_through, "captured_through must be timezone-aware")
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError(f"{label} limit must be positive")


def _bounded_fact_rows(connection, statement, limit: int | None, label: str):
    if limit is not None:
        statement = statement.limit(limit + 1)
    rows = connection.execute(statement).mappings().all()
    if limit is not None and len(rows) > limit:
        raise OperationalReportLimitExceeded(f"{label} cohort exceeds {limit}")
    return rows


def _captured_between_conditions(
    column: object, captured_between: tuple[datetime, datetime]
) -> list[object]:
    lower, upper = captured_between
    _require_aware(lower, "captured_between bounds must be timezone-aware")
    _require_aware(upper, "captured_between bounds must be timezone-aware")
    if lower >= upper:
        raise ValueError("captured_between lower bound must precede upper bound")
    return [column >= lower, column < upper]


def _tool_call_select(include_raw: bool):
    table = tool_call_observations
    return (
        select(table)
        if include_raw
        else select(*_columns_except(table, "raw", "tool_input"))
    )


_FactModelT = TypeVar("_FactModelT", bound=BaseModel)


def _query_fact_models(
    connection: Connection,
    org_id: str,
    fact_table: FactTable,
    include_quarantined: bool,
    model: type[_FactModelT],
    *,
    conditions: Sequence[object] = (),
    order_by: Sequence[object],
    limit: int | None = None,
    label: str | None = None,
    include_raw: bool = True,
) -> list[_FactModelT]:
    table = _FACT_TABLES[fact_table]
    statement = select(table) if include_raw else select(*_columns_except(table, "raw"))
    statement = statement.where(
        *_fact_conditions(org_id, fact_table, include_quarantined), *conditions
    ).order_by(*order_by)
    rows = (
        _bounded_fact_rows(connection, statement, limit, label)
        if label is not None
        else connection.execute(statement).mappings()
    )
    return [model.model_validate(row) for row in rows]


def _read_decisions(
    connection: Connection,
    org_id: str,
    include_quarantined: bool,
    *,
    include_raw: bool = True,
    decision_ids: set[str] | None = None,
    captured_through: datetime | None = None,
    session_ids: set[str] | None = None,
    limit: int | None = None,
) -> list[DeveloperDecision]:
    _validate_bounded_fact_read(captured_through, limit, "Developer decision")
    if any(values is not None and not values for values in (decision_ids, session_ids)):
        return []
    conditions = []
    if decision_ids is not None:
        conditions.append(developer_decisions.c.decision_id.in_(sorted(decision_ids)))
    if captured_through is not None:
        conditions.append(developer_decisions.c.captured_at <= captured_through)
    if session_ids is not None:
        conditions.append(developer_decisions.c.session_id.in_(sorted(session_ids)))
    return _query_fact_models(
        connection,
        org_id,
        FactTable.DEVELOPER_DECISIONS,
        include_quarantined,
        DeveloperDecision,
        include_raw=include_raw,
        conditions=conditions,
        order_by=(developer_decisions.c.occurred_at, developer_decisions.c.decision_id),
        limit=limit,
        label="Developer decision",
    )


def _read_ci_outcomes(
    connection: Connection,
    org_id: str,
    include_quarantined: bool,
    *,
    include_raw: bool = True,
    outcome_ids: set[str] | None = None,
    captured_through: datetime | None = None,
    commit_sha: CommitSha | None = None,
    repository_commits: set[RepositoryCommitReadKey] | None = None,
    limit: int | None = None,
) -> list[CIOutcome]:
    _validate_bounded_fact_read(captured_through, limit, "CI outcome")
    conditions = []
    if outcome_ids is not None:
        conditions.append(ci_outcomes.c.outcome_id.in_(sorted(outcome_ids)))
    if captured_through is not None:
        conditions.append(ci_outcomes.c.captured_at <= captured_through)
    if commit_sha is not None:
        conditions.append(
            ci_outcomes.c.commit_sha == _COMMIT_SHA.validate_python(commit_sha)
        )
    if repository_commits is not None:
        conditions.append(
            _repository_value_filter(
                ci_outcomes, ci_outcomes.c.commit_sha, repository_commits
            )
        )
    if outcome_ids is not None and not outcome_ids:
        return []
    return _query_fact_models(
        connection,
        org_id,
        FactTable.CI_OUTCOMES,
        include_quarantined,
        CIOutcome,
        include_raw=include_raw,
        conditions=conditions,
        order_by=(ci_outcomes.c.captured_at, ci_outcomes.c.outcome_id),
        limit=limit,
        label="CI outcome",
    )


def _in_values(column, items: Collection[str] | Collection[int]):
    """Bind one array, so a large selection stays below the parameter ceiling."""
    return column == func.any(literal(sorted(items), type_=ARRAY(column.type)))


def _evidence_select(
    org_id: str, captured_through: datetime, fact_table: FactTable, role: str
):
    """Project one role of a repository Fact; an absent head has no evidence."""
    table = _FACT_TABLES[fact_table]
    prefix = "head_repository" if role == "head_repo" else "repository"
    return select(
        literal(fact_table.value).label("source_table"),
        literal(role).label("role"),
        table.c.org_id,
        _FACT_PRIMARY_KEYS[fact_table].label("source_fact_id"),
        table.c[role].label("repo"),
        table.c.captured_at,
        *(
            table.c[f"{prefix}_{part}"].label(f"repository_{part}")
            for part in _IDENTITY_PARTS
        ),
    ).where(
        *_fact_conditions(org_id, fact_table, False),
        table.c.captured_at <= captured_through,
        table.c[f"{prefix}_id"].is_not(None),
    )


def _interned_keys(
    connection: Connection, org_id: str, keys: Set[RepositoryReadKey]
) -> list[int]:
    """Look up internal keys first: PostgreSQL plans a bound array by its size."""
    if not keys:
        return []
    columns = [
        repositories.c[name] for name in ("provider", "host", "provider_repository_id")
    ]
    return list(
        connection.scalars(
            select(repositories.c.repository_pk).where(
                repositories.c.org_id == org_id, _in_rows(columns, sorted(keys))
            )
        )
    )


def _name_representatives(
    org_id: str,
    captured_through: datetime,
    fact_table: FactTable,
    role: str,
    interned_keys: list[int],
    names: Set[str],
):
    """Select one visible source per (Repository, name) among the selection."""
    # ponytail: this aggregates every Fact of a selected Repository. A name
    # index led by repository_pk would allow a skip scan if one grows too large.
    table = _STORED_TABLES[fact_table]
    primary_key = table.c[_FACT_PRIMARY_KEYS[fact_table].name]
    interned = table.c["head_repository_pk" if role == "head_repo" else "repository_pk"]
    selections = [
        selection
        for present, selection in (
            (bool(interned_keys), _in_values(interned, interned_keys)),
            (bool(names), _in_values(table.c[role], names)),
        )
        if present
    ]
    # Separate branches let each selection use its own index.
    return [
        select(
            literal(fact_table.value),
            func.min(primary_key.collate("C")),
            literal(role),
        )
        .where(
            *_fact_conditions(org_id, fact_table, False, table),
            table.c.captured_at <= captured_through,
            table.c[role].is_not(None),
            selection,
        )
        .group_by(interned, table.c[role])
        for selection in selections
    ]


def _rename_filter(org_id: str, interned_keys: list[int], names: Set[str]):
    table = schema.repository_renames
    branches = [
        select(table.c.rename_id).where(table.c.org_id == org_id, selection)
        for present, selection in (
            (bool(interned_keys), _in_values(table.c.repository_pk, interned_keys)),
            (bool(names), _in_values(table.c.old_repo, names)),
            (bool(names), _in_values(table.c.new_repo, names)),
        )
        if present
    ]
    if not branches:
        return None
    return repository_renames.c.rename_id.in_(union_all(*branches))


def _repository_components(row) -> RepositoryReadKey:
    return row.repository_provider, row.repository_host, row.repository_id


def _repository_evidence(row: Mapping) -> RepositoryIdentityEvidence:
    return RepositoryIdentityEvidence(
        **{
            **row,
            "source_table": _FACT_TABLE_BY_VALUE[row["source_table"]],
            "repository_provider": ForgeProvider(row["repository_provider"]),
        }
    )


def _session_facts(
    org_id,
    *,
    session_id=None,
    as_of=None,
    include_quarantined=False,
    tables=_SESSION_FACT_TABLE_ORDER,
    metadata=False,
):
    """Project only receipt time and identity, without repository or content joins."""
    if as_of is not None:
        _require_aware(as_of, "as_of must be timezone-aware")
    branches = []
    for kind in tables:
        table = _STORED_TABLES[kind]
        c = table.c
        branch = select(c.session_id).where(
            *_fact_conditions(org_id, kind, include_quarantined, table)
        )
        if metadata:
            branch = branch.add_columns(
                c.captured_at, c.get("user_id", null().cast(Text)).label("user_id")
            )
        if session_id is not None:
            branch = branch.where(c.session_id == session_id)
        if as_of is not None:
            branch = branch.where(c.captured_at <= as_of)
        branches.append(branch)
    return union_all(*branches).subquery("session_facts")


def _visible_sessions(org_id, session_ids):
    """Probe each requested Session, stopping at its first visible Fact.

    The order binds each probe to the Session receipt index. For EXISTS, the
    planner expects an early match and can scan the whole table instead.
    """
    requested = select(
        func.unnest(literal(sorted(session_ids), type_=ARRAY(Text))).label("session_id")
    ).subquery("requested_sessions")
    probes = []
    for kind in _SESSION_FACT_TABLE_ORDER:
        table = _STORED_TABLES[kind]
        probes.append(
            select(table.c.captured_at)
            .where(
                *_fact_conditions(org_id, kind, False, table),
                table.c.session_id == requested.c.session_id,
            )
            .order_by(table.c.captured_at)
            .limit(1)
            .correlate(requested)
            .scalar_subquery()
            .is_not(None)
        )
    return select(requested.c.session_id).where(or_(*probes))


def _session_present(org_id, session_id, visible_calls):
    """Reuse the preflight call count and probe only the remaining Fact tables."""
    others = _session_facts(
        org_id,
        session_id=session_id,
        tables=[
            kind
            for kind in _SESSION_FACT_TABLE_ORDER
            if kind != FactTable.INFERENCE_CALLS
        ],
    )
    return or_(visible_calls > 0, select(1).select_from(others).exists())


def _session_summary(org_id, as_of, include_quarantined, session_id=None):
    facts = _session_facts(
        org_id,
        session_id=session_id,
        as_of=as_of,
        include_quarantined=include_quarantined,
        metadata=True,
    ).c
    # MIN and MAX ignore unknown users. Both are NULL when no identity is known.
    first_user = func.min(facts.user_id)
    conflict = first_user.is_distinct_from(func.max(facts.user_id))
    return select(
        literal(org_id).label("org_id"),
        facts.session_id,
        case((~conflict, first_user)).label("user_id"),
        conflict.label("user_id_conflict"),
        func.min(facts.captured_at).label("first_observed_at"),
        func.max(facts.captured_at).label("last_observed_at"),
    ).group_by(facts.session_id)


def _session_dossier_coverage(
    connection: Connection, org_id: str, session_id: str, as_of: datetime | None
) -> dict[str, SessionFactCoverage]:
    counts = _count_table_totals_and_visible(
        connection,
        org_id,
        _SESSION_FACT_TABLE_ORDER,
        session_id=session_id,
        as_of=as_of,
    )
    return {
        fact_table.value: SessionFactCoverage(
            total=counts[fact_table][0],
            visible=counts[fact_table][1],
            quarantined=counts[fact_table][0] - counts[fact_table][1],
        )
        for fact_table in _SESSION_FACT_TABLES
    }


def _session_dossier_timeline(
    connection: Connection,
    org_id: str,
    session_id: str,
    coverage: Mapping[str, SessionFactCoverage],
    as_of: datetime | None,
    include_quarantined: bool,
) -> list[SessionTimelineProjection]:
    # Commit observations have optional event times and their own dossier edges.
    active_q = _active_quarantined_cte(org_id, "dossier_tl_q")

    def _admitted(fact_table: FactTable):
        table = _STORED_TABLES[fact_table]
        conditions = [table.c.org_id == org_id, table.c.session_id == session_id]
        if as_of is not None:
            conditions.append(table.c.captured_at <= as_of)
        if not include_quarantined:
            conditions.append(
                _FACT_PRIMARY_KEYS[fact_table].not_in(
                    select(active_q.c.fact_id).where(
                        active_q.c.fact_table == fact_table.value
                    )
                )
            )
        return conditions

    def _has_rows(kind: FactTable):
        counts = coverage[kind.value]
        return counts.total if include_quarantined else counts.visible

    branches = []
    if _has_rows(FactTable.INFERENCE_CALLS):
        branches.append(
            select(
                inference_calls.c.observed_at.label("occurred_at"),
                func.json_build_array(
                    literal("inference_call"),
                    inference_calls.c.inference_call_id,
                    inference_calls.c.gateway_provider,
                    inference_calls.c.model_provider,
                    inference_calls.c.model,
                    inference_calls.c.input_tokens,
                    inference_calls.c.output_tokens,
                    inference_calls.c.duration_ms,
                    inference_calls.c.model_call_id,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.INFERENCE_CALLS))
        )
    if _has_rows(FactTable.DEVELOPER_DECISIONS):
        branches.append(
            select(
                developer_decisions.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("developer_decision"),
                    developer_decisions.c.decision_id,
                    developer_decisions.c.agent_harness,
                    developer_decisions.c.verdict_kind,
                    developer_decisions.c.tool_name,
                    developer_decisions.c.interaction_mode,
                    developer_decisions.c.file_path.is_not(None),
                    developer_decisions.c.call_ref_kind,
                    developer_decisions.c.call_ref_id,
                    developer_decisions.c.commit_sha,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.DEVELOPER_DECISIONS))
        )
    if _has_rows(FactTable.EDIT_OBSERVATIONS):
        branches.append(
            select(
                edit_observations.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("edit_observation"),
                    edit_observations.c.observation_id,
                    edit_observations.c.agent_harness,
                    edit_observations.c.tool_name,
                    edit_observations.c.call_ref_kind,
                    edit_observations.c.call_ref_id,
                    edit_observations.c.external_lines_added.is_not(None),
                    edit_observations.c.external_lines_removed.is_not(None),
                    edit_observations.c.external_lines_added,
                    edit_observations.c.external_lines_removed,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.EDIT_OBSERVATIONS))
        )
    if _has_rows(FactTable.REJECTED_EDITS):
        branches.append(
            select(
                rejected_edits.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("rejected_edit"),
                    rejected_edits.c.rejection_id,
                    rejected_edits.c.agent_harness,
                    rejected_edits.c.tool_name,
                    rejected_edits.c.call_ref_kind,
                    rejected_edits.c.call_ref_id,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.REJECTED_EDITS))
        )
    if _has_rows(FactTable.VENDOR_RETENTION_OBSERVATIONS):
        retention = vendor_retention_observations.c
        branches.append(
            select(
                retention.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("vendor_retention_observation"),
                    retention.retention_observation_id,
                    retention.agent_harness,
                    retention.call_ref_kind,
                    retention.call_ref_id,
                    retention.metric_kind,
                    retention.score,
                    retention.observation_delay_ms,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.VENDOR_RETENTION_OBSERVATIONS))
        )
    if _has_rows(FactTable.RETRY_LINKAGES):
        branches.append(
            select(
                retry_linkages.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("retry_linkage"),
                    retry_linkages.c.retry_linkage_id,
                    retry_linkages.c.agent_harness,
                    retry_linkages.c.file_path != "",
                    retry_linkages.c.tool_name,
                    retry_linkages.c.rejected_call_id,
                    retry_linkages.c.accepted_call_id,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.RETRY_LINKAGES))
        )
    if _has_rows(FactTable.COMPUTE_ALLOCATIONS):
        branches.append(
            select(
                compute_allocations.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("compute_allocation"),
                    compute_allocations.c.allocation_id,
                    compute_allocations.c.allocation_source,
                    compute_allocations.c.cpu_millicores,
                    compute_allocations.c.memory_bytes,
                )
                .cast(Text)
                .label("payload"),
            ).where(*_admitted(FactTable.COMPUTE_ALLOCATIONS))
        )
    if not branches:
        return []
    statement = branches[0] if len(branches) == 1 else union_all(*branches)
    # Native timestamptz keeps the driver timezone and DST fold for sorting.
    timeline: list[SessionTimelineProjection] = []
    for occurred_at, raw_json in connection.execute(statement):
        arr = json.loads(raw_json)
        kind = arr[0]
        if kind == "inference_call":
            timeline.append(
                SessionTimelineProjection(
                    event_type="inference_call",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    gateway_provider=_GATEWAY_PROVIDER_BY_VALUE[arr[2]],
                    model_provider=arr[3],
                    model=arr[4],
                    input_tokens=arr[5],
                    output_tokens=arr[6],
                    duration_ms=arr[7],
                    model_call_id=arr[8],
                )
            )
        elif kind == "developer_decision":
            timeline.append(
                SessionTimelineProjection(
                    event_type="developer_decision",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    verdict_kind=DecisionVerdictKind(arr[3]),
                    tool_name=arr[4],
                    interaction_mode=_INTERACTION_MODE_BY_VALUE[arr[5]],
                    has_file_path=arr[6],
                    call_ref_kind=arr[7],
                    call_ref_id=arr[8],
                    commit_sha=arr[9],
                )
            )
        elif kind == "edit_observation":
            timeline.append(
                SessionTimelineProjection(
                    event_type="edit_observation",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    has_file_path=True,
                    tool_name=arr[3],
                    call_ref_kind=arr[4],
                    call_ref_id=arr[5],
                    external_lines_added_present=arr[6],
                    external_lines_removed_present=arr[7],
                    external_lines_added=arr[8],
                    external_lines_removed=arr[9],
                )
            )
        elif kind == "rejected_edit":
            timeline.append(
                SessionTimelineProjection(
                    event_type="rejected_edit",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    has_file_path=True,
                    tool_name=arr[3],
                    call_ref_kind=arr[4],
                    call_ref_id=arr[5],
                )
            )
        elif kind == "vendor_retention_observation":
            timeline.append(
                SessionTimelineProjection(
                    event_type="vendor_retention_observation",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    has_file_path=True,
                    call_ref_kind=arr[3],
                    call_ref_id=arr[4],
                    metric_kind=VendorRetentionMetric(arr[5]),
                    score=arr[6],
                    observation_delay_ms=arr[7],
                )
            )
        elif kind == "retry_linkage":
            timeline.append(
                SessionTimelineProjection(
                    event_type="retry_linkage",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    has_file_path=arr[3],
                    tool_name=arr[4],
                    rejected_call_id=arr[5],
                    accepted_call_id=arr[6],
                )
            )
        else:
            timeline.append(
                SessionTimelineProjection(
                    event_type="compute_allocation",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    allocation_source=_COMPUTE_ALLOCATION_SOURCE_BY_VALUE[arr[2]],
                    cpu_millicores=arr[3],
                    memory_bytes=arr[4],
                )
            )
    return timeline


def _select_push_summary(*, include_ref: bool = False):
    return select(
        *(
            pushes.c[name]
            for name in PushSummary.__dataclass_fields__
            if include_ref or name != "ref"
        )
    )


def _push_summary(row: Mapping) -> PushSummary:
    return PushSummary(
        **{**row, "repository_provider": ForgeProvider(row["repository_provider"])}
    )


def _quarantine_revision(connection: Connection, org_id: str) -> int:
    statement = select(
        func.coalesce(func.max(fact_quarantine.c.quarantine_revision), 0)
    ).where(fact_quarantine.c.org_id == org_id)
    return int(connection.execute(statement).scalar_one())


def _encoded_bytes(name: str):
    """One Inference call column's stored length, without reading its content."""
    if f"{name}_bytes" in inference_calls.c:
        return inference_calls.c[f"{name}_bytes"]
    return func.octet_length(inference_calls.c[name])


def _json_index(index: int) -> int:
    """PostgreSQL's JSON operators take int4; no array reaches past it."""
    return min(index, 2**31 - 1)


def _fact_conditions(
    org_id: str, fact_table: FactTable, include_quarantined: bool, table=None
) -> tuple[object, ...]:
    """Tenant and Quarantine conditions on a read relation or a stored table."""
    table = _FACT_TABLES[fact_table] if table is None else table
    if include_quarantined:
        return (table.c.org_id == org_id,)
    latest_actions = (
        select(fact_quarantine.c.fact_id, fact_quarantine.c.action)
        .ext(distinct_on(fact_quarantine.c.fact_id))
        .where(
            fact_quarantine.c.org_id == org_id,
            fact_quarantine.c.fact_table == fact_table.value,
        )
        .order_by(
            fact_quarantine.c.fact_id,
            fact_quarantine.c.quarantine_revision.desc(),
        )
        .subquery()
    )
    active_quarantined = select(latest_actions.c.fact_id).where(
        latest_actions.c.action == QuarantineAction.QUARANTINE.value
    )
    return (
        table.c.org_id == org_id,
        table.c[_FACT_PRIMARY_KEYS[fact_table].name].not_in(active_quarantined),
    )


@lru_cache(maxsize=32)
def _inference_summary_statement(
    *,
    by_time: bool,
    by_through: bool,
    by_call: bool,
    by_session: bool,
    bounded: bool,
):
    """Reuse only SQL shapes. All values come from the current snapshot read."""
    calls = inference_calls.c
    statement = select(
        *(calls[name] for name in InferenceCallSummary.__dataclass_fields__)
    ).where(*_fact_conditions(bindparam("tenant"), FactTable.INFERENCE_CALLS, False))
    if by_time:
        statement = statement.where(
            calls.observed_at >= bindparam("observed_from"),
            calls.observed_at < bindparam("observed_until"),
        )
    if by_through:
        statement = statement.where(calls.captured_at <= bindparam("captured_through"))
    # The two accepted filters together can exceed 65,535 scalar binds.
    if by_call:
        key = calls.inference_call_id
        statement = statement.where(
            key == bindparam("requested_calls", type_=ARRAY(key.type)).any_()
        )
    if by_session:
        key = calls.session_id
        statement = statement.where(
            key == bindparam("requested_sessions", type_=ARRAY(key.type)).any_()
        )
    statement = statement.order_by(calls.observed_at, calls.inference_call_id)
    return statement.limit(bindparam("row_limit")) if bounded else statement


def _quarantine_revision_subquery(org_id: str):
    return (
        select(func.coalesce(func.max(fact_quarantine.c.quarantine_revision), 0))
        .where(fact_quarantine.c.org_id == org_id)
        .scalar_subquery()
    )


def _manifest_statements():
    """Prepare one call's size check and content read, without request data."""
    org_id = bindparam("tenant")
    conditions = [
        *_evidence_conditions(org_id, bindparam("requested_session")),
        inference_calls.c.inference_call_id == bindparam("requested_call"),
    ]
    columns = (*_EVIDENCE_METADATA_TEXT_COLUMNS, "input_messages", "output_messages")
    size = sum(func.coalesce(_encoded_bytes(name), 0) for name in columns)
    stats = (
        select(
            func.count(),
            func.coalesce(func.sum(size), 0),
            _quarantine_revision_subquery(org_id),
        )
        .select_from(inference_calls)
        .where(*conditions)
    )
    content = select(
        *(inference_calls.c[name] for name in (*columns, "observed_at"))
    ).where(*conditions)
    return stats, content


def _fact_table_count_branches(
    org_id: str,
    fact_tables: Sequence[FactTable],
    *,
    session_id: str | None = None,
    as_of: datetime | None = None,
) -> list:
    active_quarantined = _active_quarantined_cte(org_id, "active_quarantined")
    subqueries = []
    for fact_table in fact_tables:
        # A pre-upgrade schema has the stored table but no read relation.
        table = _STORED_TABLES[fact_table]
        pk = table.c[_FACT_PRIMARY_KEYS[fact_table].name]
        where_conds = [table.c.org_id == org_id]
        if session_id is not None:
            where_conds.append(table.c.session_id == session_id)
        if as_of is not None:
            where_conds.append(table.c.captured_at <= as_of)
        subqueries.append(
            select(
                literal(fact_table.value).label("fact_table"),
                func.count().label("total"),
                (func.count() - func.count(active_quarantined.c.fact_id)).label(
                    "visible"
                ),
            )
            .select_from(
                table.outerjoin(
                    active_quarantined,
                    and_(
                        active_quarantined.c.fact_table == fact_table.value,
                        active_quarantined.c.fact_id == pk,
                    ),
                )
            )
            .where(*where_conds)
        )
    return subqueries


def _inventory_statements():
    org_id = bindparam("tenant")
    session_id = bindparam("requested_session")
    active_q = _active_quarantined_select(org_id).subquery("ev_inv_q")
    size_expr = sum(
        func.coalesce(_encoded_bytes(name), 0)
        for name in _EVIDENCE_METADATA_TEXT_COLUMNS
    )
    stats = (
        select(
            func.count().label("total"),
            (func.count() - func.count(active_q.c.fact_id)).label("visible"),
            func.coalesce(
                func.sum(
                    case(
                        (active_q.c.fact_id.is_(None), size_expr),
                        else_=0,
                    )
                ),
                0,
            ).label("size"),
        )
        .select_from(
            inference_calls.outerjoin(
                active_q,
                and_(
                    active_q.c.fact_table == FactTable.INFERENCE_CALLS.value,
                    active_q.c.fact_id == inference_calls.c.inference_call_id,
                ),
            )
        )
        .where(
            inference_calls.c.org_id == org_id,
            inference_calls.c.session_id == session_id,
        )
        .subquery()
    )
    found_sq = _session_present(org_id, session_id, stats.c.visible)
    preflight = select(
        _quarantine_revision_subquery(org_id),
        found_sq,
        stats.c.total,
        stats.c.visible,
        stats.c.size,
    )
    metadata = select(*_evidence_metadata_columns()).where(
        *_evidence_conditions(org_id, session_id)
    )
    return preflight, metadata


_MESSAGE_PART = TypeAdapter(InferenceMessagePart)


def _evidence_part_statement():
    """Extract the selected parts in PostgreSQL and withhold them over budget.

    One visible call yields a row for each reference. An absent part is NULL.
    """
    calls = inference_calls.c
    requested = (
        func.unnest(
            bindparam("calls", type_=ARRAY(Text)),
            bindparam("sides", type_=ARRAY(Text)),
            bindparam("messages", type_=ARRAY(Integer)),
            bindparam("parts", type_=ARRAY(Integer)),
        )
        .table_valued(
            sql_column("call_id", Text),
            sql_column("side", Text),
            sql_column("message_index", Integer),
            sql_column("part_index", Integer),
            with_ordinality="position",
        )
        .render_derived(name="requested_parts")
    )

    def member(source, key, *, as_text: bool = False):
        return source.op(
            "->>" if as_text else "->", return_type=Text() if as_text else JSON()
        )(key)

    # OFFSET 0 keeps PostgreSQL from parsing the column once per projection.
    message = (
        select(
            member(
                case(
                    (requested.c.side == "input", calls.input_messages),
                    else_=calls.output_messages,
                ),
                requested.c.message_index,
            ).label("content")
        )
        .correlate(inference_calls, requested)
        .offset(0)
        .lateral("message")
    )
    extracted = (
        select(
            requested.c.position,
            calls.observed_at,
            member(message.c.content, "role", as_text=True).label("role"),
            member(message.c.content, "finish_reason", as_text=True).label(
                "finish_reason"
            ),
            member(member(message.c.content, "parts"), requested.c.part_index).label(
                "part"
            ),
        )
        .select_from(
            requested.join(
                inference_calls, calls.inference_call_id == requested.c.call_id
            ).join(message, true())
        )
        .where(
            *_evidence_conditions(bindparam("tenant"), bindparam("requested_session"))
        )
        .cte("extracted")
        .prefix_with("MATERIALIZED")
    )
    total = select(
        func.coalesce(
            func.sum(
                func.coalesce(func.octet_length(extracted.c.part.cast(Text)), 0)
                + func.coalesce(func.octet_length(extracted.c.role), 0)
                + func.coalesce(func.octet_length(extracted.c.finish_reason), 0)
            ),
            0,
        )
    ).scalar_subquery()
    size = select(total.label("total_bytes")).cte("size")
    within = size.c.total_bytes <= bindparam("byte_limit")
    return (
        select(
            extracted.c.position,
            extracted.c.observed_at,
            *(
                case((within, extracted.c[name])).label(name)
                for name in ("role", "finish_reason", "part")
            ),
            size.c.total_bytes,
        )
        .select_from(extracted.join(size, true()))
        .order_by(extracted.c.position)
    )


_EVIDENCE_PARTS = _evidence_part_statement()
_MANIFEST_STATS, _MANIFEST_CONTENT = _manifest_statements()
_INVENTORY_STATS, _INVENTORY_METADATA = _inventory_statements()
_SESSION_COUNTS = union_all(
    *_fact_table_count_branches(
        bindparam("tenant"),
        _SESSION_FACT_TABLE_ORDER,
        session_id=bindparam("requested_session"),
    )
)


def _count_org_fact_inventory(
    connection: Connection, org_id: str
) -> tuple[dict[FactTable, tuple[int, int]], int, int]:
    """Count org Fact totals/visible, sessions, and quarantine_revision in one query."""
    subqueries = _fact_table_count_branches(org_id, tuple(FactTable))
    subqueries.append(
        select(
            literal("__sessions__").label("fact_table"),
            _session_count(org_id, _SESSION_FACT_TABLE_ORDER).label("total"),
            literal(0).label("visible"),
        )
    )
    subqueries.append(
        select(
            literal("__quarantine_revision__").label("fact_table"),
            func.coalesce(func.max(fact_quarantine.c.quarantine_revision), 0).label(
                "total"
            ),
            literal(0).label("visible"),
        )
        .select_from(fact_quarantine)
        .where(fact_quarantine.c.org_id == org_id)
    )
    counts: dict[FactTable, tuple[int, int]] = {}
    session_count = 0
    revision = 0
    for row in connection.execute(union_all(*subqueries)).mappings():
        name = row["fact_table"]
        if name == "__sessions__":
            session_count = int(row["total"])
        elif name == "__quarantine_revision__":
            revision = int(row["total"])
        else:
            counts[_FACT_TABLE_BY_VALUE[name]] = (
                int(row["total"]),
                int(row["visible"]),
            )
    return counts, session_count, revision


def _count_table_totals_and_visible(
    connection: Connection,
    org_id: str,
    fact_tables: Sequence[FactTable],
    *,
    session_id: str | None = None,
    as_of: datetime | None = None,
) -> dict[FactTable, tuple[int, int]]:
    """Count total and visible rows across Fact tables in one UNION ALL query."""
    if (
        as_of is None
        and session_id is not None
        and tuple(fact_tables) == _SESSION_FACT_TABLE_ORDER
    ):
        rows = connection.execute(
            _SESSION_COUNTS, {"tenant": org_id, "requested_session": session_id}
        ).mappings()
    else:
        branches = _fact_table_count_branches(
            org_id, fact_tables, session_id=session_id, as_of=as_of
        )
        rows = connection.execute(union_all(*branches)).mappings()
    return {
        _FACT_TABLE_BY_VALUE[row["fact_table"]]: (
            int(row["total"]),
            int(row["visible"]),
        )
        for row in rows
    }


def _count_facts(
    connection: Connection,
    org_id: str,
    fact_table: FactTable,
    *,
    include_quarantined: bool,
) -> int:
    table = _STORED_TABLES[fact_table]
    conditions = _fact_conditions(org_id, fact_table, include_quarantined, table)
    statement = select(func.count()).select_from(table).where(*conditions)
    return int(connection.execute(statement).scalar_one())


def _session_count(org_id, tables):
    owned = [kind for kind in tables if kind in _SESSION_FACT_TABLES]
    if not owned:
        return literal(0)
    facts = _session_facts(org_id, tables=owned)
    return select(func.count(facts.c.session_id.distinct())).scalar_subquery()


def _count_sessions(
    connection: Connection, org_id: str, tables=_SESSION_FACT_TABLE_ORDER
) -> int:
    return int(connection.scalar(select(_session_count(org_id, tables))))


def _stored_values(fact: BaseModel) -> dict[str, object]:
    """Column values for a Fact; its schema version belongs to the wire contract."""
    return fact.model_dump(mode="python", exclude={"schema_version"})


def _instant(value: object) -> object:
    """Compare datetimes as instants. Equal local times can differ by their fold."""
    return value.astimezone(UTC) if isinstance(value, datetime) else value


def _session_insert(org_id: str, session_id: str):
    return (
        insert(sessions)
        .values(org_id=org_id, session_id=session_id)
        .on_conflict_do_nothing()
    )


type FactReader = FactStore | _FactSnapshot


@contextmanager
def one_shot_fact_store(
    database_url: str | None, *, operation: str
) -> Iterator[FactStore]:
    """Own and dispose one bounded engine for a one-shot process."""
    if not database_url:
        raise ValueError("set SEDIMENT_DATABASE_URL or pass --database-url")
    engine = None
    try:
        engine = create_postgres_engine(database_url)
        yield FactStore(engine)
    except SQLAlchemyError:
        raise database_operation_error(operation, database_url) from None
    finally:
        if engine is not None:
            engine.dispose()
