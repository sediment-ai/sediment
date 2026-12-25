# SPDX-License-Identifier: AGPL-3.0-or-later
"""Complete private PostgreSQL fact store and bounded derivation reads."""

from __future__ import annotations

import copy
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from itertools import groupby
from typing import Annotated, Literal, TypeVar

from pydantic import Field, TypeAdapter
from sqlalchemy import (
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
    values,
)
from sqlalchemy.dialects.postgresql import (
    ARRAY,
    TSTZMULTIRANGE,
    Range,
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
    EvidenceMessageSource,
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
    AwareDatetime,
    CIOutcome,
    CIProvider,
    CIResult,
    CommitSha,
    ComputeAllocation,
    ComputeAllocationSource,
    DeveloperDecision,
    EditObservation,
    FactTable,
    ForgeProvider,
    ForgeHost,
    ProviderRepositoryId,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InteractionMode,
    NonEmptyId,
    OrgId,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RepoSlug,
    RepositoryRename,
    QuarantineAction,
    QuarantineRecord,
    RejectedEdit,
    RetryLinkage,
    SessionCommitObservation,
    ToolCallPart,
)
from .postgres_engine import (
    DatabaseOperationError,
    create_postgres_engine,
    database_operation_error,
)
from .postgres_schema import (
    ci_outcomes,
    compute_allocations,
    developer_decisions,
    edit_observations,
    fact_quarantine,
    inference_call_aliases,
    inference_calls,
    pull_request_merges,
    pull_request_revisions,
    pushes,
    rejected_edits,
    retry_linkages,
    repository_renames,
    session_commit_observations,
    sessions,
)
from .redaction import RedactionReason, redact_fact

_FACT_TABLE_BY_VALUE = {member.value: member for member in FactTable}
_GATEWAY_PROVIDER_BY_VALUE = {member.value: member for member in GatewayProvider}
_AGENT_HARNESS_BY_VALUE = {member.value: member for member in AgentHarness}
_INTERACTION_MODE_BY_VALUE = {member.value: member for member in InteractionMode}
_COMPUTE_ALLOCATION_SOURCE_BY_VALUE = {
    member.value: member for member in ComputeAllocationSource
}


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
    FactTable.SESSION_COMMIT_OBSERVATIONS: session_commit_observations,
    FactTable.CI_OUTCOMES: ci_outcomes,
    FactTable.PUSHES: pushes,
    FactTable.PULL_REQUEST_MERGES: pull_request_merges,
    FactTable.PULL_REQUEST_REVISIONS: pull_request_revisions,
    FactTable.REPOSITORY_RENAMES: repository_renames,
    FactTable.COMPUTE_ALLOCATIONS: compute_allocations,
}

REPOSITORY_IDENTITY_LIMIT = 50_000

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
    repo: RepoSlug
    repository_provider: ForgeProvider
    repository_host: ForgeHost
    repository_id: ProviderRepositoryId
    captured_at: AwareDatetime
    source_push_id: NonEmptyId | None = None


RepositorySourceReadKey = tuple[FactTable, NonEmptyId, Literal["repo", "head_repo"]]
_REPOSITORY_SOURCE_KEY = TypeAdapter(RepositorySourceReadKey)
_REPOSITORY_SOURCE_ROLES = (
    (FactTable.PUSHES, "repo"),
    (FactTable.CI_OUTCOMES, "repo"),
    (FactTable.SESSION_COMMIT_OBSERVATIONS, "repo"),
    (FactTable.PULL_REQUEST_MERGES, "repo"),
    (FactTable.PULL_REQUEST_MERGES, "head_repo"),
    (FactTable.PULL_REQUEST_REVISIONS, "repo"),
    (FactTable.PULL_REQUEST_REVISIONS, "head_repo"),
)


_REPOSITORY_COMPONENTS = ("repository_provider", "repository_host", "repository_id")


_REPO_FACT_CONFLICT_FIELDS: dict[type, tuple[str, ...]] = {
    Push: ("provider", "ref", "before_sha", "after_sha"),
    SessionCommitObservation: ("commit_sha", "session_id"),
    CIOutcome: (
        "provider",
        "run_id",
        "run_attempt",
        "commit_sha",
        "workflow_id",
        "workflow_path",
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
    SessionCommitObservation: ("commit_sha", "session_id"),
    PullRequestMerge: ("pr_number",),
    PullRequestRevision: ("pr_number", "head_sha", "base_sha"),
}


def _repository_natural_conditions(table: Table, fact: object) -> list[object]:
    conditions: list[object] = [table.c.org_id == fact.org_id]
    if isinstance(fact, RepositoryRename):
        cols = (
            ("rename_id",)
            if fact.source_event_id is None
            else ("repository_provider", "repository_host", "source_event_id")
        )
        return [*conditions, *(table.c[c] == getattr(fact, c) for c in cols)]
    components = (
        _REPOSITORY_COMPONENTS[:2]
        if isinstance(fact, CIOutcome)
        else _REPOSITORY_COMPONENTS
    )
    conditions.extend(table.c[c] == getattr(fact, c) for c in components)
    if isinstance(fact, CIOutcome):
        conditions.extend(
            (
                table.c.provider == fact.provider,
                table.c.run_id == fact.run_id,
                func.coalesce(table.c.run_attempt, 0) == (fact.run_attempt or 0),
            )
        )
    else:
        conditions.extend(
            table.c[c] == getattr(fact, c)
            for c in _REPO_FACT_NATURAL_COLS.get(type(fact), ())
        )
    return conditions


def _repository_receipt(
    connection: Connection,
    fact: object,
    table: Table,
    primary_key: str,
    values: dict[str, object],
) -> RepositoryFactReceipt:
    stored = (
        connection.execute(
            insert(table)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(table.c[primary_key])
        ).scalar_one_or_none()
        is not None
    )
    if stored:
        return RepositoryFactReceipt(getattr(fact, primary_key), True, fact)
    rows = (
        connection.execute(
            select(table).where(
                or_(
                    table.c[primary_key] == getattr(fact, primary_key),
                    and_(*_repository_natural_conditions(table, fact)),
                )
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != 1:
        raise RepositoryIdentityConflict(
            "repository Fact identity conflicts with retained evidence"
        )
    row_values = dict(rows[0])
    if "raw" in row_values:
        row_values["raw"] = json.loads(row_values["raw"])
    retained = type(fact).model_validate(row_values)
    fields = [
        "org_id",
        *_REPOSITORY_COMPONENTS,
        *_REPO_FACT_CONFLICT_FIELDS.get(type(fact), ()),
    ]
    if any(getattr(fact, name) != getattr(retained, name) for name in fields):
        raise RepositoryIdentityConflict(
            "repository Fact identity conflicts with retained evidence"
        )
    return RepositoryFactReceipt(getattr(retained, primary_key), False, retained)


# Two bound values per composite key leave headroom below PostgreSQL's 65,535
# bind-parameter ceiling for tenancy and time-bound predicates.
COMPOSITE_FILTER_KEY_LIMIT = 30_000
# Identified composite filters bind four values per key, with headroom for
# tenant, capture bounds, and optional filters under PostgreSQL's 65,535 cap.
REPOSITORY_FILTER_KEY_LIMIT = 15_000
RepositoryReadKey = tuple[ForgeProvider, ForgeHost, ProviderRepositoryId]
RepositoryCommitReadKey = tuple[RepositoryReadKey, CommitSha]
RepositoryPRReadKey = tuple[
    RepositoryReadKey, Annotated[int, Field(ge=1, le=2**63 - 1, strict=True)]
]
_COMMIT_SHA = TypeAdapter(CommitSha)
_REPOSITORY_READ_KEY = TypeAdapter(RepositoryReadKey)
_REPOSITORY_COMMIT_READ_KEY = TypeAdapter(RepositoryCommitReadKey)
_REPOSITORY_PR_READ_KEY = TypeAdapter(RepositoryPRReadKey)


class RepositoryReadAmbiguous(ValueError):
    """A read selector identifies more than one retained repository namespace."""


def _report_repositories(columns, keys):
    """Bind parallel arrays so large witness sets stay below the parameter ceiling."""
    if not keys:
        return false()
    rows = [_REPOSITORY_READ_KEY.validate_python(key) for key in sorted(keys)]
    return tuple_(*columns).in_(
        select(
            *(
                func.unnest(literal(list(values), type_=ARRAY(column.type)))
                for column, values in zip(columns, zip(*rows, strict=True), strict=True)
            )
        )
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


def check_repository_filter_size(count: int) -> None:
    """Apply the same key budget to SQL filters and in-memory report joins."""
    if count > REPOSITORY_FILTER_KEY_LIMIT:
        raise OperationalReportLimitExceeded(
            f"Repository filter exceeds {REPOSITORY_FILTER_KEY_LIMIT} keys"
        )


def _repository_composite_condition(
    table, value_column, *, qualified_keys, pr: bool = False, extra_bindings: int = 0
):
    """One SQL owner for canonical repository composite filters."""
    if qualified_keys is None:
        return None
    check_repository_filter_size(len(qualified_keys))
    rows: set[tuple[object, ...]] = set()
    adapter = _REPOSITORY_PR_READ_KEY if pr else _REPOSITORY_COMMIT_READ_KEY
    for raw in qualified_keys:
        try:
            key, value = adapter.validate_python(raw)
        except (ValueError, TypeError):
            raise ValueError("invalid qualified repository filter") from None
        rows.add((*key, value))
    if 4 * len(rows) + extra_bindings > 60_000:
        raise OperationalReportLimitExceeded(
            "Repository filter exceeds parameter bound"
        )
    if not rows:
        return false()
    return _repository_membership(
        (
            table.c.repository_provider,
            table.c.repository_host,
            table.c.repository_id,
            value_column,
        ),
        sorted(rows),
    )


def _repository_membership(columns, rows):
    if not rows:
        return false()
    # A tuple-IN literal list expands into an OR expression tree in PostgreSQL.
    # VALUES stays a relation, so accepted populations don't exhaust stack depth.
    population = values(
        *(sql_column(f"key_{index}", item.type) for index, item in enumerate(columns)),
        name="repository_filter",
    ).data(rows)
    return tuple_(*columns).in_(population.select())


class OperationalReportLimitExceeded(ValueError):
    """A bounded operational read exceeded its fixed evidence limit."""


def _require_head_revision(engine: Engine, operation: str) -> None:
    """Refuse a descriptive-text write into a database below the schema head.

    ``_SerializedText.process_bind_param`` already ``json.dumps(...,
    ensure_ascii=True)``-encodes descriptive strings on the write path, and
    the ``0009_descriptive_text_encoding`` migration applies the same
    encoding to every existing row. A write that lands in a pre-0009
    database is encoded once at insert and again at migration, corrupting
    the logical value when it is read back. The API lifespan gate
    (``apps/api/sediment_api/main.py``) prevents this on the ingest path;
    this gate closes the same window for the CLI one-shot write verbs that
    share no such check. Read-only verbs keep working against a behind
    database so a staged rollout can still compare counts (ADR 0015).
    """
    from .postgres_migrations import RevisionState, inspect_engine_revision

    if inspect_engine_revision(engine).state is not RevisionState.AT_HEAD:
        raise DatabaseOperationError(
            f"{operation} requires the database schema at head; "
            "run `sediment db upgrade`"
        )


_SESSION_FACT_TABLE_ORDER = (
    FactTable.INFERENCE_CALLS,
    FactTable.DEVELOPER_DECISIONS,
    FactTable.EDIT_OBSERVATIONS,
    FactTable.REJECTED_EDITS,
    FactTable.RETRY_LINKAGES,
    FactTable.COMPUTE_ALLOCATIONS,
)
_SESSION_FACT_TABLES = frozenset(_SESSION_FACT_TABLE_ORDER)
_FACT_PRIMARY_KEYS = {
    FactTable.REPOSITORY_RENAMES: repository_renames.c.rename_id,
    FactTable.INFERENCE_CALLS: inference_calls.c.inference_call_id,
    FactTable.DEVELOPER_DECISIONS: developer_decisions.c.decision_id,
    FactTable.EDIT_OBSERVATIONS: edit_observations.c.observation_id,
    FactTable.REJECTED_EDITS: rejected_edits.c.rejection_id,
    FactTable.RETRY_LINKAGES: retry_linkages.c.retry_linkage_id,
    FactTable.SESSION_COMMIT_OBSERVATIONS: session_commit_observations.c.observation_id,
    FactTable.CI_OUTCOMES: ci_outcomes.c.outcome_id,
    FactTable.PUSHES: pushes.c.push_id,
    FactTable.PULL_REQUEST_MERGES: pull_request_merges.c.merge_id,
    FactTable.PULL_REQUEST_REVISIONS: pull_request_revisions.c.revision_id,
    FactTable.COMPUTE_ALLOCATIONS: compute_allocations.c.allocation_id,
}
_DECISION_RETURN_COLUMNS = tuple(
    column for column in developer_decisions.c if column.name != "raw"
)

logger = logging.getLogger(__name__)


def _log_redaction(
    table: FactTable,
    fact_id: str,
    counts: Mapping[RedactionReason, int],
    stored: bool,
) -> None:
    if not counts:
        return
    summary = ",".join(
        f"{reason.value}:{counts[reason]}"
        for reason in RedactionReason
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
    """One immutable Session row read from PostgreSQL."""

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


@dataclass(frozen=True)
class ReportInferenceCall(InferenceCallSummary):
    """Report evidence without request histories or raw capture payloads."""

    output_messages: list[InferenceMessage]


@dataclass(frozen=True)
class InferenceCallIdentity:
    """Call identity and distinct provider/tool aliases, without message bodies."""

    inference_call_id: NonEmptyId
    org_id: OrgId
    session_id: NonEmptyId
    observed_at: AwareDatetime
    call_ids: tuple[NonEmptyId, ...]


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
    occurred_at: datetime
    gateway_provider: GatewayProvider | None = None
    model_provider: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int | None = None
    model_call_id: str | None = None
    agent_harness: AgentHarness | None = None
    accepted: bool | None = None
    explicit: bool | None = None
    interaction_mode: InteractionMode | None = None
    has_file_path: bool | None = None
    call_id: str | None = None
    commit_sha: str | None = None
    external_lines_added_present: bool | None = None
    external_lines_removed_present: bool | None = None
    external_lines_added: int | None = None
    external_lines_removed: int | None = None
    tool_name: str | None = None
    rejected_call_id: str | None = None
    accepted_call_id: str | None = None
    allocation_source: ComputeAllocationSource | None = None
    cpu_millicores: int | None = None
    memory_bytes: int | None = None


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
    repo: RepoSlug
    before_sha: CommitSha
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
class CompatibilityDecisionEvidence:
    """Decision join fields for one disposable compatibility Session."""

    agent_harness: AgentHarness
    accepted: bool
    explicit: bool
    interaction_mode: InteractionMode
    call_id: NonEmptyId | None


@dataclass(frozen=True)
class CompatibilityEditEvidence:
    """Edit-observation join fields for one disposable compatibility Session."""

    agent_harness: AgentHarness
    call_id: NonEmptyId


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
                "requested_calls": [inference_call_id],
            }
            stats, content = _evidence_statements(
                ("input_messages", "output_messages"), manifest=True
            )
            count, size, revision = snapshot._connection.execute(stats, params).one()
            if not count:
                raise EvidenceReadError("evidence_unavailable")
            _check_evidence_bytes(int(size))
            row = snapshot._connection.execute(content, params).mappings().one()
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
            selected: dict[str, set[str]] = {}
            for reference in references:
                selected.setdefault(reference.inference_call_id, set()).add(
                    reference.side
                )
            groups: dict[tuple[str, ...], set[str]] = {}
            for identifier, sides in selected.items():
                groups.setdefault(tuple(sorted(sides)), set()).add(identifier)
            statements = []
            total_bytes = 0
            revision: int | None = None
            for sides, identifiers in sorted(groups.items()):
                params = {
                    "tenant": org_id,
                    "requested_session": session_id,
                    "requested_calls": sorted(identifiers),
                }
                stats, content = _evidence_statements(
                    tuple(f"{side}_messages" for side in sides), manifest=False
                )
                _, size, revision = snapshot._connection.execute(stats, params).one()
                total_bytes += int(size)
                statements.append((sides, content, params))
            # Preflight every selected source before transferring any source column.
            _check_evidence_bytes(total_bytes)
            sources = {}
            for sides, statement, params in statements:
                for row in snapshot._connection.execute(statement, params).mappings():
                    for side in sides:
                        sources[(row["inference_call_id"], side)] = (
                            EvidenceMessageSource(
                                row["observed_at"],
                                tuple(_messages(row[f"{side}_messages"])),
                            )
                        )
            resolved_revision = (
                snapshot.quarantine_revision(org_id) if revision is None else revision
            )
            return project_evidence_read(
                session_id, resolved_revision, references, sources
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
            limit = REPOSITORY_IDENTITY_LIMIT if limit is None else limit
            _repository_read_bounds(captured_through, limit)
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

    def read_repository_identities(
        self,
        org_id: str,
        *,
        captured_through: datetime,
        limit: int = REPOSITORY_IDENTITY_LIMIT,
    ):
        with self._snap() as snapshot:
            if captured_through is None:
                raise ValueError("repository identities require a capture boundary")
            _repository_read_bounds(captured_through, limit)
            result = []
            for fact_table, role in _REPOSITORY_SOURCE_ROLES:
                table = _FACT_TABLES[fact_table]
                rows = snapshot._connection.execute(
                    select(*_repository_projection_columns(fact_table, role))
                    .where(
                        *_fact_conditions(org_id, fact_table, False),
                        table.c.captured_at <= captured_through,
                    )
                    .order_by(table.c.captured_at, _FACT_PRIMARY_KEYS[fact_table])
                    .limit(limit + 1 - len(result))
                ).mappings()
                for row in rows:
                    result.append(_repository_evidence(row, fact_table, role))
                    if len(result) > limit:
                        raise OperationalReportLimitExceeded(
                            f"Repository identity population exceeds {limit}"
                        )
            return sorted(
                result,
                key=lambda item: (
                    item.captured_at.astimezone(UTC),
                    item.source_table,
                    item.source_fact_id,
                    item.role,
                ),
            )

    def read_repository_context_witnesses(
        self,
        org_id: OrgId,
        *,
        captured_through: datetime,
        source_keys: set[RepositorySourceReadKey],
        repositories: set[RepositoryReadKey] | None = None,
        slugs: set[str] | None = None,
        limit: int = REPOSITORY_IDENTITY_LIMIT,
    ) -> tuple[list[RepositoryIdentityEvidence], list[RepositoryRename]]:
        with self._snap() as snapshot:
            """Compact scalar states; the pure resolver still interprets every witness.

            Stored primary/delivery uniqueness rules out contradictory source copies.
            Distinct observation states include source availability and raw source
            identity/name, so invalid sources cannot conceal successful name witnesses.
            This population proves names and claims, not complete source counts.
            """
            org_id = _EVIDENCE_ORG.validate_python(org_id)
            if captured_through is None:
                raise ValueError("repository witnesses require a capture boundary")
            _repository_read_bounds(captured_through, limit)
            # Queries separate table/role branches, binding only one ID per key. The
            # existing 50,000-source ceiling leaves room below 65,535 parameters.
            if len(source_keys) > REPOSITORY_IDENTITY_LIMIT:
                raise OperationalReportLimitExceeded(
                    f"Repository source filter exceeds {REPOSITORY_IDENTITY_LIMIT} keys"
                )
            requested = {}
            for value in source_keys:
                fact_table, fact_id, role = _REPOSITORY_SOURCE_KEY.validate_python(
                    value
                )
                if (fact_table, role) not in _REPOSITORY_SOURCE_ROLES:
                    raise ValueError("invalid repository source role")
                requested.setdefault((fact_table, role), set()).add(fact_id)

            sources = {}

            def retain(row, fact_table, role):
                item = _repository_evidence(row, fact_table, role)
                sources[(fact_table, item.source_fact_id, role)] = item
                if len(sources) > limit:
                    raise OperationalReportLimitExceeded(
                        f"Repository identity witness population exceeds {limit}"
                    )

            def selected(components, *labels):
                if repositories is None:
                    return true()
                return or_(
                    _report_repositories(components, repositories),
                    *(
                        column
                        == func.any(literal(sorted(slugs), type_=ARRAY(column.type)))
                        for column in labels
                        if slugs
                    ),
                )

            repo_rows = (
                [
                    _REPOSITORY_READ_KEY.validate_python(key)
                    for key in sorted(repositories)
                ]
                if repositories is not None
                else None
            )
            has_repos = bool(repo_rows)
            sorted_slugs = sorted(slugs) if slugs else []
            has_slugs = bool(sorted_slugs)
            requested_roles = tuple(sorted(requested))
            statement = _witness_union_statement(
                filtered=repositories is not None,
                has_repos=has_repos,
                has_slugs=has_slugs,
                requested_roles=requested_roles,
            )
            params: dict[str, object] = {
                "tenant": org_id,
                "captured_through": captured_through,
                "limit_plus_one": limit + 1,
            }
            if has_repos and repo_rows is not None:
                providers, hosts, repo_ids = zip(*repo_rows, strict=True)
                params["repo_providers"] = list(providers)
                params["repo_hosts"] = list(hosts)
                params["repo_ids"] = list(repo_ids)
            if has_slugs:
                params["slugs"] = sorted_slugs
            for idx, role_key in enumerate(requested_roles):
                params[f"req_ids_{idx}"] = sorted(requested[role_key])

            for row in snapshot._connection.execute(statement, params).mappings():
                fact_table = _FACT_TABLE_BY_VALUE[row["source_table"]]
                role = row["role"]
                payload = {
                    "org_id": row["org_id"],
                    "source_fact_id": row["source_fact_id"],
                    "repo": row["repo"],
                    "captured_at": row["captured_at"],
                    "repository_provider": row["repository_provider"],
                    "repository_host": row["repository_host"],
                    "repository_id": row["repository_id"],
                }
                if fact_table is FactTable.SESSION_COMMIT_OBSERVATIONS:
                    payload["source_push_id"] = row["source_push_id"]
                retain(payload, fact_table, role)
                if (
                    fact_table is FactTable.SESSION_COMMIT_OBSERVATIONS
                    and row["anchor_source_fact_id"] is not None
                ):
                    retain(
                        {
                            "org_id": row["anchor_org_id"],
                            "source_fact_id": row["anchor_source_fact_id"],
                            "repo": row["anchor_repo"],
                            "captured_at": row["anchor_captured_at"],
                            "repository_provider": row["anchor_repository_provider"],
                            "repository_host": row["anchor_repository_host"],
                            "repository_id": row["anchor_repository_id"],
                        },
                        FactTable.PUSHES,
                        "repo",
                    )

            rename_state = [
                repository_renames.c[field]
                for field in (*_REPOSITORY_COMPONENTS, "old_repo", "new_repo")
            ]
            rename_rows = _bounded_fact_rows(
                snapshot._connection,
                select(repository_renames)
                .ext(distinct_on(*rename_state))
                .where(
                    *_fact_conditions(org_id, FactTable.REPOSITORY_RENAMES, False),
                    repository_renames.c.captured_at <= captured_through,
                )
                .where(selected(rename_state[:3], *rename_state[3:]))
                .order_by(*rename_state, repository_renames.c.rename_id),
                limit,
                "Repository rename witness",
            )
            return (
                sorted(
                    sources.values(),
                    key=lambda item: (
                        item.captured_at.astimezone(UTC),
                        item.source_table,
                        item.source_fact_id,
                        item.role,
                    ),
                ),
                sorted(
                    (RepositoryRename.model_validate(row) for row in rename_rows),
                    key=lambda item: (item.captured_at.astimezone(UTC), item.rename_id),
                ),
            )

    def read_inference_calls(
        self,
        org_id: str,
        since: timedelta | None = None,
        include_quarantined: bool = False,
        *,
        include_raw: bool = True,
        inference_call_ids: set[str] | None = None,
    ) -> list[InferenceCall]:
        with self._snap() as snapshot:
            return _read_inference_calls(
                snapshot._connection,
                org_id,
                include_quarantined,
                include_raw=include_raw,
                inference_call_ids=inference_call_ids,
                observed_after=(
                    datetime.now(UTC) - since if since is not None else None
                ),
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
        """Stream one acceptance flag per remaining Session with visible decisions."""
        _require_aware(captured_through, "captured_through must be timezone-aware")
        session = developer_decisions.c.session_id
        statement = (
            select(session, func.bool_or(developer_decisions.c.accepted))
            .where(
                *_fact_conditions(org_id, FactTable.DEVELOPER_DECISIONS, False),
                developer_decisions.c.captured_at <= captured_through,
            )
            .group_by(session)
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
        call_ids: set[str] | None = None,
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
                call_ids=call_ids,
                limit=limit,
            )

    def read_edit_observations(
        self,
        org_id: str,
        *,
        include_raw: bool = True,
        captured_through: datetime | None = None,
        session_ids: set[str] | None = None,
        call_ids: set[str] | None = None,
        limit: int | None = None,
        include_quarantined: bool = False,
    ) -> list[EditObservation]:
        with self._conn() as connection:
            _validate_bounded_fact_read(captured_through, limit, "Edit observation")
            if any(
                values is not None and not values for values in (session_ids, call_ids)
            ):
                return []
            conditions = []
            if captured_through is not None:
                conditions.append(edit_observations.c.captured_at <= captured_through)
            if session_ids is not None:
                conditions.append(
                    edit_observations.c.session_id.in_(sorted(session_ids))
                )
            if call_ids is not None:
                conditions.append(edit_observations.c.call_id.in_(sorted(call_ids)))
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
                json_fields=("applied_text", "observed_file_text", "raw"),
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
                json_fields=("proposed", "raw"),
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
                json_fields=("raw",),
            )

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
                func.coalesce(ci_outcomes.c.run_attempt, 0)
                == (run_attempt if run_attempt is not None else 0),
            ]
            if repository_key is not None:
                conditions.append(
                    _repository_selector_condition(ci_outcomes, repository_key)
                )
            if captured_through is not None:
                conditions.append(ci_outcomes.c.captured_at <= captured_through)
            rows = (
                connection.execute(
                    select(*_columns_except(ci_outcomes, "raw"))
                    .where(*conditions)
                    .limit(2)
                )
                .mappings()
                .all()
            )
            if len(rows) > 1:
                raise RepositoryReadAmbiguous("repository_selector_ambiguous")
            return CIOutcome.model_validate(rows[0]) if rows else None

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
                conditions.append(ci_outcomes.c.pr_number == pr_number)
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
            repository_condition = _repository_composite_condition(
                pushes,
                pushes.c.after_sha,
                qualified_keys=repository_commits,
            )
            conditions = []
            if repository_condition is not None:
                conditions.append(repository_condition)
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
            repository_condition = _repository_composite_condition(
                session_commit_observations,
                session_commit_observations.c.commit_sha,
                qualified_keys=repository_commits,
                pr=False,
                extra_bindings=len(session_ids or ()) + (commit_sha is not None),
            )
            conditions = []
            if as_of is not None:
                conditions.append(session_commit_observations.c.captured_at <= as_of)
            if commit_sha is not None:
                conditions.append(
                    session_commit_observations.c.commit_sha
                    == _COMMIT_SHA.validate_python(commit_sha)
                )
            if repository_condition is not None:
                conditions.append(repository_condition)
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

    def read_session_dossier(
        self, org_id: str, session_id: str, *, limit: int = 500
    ) -> SessionDossierProjection | None:
        with self._snap() as snapshot:
            if not 1 <= limit <= 1000:
                raise ValueError("Session dossier limit must be between 1 and 1000")
            session = (
                snapshot._connection.execute(
                    select(
                        sessions.c.session_id,
                        sessions.c.first_observed_at,
                        sessions.c.last_observed_at,
                    ).where(
                        sessions.c.org_id == org_id,
                        sessions.c.session_id == session_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if session is None:
                return None
            coverage = _session_dossier_coverage(
                snapshot._connection, org_id, session_id
            )
            visible = sum(row.visible for row in coverage.values())
            if visible > limit:
                raise ValueError("Session exceeds the dossier limit")
            timeline = (
                _session_dossier_timeline(
                    snapshot._connection, org_id, session_id, coverage
                )
                if visible > 0
                else []
            )
            return SessionDossierProjection(
                **session,
                coverage=coverage,
                timeline=tuple(
                    sorted(
                        timeline,
                        key=lambda row: (row.occurred_at, row.event_type, row.fact_id),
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
            push_condition = _repository_composite_condition(
                pushes,
                pushes.c.after_sha,
                qualified_keys=repository_commits,
            )
            ci_condition = _repository_composite_condition(
                ci_outcomes,
                ci_outcomes.c.commit_sha,
                qualified_keys=repository_commits,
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
            repository_condition = _repository_composite_condition(
                pull_request_merges,
                pull_request_merges.c.pr_number,
                qualified_keys=repository_prs,
                pr=True,
                extra_bindings=0,
            )
            conditions = []
            if repositories is not None:
                check_repository_filter_size(len(repositories))
                conditions.append(
                    _repository_membership(
                        tuple(
                            pull_request_merges.c[name]
                            for name in _REPOSITORY_COMPONENTS
                        ),
                        sorted(
                            _REPOSITORY_READ_KEY.validate_python(key)
                            for key in repositories
                        ),
                    )
                )
            if captured_through is not None:
                conditions.append(pull_request_merges.c.captured_at <= captured_through)
            if merged_through is not None:
                conditions.append(pull_request_merges.c.merged_at <= merged_through)
            if repository_condition is not None:
                conditions.append(repository_condition)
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
            repository_condition = _repository_composite_condition(
                pull_request_revisions,
                pull_request_revisions.c.pr_number,
                qualified_keys=repository_prs,
                pr=True,
                extra_bindings=0,
            )
            conditions = []
            if captured_through is not None:
                conditions.append(
                    pull_request_revisions.c.captured_at <= captured_through
                )
            if repository_condition is not None:
                conditions.append(repository_condition)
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
        latest = []
        for kind in sorted(
            {
                FactTable.INFERENCE_CALLS,
                FactTable.DEVELOPER_DECISIONS,
                FactTable.EDIT_OBSERVATIONS,
                FactTable.REPOSITORY_RENAMES,
                *(kind for kind, _ in _REPOSITORY_SOURCE_ROLES),
            }
        ):
            table = _FACT_TABLES[kind]
            timestamp = (
                table.c.observed_at
                if kind == FactTable.INFERENCE_CALLS
                else table.c.captured_at
            )
            latest.append(
                select(timestamp)
                .where(*_fact_conditions(org_id, kind, False))
                .order_by(timestamp.desc())
                .limit(1)
                .scalar_subquery()
            )
        with self._conn() as connection:
            return connection.scalar(select(func.greatest(*latest)))

    def repository_context_boundary(
        self,
        org_id: str,
        *,
        as_of: datetime | None = None,
        ci_repository: RepositoryReadKey | None = None,
        limit: int = REPOSITORY_IDENTITY_LIMIT,
    ) -> tuple[datetime, bool]:
        """Check both context limits and return ``(boundary, has_named_ci_fact)``."""
        through = as_of or datetime.max.replace(tzinfo=UTC)
        _repository_read_bounds(through, limit)
        provider, host, identifier = (
            _REPOSITORY_READ_KEY.validate_python(ci_repository)
            if ci_repository is not None
            else (None, None, None)
        )
        with self._conn() as connection:
            sources, renames, latest, named = connection.execute(
                _CI_CONTEXT_SUMMARY,
                dict(
                    tenant=org_id,
                    through=through,
                    ceiling=limit + 1,
                    requested_provider=provider,
                    requested_host=host,
                    requested_id=identifier,
                ),
            ).one()
        if sources > limit or renames > limit:
            raise OperationalReportLimitExceeded(
                "repository evidence population exceeds limit"
            )
        boundary = (as_of or latest or datetime.min.replace(tzinfo=UTC)).astimezone(UTC)
        return boundary, bool(named)

    def repository_context_as_of(
        self,
        org_id: str,
        *,
        as_of: datetime | None = None,
        ci_repository: RepositoryReadKey | None = None,
        limit: int = REPOSITORY_IDENTITY_LIMIT,
    ) -> datetime | None:
        """Check both context limits and return the authoritative read boundary.

        For an exact ID, return None unless a visible named CI Fact proves it.
        Other Facts may still declare that identity, requiring full resolution.
        """
        boundary, named = self.repository_context_boundary(
            org_id, as_of=as_of, ci_repository=ci_repository, limit=limit
        )
        if ci_repository is not None and not named:
            return None
        return boundary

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
                limit=REPOSITORY_IDENTITY_LIMIT,
                label="Push",
            )

    def read_training_ci(
        self, org_id: str, commits: set[RepositoryCommitReadKey]
    ) -> list[CIOutcome]:
        """Include conflicting attempts even when they name another commit or repository."""
        if not commits:
            return []
        c = ci_outcomes.c
        match = _repository_composite_condition(
            ci_outcomes, c.commit_sha, qualified_keys=commits
        )
        run_key = (c.provider, c.repository_provider, c.repository_host, c.run_id)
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
                limit=REPOSITORY_IDENTITY_LIMIT,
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
        observed_through: datetime | None = None,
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
            if observed_through is not None:
                _require_aware(
                    observed_through, "observed_through must be timezone-aware"
                )
                params["observed_through"] = observed_through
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
                by_through=observed_through is not None,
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
        self, org_id: str, *, call_ids: set[str], observed_through: datetime
    ) -> list[InferenceCallIdentity]:
        """Read at most two visible owners per requested alias in this snapshot.

        Two owners prove ambiguity; these partial aliases must never replace the
        complete identity population required by a self-contained bundle.
        """
        with self._snap() as snapshot:
            org_id = _EVIDENCE_ORG.validate_python(org_id)
            identifiers = _validated_identity_filter(call_ids)
            if observed_through.utcoffset() is None:
                raise ValueError("observed_through must be timezone-aware")
            observed_through = observed_through.astimezone(UTC)
            if not identifiers:
                return []
            column = inference_call_aliases.c.call_id
            requested = (
                func.unnest(literal(identifiers, type_=ARRAY(column.type)))
                .table_valued(sql_column("call_id", column.type))
                .render_derived(name="requested_aliases")
            )
            owners = (
                select(
                    inference_calls.c.inference_call_id,
                    inference_calls.c.org_id,
                    inference_calls.c.session_id,
                    inference_calls.c.observed_at,
                )
                .select_from(inference_call_aliases.join(inference_calls))
                .where(
                    array(
                        [
                            inference_call_aliases.c.org_id,
                            inference_call_aliases.c.call_id,
                        ]
                    )
                    == array([org_id, requested.c.call_id]).cast(
                        ARRAY(inference_call_aliases.c.call_id.type)
                    ),
                    *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
                    inference_calls.c.observed_at <= observed_through,
                )
                .distinct()
                .order_by(inference_calls.c.inference_call_id)
                .limit(2)
                .correlate(requested)
                .lateral("alias_owners")
            )
            statement = select(*owners.c, requested.c.call_id).select_from(
                requested.join(owners, true())
            )
            identities = {}
            aliases = {}
            for row in snapshot._connection.execute(statement).mappings():
                fact_id = row["inference_call_id"]
                identities[fact_id] = {col.name: row[col.name] for col in owners.c}
                aliases.setdefault(fact_id, set()).add(row["call_id"])
            return sorted(
                (
                    InferenceCallIdentity(
                        **row, call_ids=tuple(sorted(aliases[fact_id]))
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
        observed_through: datetime,
        limit: int,
        inference_call_ids: set[str] | None = None,
    ) -> list[InferenceCallIdentity]:
        """Read all aliases for selected visible Facts, including alias-free calls."""
        with self._snap() as snapshot:
            if type(limit) is not int or limit <= 0:
                raise ValueError("Inference call identity limit must be positive")
            _require_aware(observed_through, "observed_through must be timezone-aware")
            conditions = _inference_content_conditions(
                org_id,
                inference_call_ids=inference_call_ids,
                observed_through=observed_through,
            )
            population = (
                select(
                    inference_calls.c.inference_call_id,
                    inference_calls.c.org_id,
                    inference_calls.c.session_id,
                    inference_calls.c.observed_at,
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
                        func.sum(func.octet_length(aliases.call_id) + 4), 0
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

            # Both capture and migration assign ordinals in Python lexical order.
            statement = (
                select(population, aliases.call_id)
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
                        tuple(row.call_id for row in group if row.call_id is not None),
                    )
                    for identity, group in groupby(rows, key=lambda row: row[:4])
                ]

    def read_attribution_candidates(
        self,
        org_id: str,
        *,
        observed_between: tuple[datetime, datetime],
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
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError("Attribution candidate limit must be positive")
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
                *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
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
        observed_through: datetime | None = None,
        limit: int | None = None,
    ) -> list[ReportInferenceCall]:
        """Read report evidence without retaining decoded output in the snapshot."""
        with self._snap() as snapshot:
            if limit is None:
                limit = INFERENCE_REPORT_ROW_LIMIT
            _validate_bounded_fact_read(
                observed_through, limit, "Inference call report"
            )
            if inference_call_ids is not None and not inference_call_ids:
                return []
            conditions = _inference_content_conditions(
                org_id,
                inference_call_ids=inference_call_ids,
                observed_through=observed_through,
            )
            return _read_report_calls(
                snapshot._connection, conditions, limit, "Inference call report cohort"
            )

    def read_session_inference_calls(
        self,
        org_id: str,
        session_id: str,
        *,
        observed_through: datetime | None = None,
    ) -> list[InferenceCall]:
        """Read every visible call in one Session, without a cohort lower bound.

        Encoded input/output size is checked before any content is transferred.
        The snapshot retains no decoded content after the caller releases it.
        """
        with self._snap() as snapshot:
            _validate_bounded_fact_read(
                observed_through, None, "Inference call Session"
            )
            statement = (
                select(*_columns_except(inference_calls, "raw", "call_alias_count"))
                .where(
                    *_inference_content_conditions(
                        org_id, observed_through=observed_through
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
                select(inference_calls)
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
        """Use output parts when a provider ID could also name a tool."""
        calls = inference_calls.c
        aliases = inference_call_aliases.c
        # ADR 0023 stores a shared provider/tool ID once. Only calls with
        # no provider ID have an unambiguous tool-only alias population.
        tool_ids = (
            select(func.array_agg(aliases.call_id))
            .where(
                aliases.org_id == calls.org_id,
                aliases.inference_call_id == calls.inference_call_id,
            )
            .scalar_subquery()
        )
        statement = (
            select(
                case((calls.model_call_id.is_(None), tool_ids)),
                case((calls.model_call_id.is_not(None), calls.output_messages)),
            )
            .where(
                *_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False),
                calls.session_id == session_id,
            )
            .order_by(calls.observed_at, calls.inference_call_id)
            .limit(limit + 1)
        )
        result = []
        with (
            self._conn() as connection,
            connection.execute(statement.execution_options(yield_per=8)) as rows,
        ):
            for identifiers, output in rows:
                if len(result) == limit:
                    raise ValueError("Session exceeds the compatibility limit")
                if output is not None:
                    identifiers = {
                        part.id
                        for message in _messages(output)
                        for part in message.parts
                        if isinstance(part, ToolCallPart)
                    }
                result.append(
                    CompatibilityInferenceEvidence(tuple(sorted(identifiers or ())))
                )
        return result

    def read_compatibility_evidence(
        self, org_id: str, session_id: str, *, limit: int = 1000
    ) -> tuple[list[CompatibilityDecisionEvidence], list[CompatibilityEditEvidence]]:
        decision_statement = (
            select(
                developer_decisions.c.agent_harness,
                developer_decisions.c.accepted,
                developer_decisions.c.explicit,
                developer_decisions.c.interaction_mode,
                developer_decisions.c.call_id,
            )
            .where(
                *_fact_conditions(
                    org_id, FactTable.DEVELOPER_DECISIONS, include_quarantined=False
                ),
                developer_decisions.c.session_id == session_id,
            )
            .order_by(
                developer_decisions.c.occurred_at,
                developer_decisions.c.decision_id,
            )
            .limit(limit + 1)
        )
        observation_statement = (
            select(
                edit_observations.c.agent_harness,
                edit_observations.c.call_id,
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
            decisions = connection.execute(decision_statement).mappings().all()
            observations = connection.execute(observation_statement).mappings().all()
        if len(decisions) > limit or len(observations) > limit:
            raise ValueError("Session exceeds the compatibility limit")
        return (
            [CompatibilityDecisionEvidence(**row) for row in decisions],
            [CompatibilityEditEvidence(**row) for row in observations],
        )


def _statement_deadline_exceeded() -> OperationalError:
    """Raise the same cancel shape PostgreSQL uses for statement_timeout."""
    import psycopg

    return OperationalError(
        "statement deadline exceeded",
        {},
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
    )


# Insert sorted distinct tool-call IDs and optional model_call_id in 1,000-ID chunks.
_INSERT_CALL_ALIASES = text(
    "INSERT INTO inference_call_aliases (inference_call_id, org_id, ordinal, call_id) "
    "SELECT :fact_id, :org, :start + position - 1, alias "
    "FROM unnest(CAST(:aliases AS text[])) WITH ORDINALITY AS ids(alias, position)"
)


class VerifiedSource(StrEnum):
    """Authority verified by the receiving API, independent of payload metadata."""

    CLIENT = "client_self_asserted"
    GATEWAY = "gateway"
    CI = "ci_integration"
    PLATFORM = "platform"
    FORGE = "forge_hmac"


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
        self, source: VerifiedSource | None, *allowed: VerifiedSource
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
        self, call: InferenceCall, *, source: VerifiedSource | None = None
    ) -> InferenceCallReceipt:
        """Insert a call or return the row retained by database uniqueness.

        The conflict lookup runs after INSERT, so PostgreSQL has waited for
        concurrent insertions and a READ COMMITTED statement sees their rows.
        Exact primary/natural-key matches include quarantine; replay cannot
        release an existing Fact. Conflicting identities expose no retained ID.
        """
        self._check_source(source, VerifiedSource.GATEWAY)
        call, redaction_counts = redact_fact(call)
        aliases = {
            part.id
            for message in call.output_messages
            for part in message.parts
            if isinstance(part, ToolCallPart)
        }
        if call.model_call_id is not None:
            aliases.add(call.model_call_id)
        aliases = sorted(aliases)
        values = call.model_dump(
            exclude={"input_messages", "output_messages", "raw"},
            mode="python",
        )
        values.update(
            call_alias_count=len(aliases),
            input_messages=_serialize(
                [message.model_dump(mode="python") for message in call.input_messages]
            ),
            output_messages=_serialize(
                [message.model_dump(mode="python") for message in call.output_messages]
            ),
            raw=_serialize(call.raw),
        )
        statement = (
            insert(inference_calls)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(inference_calls.c.inference_call_id)
        )
        with self._engine.begin() as connection:
            stored = connection.execute(statement).scalar_one_or_none() is not None
            if stored:
                connection.execute(_session_upsert(call, call.observed_at))
                for start in range(0, len(aliases), 1000):
                    connection.execute(
                        _INSERT_CALL_ALIASES,
                        {
                            "fact_id": call.inference_call_id,
                            "org": call.org_id,
                            "start": start,
                            "aliases": aliases[start : start + 1000],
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
                            inference_calls.c.gateway_provider == call.gateway_provider,
                            inference_calls.c.model_call_id == call.model_call_id,
                        ),
                    )
                matches = (
                    connection.execute(
                        select(
                            inference_calls.c.inference_call_id,
                            inference_calls.c.org_id,
                            inference_calls.c.gateway_provider,
                            inference_calls.c.model_call_id,
                        ).where(identity)
                    )
                    .mappings()
                    .all()
                )
                if len(matches) != 1 or (
                    matches[0]["org_id"],
                    matches[0]["gateway_provider"],
                    matches[0]["model_call_id"],
                ) != (call.org_id, call.gateway_provider, call.model_call_id):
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

    def _store_session_fact_batch(
        self,
        facts: Sequence[object],
        *,
        table: Table,
        fact_table: FactTable,
        id_field: str,
        serialized_fields: tuple[str, ...] = ("raw",),
        returning_columns: tuple[object, ...] | None = None,
        row_key: Callable[[Mapping[str, object]], tuple[object, ...]] | None = None,
    ) -> list[bool]:
        if not facts:
            return []
        redacted = [redact_fact(fact) for fact in facts]
        input_values = [
            _fact_row_values(fact, serialized_fields) for fact, _counts in redacted
        ]
        # Every prepared field emits one bind; DO NOTHING and RETURNING add none.
        # Leave headroom below PostgreSQL's 65,535-parameter protocol limit.
        rows_per_statement = 60_000 // len(input_values[0])
        stored: list[bool] = []
        with self._engine.begin() as connection:
            for offset in range(0, len(input_values), rows_per_statement):
                chunk = input_values[offset : offset + rows_per_statement]
                cols = returning_columns or (table.c[id_field],)
                statement = (
                    insert(table)
                    .values(chunk)
                    .on_conflict_do_nothing()
                    .returning(*cols)
                )
                if row_key is not None:
                    returned = Counter(
                        row_key(row) for row in connection.execute(statement).mappings()
                    )
                else:
                    returned = Counter(row[0] for row in connection.execute(statement))
                for values in chunk:
                    key = row_key(values) if row_key is not None else values[id_field]
                    did_store = returned[key] > 0
                    stored.append(did_store)
                    if did_store:
                        returned[key] -= 1
            for metadata in _session_metadata(
                fact
                for (fact, _), did_store in zip(redacted, stored, strict=True)
                if did_store
            ):
                connection.execute(_session_upsert_values(metadata))
        for (fact, counts), did_store in zip(redacted, stored, strict=True):
            _log_redaction(
                table=fact_table,
                fact_id=getattr(fact, id_field),
                counts=counts,
                stored=did_store,
            )
        return stored

    def _store_repository_receipt(
        self, fact: object, table: Table, id_column: str
    ) -> RepositoryFactReceipt:
        with self._engine.begin() as connection:
            return _repository_receipt(
                connection, fact, table, id_column, fact.model_dump(mode="python")
            )

    def store_decision(self, decision: DeveloperDecision) -> bool:
        return self.store_decisions([decision])[0]

    def store_decisions(
        self,
        decisions: list[DeveloperDecision],
        *,
        source: VerifiedSource | None = None,
    ) -> list[bool]:
        self._check_source(source, VerifiedSource.CLIENT)
        return self._store_session_fact_batch(
            decisions,
            table=developer_decisions,
            fact_table=FactTable.DEVELOPER_DECISIONS,
            id_field="decision_id",
            returning_columns=_DECISION_RETURN_COLUMNS,
            row_key=_decision_row_key,
        )

    def store_edit_observation(self, observation: EditObservation) -> bool:
        return self.store_edit_observations([observation])[0]

    def store_edit_observations(
        self,
        observations: list[EditObservation],
        *,
        source: VerifiedSource | None = None,
    ) -> list[bool]:
        self._check_source(source, VerifiedSource.CLIENT)
        return self._store_session_fact_batch(
            observations,
            table=edit_observations,
            fact_table=FactTable.EDIT_OBSERVATIONS,
            id_field="observation_id",
            serialized_fields=("applied_text", "observed_file_text", "raw"),
        )

    def store_rejected_edit(self, rejected: RejectedEdit) -> bool:
        return self.store_rejected_edits([rejected])[0]

    def store_rejected_edits(
        self, rejected: list[RejectedEdit], *, source: VerifiedSource | None = None
    ) -> list[bool]:
        self._check_source(source, VerifiedSource.CLIENT)
        return self._store_session_fact_batch(
            rejected,
            table=rejected_edits,
            fact_table=FactTable.REJECTED_EDITS,
            id_field="rejection_id",
            serialized_fields=("proposed", "raw"),
        )

    def store_retry_linkage(self, linkage: RetryLinkage) -> bool:
        return self.store_retry_linkages([linkage])[0]

    def store_retry_linkages(
        self, linkages: list[RetryLinkage], *, source: VerifiedSource | None = None
    ) -> list[bool]:
        self._check_source(source, VerifiedSource.CLIENT)
        return self._store_session_fact_batch(
            linkages,
            table=retry_linkages,
            fact_table=FactTable.RETRY_LINKAGES,
            id_field="retry_linkage_id",
        )

    def store_compute_allocation(self, allocation: ComputeAllocation) -> bool:
        return self.store_compute_allocation_receipt(allocation).stored

    def store_compute_allocation_receipt(
        self, allocation: ComputeAllocation, *, source: VerifiedSource | None = None
    ) -> ComputeAllocationReceipt:
        self._check_source(source, VerifiedSource.PLATFORM)
        # No content field and no raw payload: Basic redaction has nothing to
        # inspect, like Push and SessionCommitObservation.
        values = allocation.model_dump(mode="python")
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
                connection.execute(_session_upsert(allocation, allocation.captured_at))
                return ComputeAllocationReceipt(allocation.allocation_id, True)
            retained = connection.execute(
                select(compute_allocations.c.allocation_id).where(
                    compute_allocations.c.org_id == allocation.org_id,
                    compute_allocations.c.session_id == allocation.session_id,
                    compute_allocations.c.occurred_at == allocation.occurred_at,
                    compute_allocations.c.allocation_source
                    == allocation.allocation_source.value,
                    func.coalesce(compute_allocations.c.cpu_millicores, 0)
                    == (allocation.cpu_millicores or 0),
                    func.coalesce(compute_allocations.c.memory_bytes, 0)
                    == (allocation.memory_bytes or 0),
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
        self, outcome: CIOutcome, *, source: VerifiedSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, VerifiedSource.CI, VerifiedSource.FORGE)
        outcome, redaction_counts = redact_fact(outcome)
        values = outcome.model_dump(exclude={"raw"}, mode="python")
        values["raw"] = _serialize(outcome.raw)
        with self._engine.begin() as connection:
            receipt = _repository_receipt(
                connection, outcome, ci_outcomes, "outcome_id", values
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
        self, push: Push, *, source: VerifiedSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, VerifiedSource.FORGE)
        push, redaction_counts = redact_fact(push)
        receipt = self._store_repository_receipt(push, pushes, "push_id")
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
        source: VerifiedSource | None = None,
    ) -> bool:
        self._check_source(source, VerifiedSource.CLIENT)
        with self._engine.begin() as connection:
            if not observation.source_push_id.startswith("local-post-commit:"):
                source = (
                    connection.execute(
                        select(
                            *(pushes.c[name] for name in _REPOSITORY_COMPONENTS)
                        ).where(
                            pushes.c.org_id == observation.org_id,
                            pushes.c.push_id == observation.source_push_id,
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if source is None or any(
                    source[name] != getattr(observation, name)
                    for name in _REPOSITORY_COMPONENTS
                ):
                    raise RepositoryIdentityConflict(
                        "observation source Push identity is absent or contradictory"
                    )
            receipt = _repository_receipt(
                connection,
                observation,
                session_commit_observations,
                "observation_id",
                observation.model_dump(mode="python"),
            )
            if receipt.stored:
                connection.execute(
                    _session_upsert(observation, observation.captured_at)
                )
            return receipt.stored

    def store_pull_request_merge(self, merge: PullRequestMerge) -> bool:
        return self.store_pull_request_merge_receipt(merge).stored

    def store_pull_request_merge_receipt(
        self, merge: PullRequestMerge, *, source: VerifiedSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, VerifiedSource.FORGE)
        return self._store_repository_receipt(merge, pull_request_merges, "merge_id")

    def store_pull_request_revision(self, revision: PullRequestRevision) -> bool:
        return self.store_pull_request_revision_receipt(revision).stored

    def store_pull_request_revision_receipt(
        self, revision: PullRequestRevision, *, source: VerifiedSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, VerifiedSource.FORGE)
        return self._store_repository_receipt(
            revision, pull_request_revisions, "revision_id"
        )

    def store_repository_rename(self, rename: RepositoryRename) -> bool:
        return self.store_repository_rename_receipt(rename).stored

    def store_repository_rename_receipt(
        self, rename: RepositoryRename, *, source: VerifiedSource | None = None
    ) -> RepositoryFactReceipt:
        self._check_source(source, VerifiedSource.FORGE)
        return self._store_repository_receipt(rename, repository_renames, "rename_id")

    def read_sessions(self, org_id: str) -> list[SessionRecord]:
        statement = (
            select(sessions)
            .where(sessions.c.org_id == org_id)
            .order_by(sessions.c.first_observed_at, sessions.c.session_id)
        )
        with self._engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        return [SessionRecord(**row) for row in rows]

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
                session_count = _count_sessions(connection, org_id)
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
        _require_head_revision(self._engine, action.value)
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
            yield _FactSnapshot(connection)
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
        # The dry-run branch only reads ``inference_calls`` and writes no
        # ``_SerializedText`` value, so it stays usable against a behind
        # database during a staged rollout. The apply branch inserts
        # ``fact_quarantine.reason`` through ``_SerializedText`` and must be
        # gated so the 0009 migration does not re-encode those rows.
        if not dry_run:
            _require_head_revision(self._engine, "quarantine-inference-calls")
        conditions = [inference_calls.c.org_id == org_id]
        if captured_between is not None:
            lower, upper = captured_between
            if lower.tzinfo is None or upper.tzinfo is None:
                raise ValueError("captured_between bounds must be timezone-aware")
            conditions.extend(
                [
                    inference_calls.c.observed_at >= lower,
                    inference_calls.c.observed_at <= upper,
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
                _report_repositories(
                    [c[name] for name in _REPOSITORY_COMPONENTS], repositories
                ),
                c.repo != "",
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
        check_only: bool = False,
    ) -> list[ReportInferenceCall]:
        """Apply inclusive scoring windows and Session eligibility before byte and row limits."""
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
            (*_fact_conditions(org_id, FactTable.INFERENCE_CALLS, False), population),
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
                pushes.c.repo == "",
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
        check_repository_filter_size(len(windows))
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

    def report_push_sources(
        self, org_id: OrgId, push_ids: set[str], as_of: datetime
    ) -> list[RepositoryIdentityEvidence]:
        """Project visible source Pushes for selected Session commit observations."""
        _repository_read_bounds(as_of, REPOSITORY_IDENTITY_LIMIT)
        if len(push_ids) > REPOSITORY_IDENTITY_LIMIT:
            raise OperationalReportLimitExceeded(
                "Repository source filter exceeds limit"
            )
        query = select(*_repository_projection_columns(FactTable.PUSHES, "repo")).where(
            *_fact_conditions(org_id, FactTable.PUSHES, False),
            pushes.c.captured_at <= as_of,
            pushes.c.push_id.in_(sorted(push_ids)),
        )
        return [
            _repository_evidence(row, FactTable.PUSHES, "repo")
            for row in self._connection.execute(query).mappings()
        ]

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
        condition = _repository_composite_condition(
            ci_outcomes, c.commit_sha, qualified_keys=repository_commits
        )
        if not repository_commits:
            return []
        namespace = (c.repository_provider, c.repository_host, c.provider, c.run_id)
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

    def report_ci_counts(
        self, org_id: OrgId, as_of: datetime, *, sources_only: bool = False
    ) -> dict[str, int]:
        """Global source, run and commit diagnostics in one row (ADR 0010/0019).

        uq_ci_run guarantees one result per attempt. A missing slug declines
        its entire run. Workflow identity ignores empty optional fields.
        """
        _repository_read_bounds(as_of, REPOSITORY_IDENTITY_LIMIT)
        c = ci_outcomes.c

        if sources_only:
            absent = self._connection.scalar(
                select(func.count())
                .select_from(ci_outcomes)
                .where(
                    *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                    c.captured_at <= as_of,
                    c.repo == "",
                )
            )
            return {"repository_identity_absent": absent} if absent else {}

        def varies(col):
            return func.min(col) != func.max(col)

        conflict = or_(
            *(
                varies(col)
                for col in (
                    c.repository_id,
                    c.commit_sha,
                    c.branch,
                    c.workflow_id,
                    case((c.workflow_name != "", c.workflow_name)),
                    func.nullif(c.workflow_path, ""),
                )
            )
        )

        # Last verdict by attempt; non-verdict attempts never replace a verdict.
        def latest(result):
            return func.coalesce(
                func.max(func.coalesce(c.run_attempt, 0)).filter(c.result == result), -1
            )

        passed, failed = latest("passed"), latest("failed")
        verdict = case((passed > failed, 1), (failed > passed, 0))
        runs = (
            select(
                c.repository_provider,
                c.repository_host,
                func.min(c.repository_id).label("repo_id"),
                func.min(c.commit_sha).label("sha"),
                func.count().filter(c.repo == "").label("absent"),
                func.coalesce(conflict, False).label("conflict"),
                verdict.label("verdict"),
            )
            .where(
                *_fact_conditions(org_id, FactTable.CI_OUTCOMES, False),
                c.captured_at <= as_of,
            )
            .group_by(c.repository_provider, c.repository_host, c.provider, c.run_id)
            .cte("report_runs")
        )
        r = runs.c
        ambiguous = (
            select(r.sha)
            .where(r.absent == 0, ~r.conflict)
            .group_by(r.repository_provider, r.repository_host, r.repo_id, r.sha)
            .having(varies(r.verdict))
            .subquery()
        )
        row = self._connection.execute(
            select(
                func.sum(r.absent),
                func.count().filter(r.absent == 0, r.conflict),
                select(func.count()).select_from(ambiguous).scalar_subquery(),
            )
        ).one()
        return {
            k: int(v)
            for k, v in zip(
                (
                    "repository_identity_absent",
                    "conflicting_run_identity",
                    "ambiguous_workflow_verdicts",
                ),
                row,
                strict=True,
            )
            if v
        }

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
        session_conditions = (
            sessions.c.org_id == org_id,
            sessions.c.session_id.in_(session_ids),
        )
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
            func.coalesce(func.octet_length(inference_calls.c[name]), 0)
            for name in metadata_names
        )
        row_bytes = metadata_bytes + sum(
            func.octet_length(inference_calls.c[name])
            for name in ("input_messages", "output_messages")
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
                inference_calls.c.session_id.in_(session_ids),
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
            session_col_a = (
                select(1)
                .select_from(sessions)
                .where(*session_conditions)
                .exists()
                .label("session_a")
            )
            session_col_b = literal(0).label("session_b")
        else:
            header_bytes = func.octet_length(sessions.c.session_id)
            session_stats = (
                select(
                    func.coalesce(func.sum(header_bytes), 0).label("header_size"),
                    func.coalesce(func.max(header_bytes), 0).label("header_largest"),
                )
                .where(*session_conditions)
                .subquery("session_stats")
            )
            session_col_a = session_stats.c.header_size.label("session_a")
            session_col_b = session_stats.c.header_largest.label("session_b")
        matches_statement = None
        if commit is not None:
            matches_statement = _context_commit_matches(org_id, session_ids, commit)
            match_source = matches_statement.subquery("match_source")
            match_bytes = sum(
                func.octet_length(match_source.c[name])
                for name in ("session_id", "observation_id", "source_push_id")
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
                        sessions.c.session_id,
                        m.c.observation_id,
                        m.c.source_push_id,
                        m.c.captured_at,
                    )
                    .select_from(
                        sessions.outerjoin(m, m.c.session_id == sessions.c.session_id)
                    )
                    .where(*session_conditions)
                    .order_by(sessions.c.session_id)
                ) as rows:
                    for sid, obs_id, push_id, cap_at in rows:
                        if sid not in seen_found:
                            seen_found.add(sid)
                            found_list.append(sid)
                        if obs_id is not None:
                            matches[sid] = ContextCommitMatch(obs_id, push_id, cap_at)
                found = tuple(found_list)
            else:
                with self._connection.execute(
                    select(sessions.c.session_id)
                    .where(*session_conditions)
                    .order_by(sessions.c.session_id)
                ) as rows:
                    found = tuple(rows.scalars())
        elif matches_statement is not None:
            with self._connection.execute(matches_statement) as rows:
                matches = {
                    row["session_id"]: ContextCommitMatch(
                        row["observation_id"], row["source_push_id"], row["captured_at"]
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

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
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
    """Select direct identity witnesses; no repository-name resolution is implied."""
    observations = session_commit_observations
    return (
        select(
            observations.c.session_id,
            observations.c.observation_id,
            observations.c.source_push_id,
            observations.c.captured_at,
        )
        .select_from(
            observations.join(
                pushes,
                and_(
                    pushes.c.org_id == observations.c.org_id,
                    pushes.c.push_id == observations.c.source_push_id,
                    *(
                        pushes.c[name] == observations.c[name]
                        for name in _REPOSITORY_COMPONENTS
                    ),
                ),
            )
        )
        .where(
            *_fact_conditions(org_id, FactTable.SESSION_COMMIT_OBSERVATIONS, False),
            *_fact_conditions(org_id, FactTable.PUSHES, False),
            observations.c.session_id.in_(session_ids),
            observations.c.repository_provider == commit.repository_provider.value,
            observations.c.repository_host == commit.repository_host,
            observations.c.repository_id == commit.repository_id,
            observations.c.commit_sha == commit.commit_sha,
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
    observed_after: datetime | None = None,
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
    if observed_after is not None:
        conditions.append(inference_calls.c.observed_at >= observed_after)
    statement = (
        select(inference_calls)
        if include_raw
        else select(*_columns_except(inference_calls, "raw", "call_alias_count"))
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
    values = dict(row)
    values.pop("call_alias_count", None)
    for name in ("input_messages", "output_messages"):
        values[name] = json.loads(values[name])
    if "raw" in values:
        values["raw"] = json.loads(values["raw"])
    return InferenceCall.model_validate(values)


def _validated_identity_filter(identifiers: set[str]) -> tuple[str, ...]:
    return _validated_single_column_ids(
        identifiers,
        limit=COMPOSITE_FILTER_KEY_LIMIT,
        label="Inference call identity filter",
        unit="keys",
    )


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
                output_messages=_messages(row[12]),
            )
            for row in rows
        ]


def _inference_content_conditions(
    org_id: str,
    *,
    inference_call_ids: set[str] | None = None,
    observed_through: datetime | None = None,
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
    if observed_through is not None:
        conditions.append(inference_calls.c.observed_at <= observed_through)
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
    encoded_bytes = sum(
        func.octet_length(inference_calls.c[name]) for name in content_columns
    )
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


def _messages(value: str) -> list[InferenceMessage]:
    return [InferenceMessage.model_validate(message) for message in json.loads(value)]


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


_FactModelT = TypeVar("_FactModelT")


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
    json_fields: tuple[str, ...] = (),
    include_raw: bool = True,
) -> list[_FactModelT]:
    table = _FACT_TABLES[fact_table]
    if not include_raw:
        json_fields = tuple(name for name in json_fields if name != "raw")
    statement = select(table) if include_raw else select(*_columns_except(table, "raw"))
    statement = statement.where(
        *_fact_conditions(org_id, fact_table, include_quarantined), *conditions
    ).order_by(*order_by)
    rows = (
        _bounded_fact_rows(connection, statement, limit, label)
        if label is not None
        else connection.execute(statement).mappings()
    )
    if not json_fields:
        return [model.model_validate(row) for row in rows]
    return [
        model.model_validate({**row, **{f: json.loads(row[f]) for f in json_fields}})
        for row in rows
    ]


def _read_decisions(
    connection: Connection,
    org_id: str,
    include_quarantined: bool,
    *,
    include_raw: bool = True,
    decision_ids: set[str] | None = None,
    captured_through: datetime | None = None,
    session_ids: set[str] | None = None,
    call_ids: set[str] | None = None,
    limit: int | None = None,
) -> list[DeveloperDecision]:
    _validate_bounded_fact_read(captured_through, limit, "Developer decision")
    if any(
        values is not None and not values
        for values in (decision_ids, session_ids, call_ids)
    ):
        return []
    conditions = []
    if decision_ids is not None:
        conditions.append(developer_decisions.c.decision_id.in_(sorted(decision_ids)))
    if captured_through is not None:
        conditions.append(developer_decisions.c.captured_at <= captured_through)
    if session_ids is not None:
        conditions.append(developer_decisions.c.session_id.in_(sorted(session_ids)))
    if call_ids is not None:
        conditions.append(developer_decisions.c.call_id.in_(sorted(call_ids)))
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
        json_fields=("raw",),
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
    repository_condition = _repository_composite_condition(
        ci_outcomes,
        ci_outcomes.c.commit_sha,
        qualified_keys=repository_commits,
        pr=False,
        extra_bindings=len(outcome_ids or ()) + (commit_sha is not None),
    )
    conditions = []
    if outcome_ids is not None:
        conditions.append(ci_outcomes.c.outcome_id.in_(sorted(outcome_ids)))
    if captured_through is not None:
        conditions.append(ci_outcomes.c.captured_at <= captured_through)
    if commit_sha is not None:
        conditions.append(
            ci_outcomes.c.commit_sha == _COMMIT_SHA.validate_python(commit_sha)
        )
    if repository_condition is not None:
        conditions.append(repository_condition)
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
        json_fields=("raw",),
    )


def _repository_read_bounds(captured_through, limit):
    if captured_through is not None and captured_through.utcoffset() is None:
        raise ValueError("captured_through must be timezone-aware")
    if type(limit) is not int or not 1 <= limit <= REPOSITORY_IDENTITY_LIMIT:
        raise ValueError(
            f"repository evidence limit must be 1..{REPOSITORY_IDENTITY_LIMIT}"
        )


def _repository_projection_columns(fact_table, role):
    table = _FACT_TABLES[fact_table]
    prefix = "head_repository" if role == "head_repo" else "repository"
    columns = [
        table.c.org_id,
        _FACT_PRIMARY_KEYS[fact_table].label("source_fact_id"),
        table.c[role].label("repo"),
        table.c.captured_at,
        *(
            table.c[f"{prefix}_{field}"].label(f"repository_{field}")
            for field in ("provider", "host", "id")
        ),
    ]
    if fact_table is FactTable.SESSION_COMMIT_OBSERVATIONS:
        columns.append(table.c.source_push_id)
    return columns


def _repository_evidence(row, fact_table, role):
    values = dict(row)
    values["repository_provider"] = ForgeProvider(values["repository_provider"])
    return RepositoryIdentityEvidence(source_table=fact_table, role=role, **values)


def _session_dossier_coverage(
    connection: Connection, org_id: str, session_id: str
) -> dict[str, SessionFactCoverage]:
    counts = _count_table_totals_and_visible(
        connection, org_id, _SESSION_FACT_TABLE_ORDER, session_id=session_id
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
) -> list[SessionTimelineProjection]:
    active_q = _active_quarantined_cte(org_id, "dossier_tl_q")

    def _not_q(fact_table: FactTable, pk_col):
        return pk_col.not_in(
            select(active_q.c.fact_id).where(active_q.c.fact_table == fact_table.value)
        )

    branches = []
    if coverage[FactTable.INFERENCE_CALLS.value].visible > 0:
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
            ).where(
                inference_calls.c.org_id == org_id,
                inference_calls.c.session_id == session_id,
                _not_q(FactTable.INFERENCE_CALLS, inference_calls.c.inference_call_id),
            )
        )
    if coverage[FactTable.DEVELOPER_DECISIONS.value].visible > 0:
        branches.append(
            select(
                developer_decisions.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("developer_decision"),
                    developer_decisions.c.decision_id,
                    developer_decisions.c.agent_harness,
                    developer_decisions.c.accepted,
                    developer_decisions.c.explicit,
                    developer_decisions.c.interaction_mode,
                    developer_decisions.c.file_path != "",
                    developer_decisions.c.call_id,
                    developer_decisions.c.commit_sha,
                )
                .cast(Text)
                .label("payload"),
            ).where(
                developer_decisions.c.org_id == org_id,
                developer_decisions.c.session_id == session_id,
                _not_q(
                    FactTable.DEVELOPER_DECISIONS, developer_decisions.c.decision_id
                ),
            )
        )
    if coverage[FactTable.EDIT_OBSERVATIONS.value].visible > 0:
        branches.append(
            select(
                edit_observations.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("edit_observation"),
                    edit_observations.c.observation_id,
                    edit_observations.c.agent_harness,
                    edit_observations.c.file_path != "",
                    edit_observations.c.call_id,
                    edit_observations.c.external_lines_added.is_not(None),
                    edit_observations.c.external_lines_removed.is_not(None),
                    edit_observations.c.external_lines_added,
                    edit_observations.c.external_lines_removed,
                )
                .cast(Text)
                .label("payload"),
            ).where(
                edit_observations.c.org_id == org_id,
                edit_observations.c.session_id == session_id,
                _not_q(FactTable.EDIT_OBSERVATIONS, edit_observations.c.observation_id),
            )
        )
    if coverage[FactTable.REJECTED_EDITS.value].visible > 0:
        branches.append(
            select(
                rejected_edits.c.occurred_at.label("occurred_at"),
                func.json_build_array(
                    literal("rejected_edit"),
                    rejected_edits.c.rejection_id,
                    rejected_edits.c.agent_harness,
                    rejected_edits.c.file_path != "",
                    rejected_edits.c.call_id,
                )
                .cast(Text)
                .label("payload"),
            ).where(
                rejected_edits.c.org_id == org_id,
                rejected_edits.c.session_id == session_id,
                _not_q(FactTable.REJECTED_EDITS, rejected_edits.c.rejection_id),
            )
        )
    if coverage[FactTable.RETRY_LINKAGES.value].visible > 0:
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
            ).where(
                retry_linkages.c.org_id == org_id,
                retry_linkages.c.session_id == session_id,
                _not_q(FactTable.RETRY_LINKAGES, retry_linkages.c.retry_linkage_id),
            )
        )
    if coverage[FactTable.COMPUTE_ALLOCATIONS.value].visible > 0:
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
            ).where(
                compute_allocations.c.org_id == org_id,
                compute_allocations.c.session_id == session_id,
                _not_q(
                    FactTable.COMPUTE_ALLOCATIONS, compute_allocations.c.allocation_id
                ),
            )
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
                    accepted=arr[3],
                    explicit=arr[4],
                    interaction_mode=_INTERACTION_MODE_BY_VALUE[arr[5]],
                    has_file_path=arr[6],
                    call_id=arr[7],
                    commit_sha=arr[8],
                )
            )
        elif kind == "edit_observation":
            timeline.append(
                SessionTimelineProjection(
                    event_type="edit_observation",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    has_file_path=arr[3],
                    call_id=arr[4],
                    external_lines_added_present=arr[5],
                    external_lines_removed_present=arr[6],
                    external_lines_added=arr[7],
                    external_lines_removed=arr[8],
                )
            )
        elif kind == "rejected_edit":
            timeline.append(
                SessionTimelineProjection(
                    event_type="rejected_edit",
                    fact_id=arr[1],
                    occurred_at=occurred_at,
                    agent_harness=_AGENT_HARNESS_BY_VALUE[arr[2]],
                    has_file_path=arr[3],
                    call_id=arr[4],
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


def _serialize(value: object) -> str:
    """Serialize opaque canonical content without PostgreSQL interpretation."""
    return json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=True,
        separators=(",", ":"),
    )


def _fact_conditions(
    org_id: str, fact_table: FactTable, include_quarantined: bool
) -> tuple[object, ...]:
    table = _FACT_TABLES[fact_table]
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
        _FACT_PRIMARY_KEYS[fact_table].not_in(active_quarantined),
    )


@lru_cache(maxsize=16)
def _witness_union_statement(
    *,
    filtered: bool,
    has_repos: bool,
    has_slugs: bool,
    requested_roles: tuple[tuple[FactTable, str], ...],
):
    """Reuse compiled witness SQL shapes; all values bind per snapshot read."""
    tenant = bindparam("tenant")
    captured_through = bindparam("captured_through")
    limit_plus_one = bindparam("limit_plus_one")
    active_q = _active_quarantined_cte(tenant, "witness_active_q")

    def not_quarantined(fact_table: FactTable):
        return _FACT_PRIMARY_KEYS[fact_table].not_in(
            select(active_q.c.fact_id).where(active_q.c.fact_table == fact_table.value)
        )

    def selected_filter(components, *labels):
        if not filtered:
            return true()
        clauses = []
        if has_repos:
            clauses.append(
                tuple_(*components).in_(
                    select(
                        func.unnest(
                            bindparam("repo_providers", type_=ARRAY(components[0].type))
                        ),
                        func.unnest(
                            bindparam("repo_hosts", type_=ARRAY(components[1].type))
                        ),
                        func.unnest(
                            bindparam("repo_ids", type_=ARRAY(components[2].type))
                        ),
                    )
                )
            )
        if has_slugs:
            for column in labels:
                clauses.append(
                    column == func.any(bindparam("slugs", type_=ARRAY(column.type)))
                )
        return or_(*clauses) if clauses else false()

    anchor = (
        select(*_repository_projection_columns(FactTable.PUSHES, "repo"))
        .where(
            pushes.c.org_id == tenant,
            not_quarantined(FactTable.PUSHES),
            pushes.c.captured_at <= captured_through,
        )
        .cte("eligible_source_push")
    )
    requested_index = {role_key: idx for idx, role_key in enumerate(requested_roles)}
    null_text = null().cast(Text)
    null_ts = null().cast(pushes.c.captured_at.type)
    branches = []
    for fact_table, role in _REPOSITORY_SOURCE_ROLES:
        table = _FACT_TABLES[fact_table]
        pk = _FACT_PRIMARY_KEYS[fact_table]
        columns = _repository_projection_columns(fact_table, role)
        state = [
            column
            for column in columns
            if column.name in (*_REPOSITORY_COMPONENTS, "repo")
        ]
        base_where = (
            table.c.org_id == tenant,
            not_quarantined(fact_table),
            table.c.captured_at <= captured_through,
        )
        is_observation = fact_table is FactTable.SESSION_COMMIT_OBSERVATIONS
        req_idx = requested_index.get((fact_table, role))
        if is_observation:
            state.extend(
                (
                    anchor.c.source_fact_id.is_not(None),
                    anchor.c.repository_provider,
                    anchor.c.repository_host,
                    anchor.c.repository_id,
                    anchor.c.repo,
                )
            )
            winners = (
                select(func.min(pk).label("winner_id"))
                .select_from(
                    table.outerjoin(
                        anchor, anchor.c.source_fact_id == table.c.source_push_id
                    )
                )
                .where(*base_where, selected_filter(columns[4:7], columns[2]))
                .group_by(*state)
                .limit(limit_plus_one)
                .subquery()
            )
            emit_columns = [
                literal(fact_table.value).label("source_table"),
                literal(role).label("role"),
                *columns,
                *(column.label(f"anchor_{column.name}") for column in anchor.c),
            ]
            branches.append(
                select(*emit_columns)
                .select_from(
                    table.join(winners, pk == winners.c.winner_id).outerjoin(
                        anchor, anchor.c.source_fact_id == table.c.source_push_id
                    )
                )
                .where(table.c.org_id == tenant)
            )
            if req_idx is not None:
                branches.append(
                    select(*emit_columns)
                    .select_from(
                        table.outerjoin(
                            anchor,
                            anchor.c.source_fact_id == table.c.source_push_id,
                        )
                    )
                    .where(
                        *base_where,
                        pk
                        == func.any(
                            bindparam(f"req_ids_{req_idx}", type_=ARRAY(pk.type))
                        ),
                    )
                    .limit(limit_plus_one)
                )
        else:
            winners = (
                select(func.min(pk).label("winner_id"))
                .where(*base_where, selected_filter(columns[4:7], columns[2]))
                .group_by(*state)
                .limit(limit_plus_one)
                .subquery()
            )
            emit_columns = [
                literal(fact_table.value).label("source_table"),
                literal(role).label("role"),
                *columns,
                null_text.label("source_push_id"),
                null_text.label("anchor_org_id"),
                null_text.label("anchor_source_fact_id"),
                null_text.label("anchor_repo"),
                null_ts.label("anchor_captured_at"),
                null_text.label("anchor_repository_provider"),
                null_text.label("anchor_repository_host"),
                null_text.label("anchor_repository_id"),
            ]
            branches.append(
                select(*emit_columns)
                .select_from(table.join(winners, pk == winners.c.winner_id))
                .where(table.c.org_id == tenant)
            )
            if req_idx is not None:
                branches.append(
                    select(*emit_columns)
                    .where(
                        *base_where,
                        pk
                        == func.any(
                            bindparam(f"req_ids_{req_idx}", type_=ARRAY(pk.type))
                        ),
                    )
                    .limit(limit_plus_one)
                )
    return union_all(*branches)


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
        statement = statement.where(calls.observed_at <= bindparam("observed_through"))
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


def _ci_context_summary():
    """Build a parameterized statement only. All evidence stays snapshot-local."""

    def branch(kind):
        table = _FACT_TABLES[kind]
        named = false()
        if kind == FactTable.CI_OUTCOMES:
            named = and_(
                table.c.repository_provider == bindparam("requested_provider"),
                table.c.repository_host == bindparam("requested_host"),
                table.c.repository_id == bindparam("requested_id"),
                table.c.repo != "",
            )
        return select(table.c.captured_at, named.label("named")).where(
            *_fact_conditions(bindparam("tenant"), kind, False),
            table.c.captured_at <= bindparam("through"),
        )

    # Each pull request contributes both base and head, even for equal IDs.
    # The resolver bounds source roles and renames independently.
    sources = (
        union_all(*(branch(kind) for kind, _ in _REPOSITORY_SOURCE_ROLES))
        .limit(bindparam("ceiling"))
        .subquery()
    )
    renames = (
        branch(FactTable.REPOSITORY_RENAMES).limit(bindparam("ceiling")).subquery()
    )
    rename_stats = (
        select(func.count().label("n"), func.max(renames.c.captured_at).label("latest"))
        .select_from(renames)
        .subquery()
    )
    source_stats = (
        select(
            func.count().label("n"),
            func.max(sources.c.captured_at).label("latest"),
            func.bool_or(sources.c.named).label("named"),
        )
        .select_from(sources)
        .subquery()
    )
    return select(
        source_stats.c.n,
        rename_stats.c.n,
        func.greatest(source_stats.c.latest, rename_stats.c.latest),
        source_stats.c.named,
    ).select_from(source_stats.join(rename_stats, true()))


_CI_CONTEXT_SUMMARY = _ci_context_summary()


def _quarantine_revision_subquery(org_id: str):
    return (
        select(func.coalesce(func.max(fact_quarantine.c.quarantine_revision), 0))
        .where(fact_quarantine.c.org_id == org_id)
        .scalar_subquery()
    )


@lru_cache(maxsize=4)
def _evidence_statements(message_columns: tuple[str, ...], *, manifest: bool):
    """Prepare the manifest and three possible side selections, without request data."""
    org_id = bindparam("tenant")
    conditions = _evidence_conditions(org_id, bindparam("requested_session"))
    conditions.append(
        inference_calls.c.inference_call_id.in_(
            bindparam("requested_calls", expanding=True)
        )
    )
    metadata = _EVIDENCE_METADATA_TEXT_COLUMNS if manifest else ("inference_call_id",)
    columns = (*metadata, *message_columns)
    size = sum(
        func.coalesce(func.octet_length(inference_calls.c[name]), 0) for name in columns
    )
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
) -> list:
    active_quarantined = _active_quarantined_cte(org_id, "active_quarantined")
    subqueries = []
    for fact_table in fact_tables:
        table = _FACT_TABLES[fact_table]
        pk = _FACT_PRIMARY_KEYS[fact_table]
        where_conds = [table.c.org_id == org_id]
        if session_id is not None:
            where_conds.append(table.c.session_id == session_id)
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
        func.coalesce(func.octet_length(inference_calls.c[name]), 0)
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
    found_sq = (
        select(1)
        .select_from(sessions)
        .where(sessions.c.org_id == org_id, sessions.c.session_id == session_id)
        .exists()
    )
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
            func.count().label("total"),
            literal(0).label("visible"),
        )
        .select_from(sessions)
        .where(sessions.c.org_id == org_id)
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
) -> dict[FactTable, tuple[int, int]]:
    """Count total and visible rows across Fact tables in one UNION ALL query."""
    if session_id is not None and tuple(fact_tables) == _SESSION_FACT_TABLE_ORDER:
        rows = connection.execute(
            _SESSION_COUNTS, {"tenant": org_id, "requested_session": session_id}
        ).mappings()
    else:
        branches = _fact_table_count_branches(
            org_id, fact_tables, session_id=session_id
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
    table = _FACT_TABLES[fact_table]
    conditions = _fact_conditions(org_id, fact_table, include_quarantined)
    statement = select(func.count()).select_from(table).where(*conditions)
    return int(connection.execute(statement).scalar_one())


def _count_sessions(connection: Connection, org_id: str) -> int:
    statement = (
        select(func.count()).select_from(sessions).where(sessions.c.org_id == org_id)
    )
    return int(connection.execute(statement).scalar_one())


def _fact_row_values(
    fact: object, serialized_fields: tuple[str, ...] = ("raw",)
) -> dict[str, object]:
    values = fact.model_dump(exclude=set(serialized_fields), mode="python")
    for field in serialized_fields:
        values[field] = _serialize(getattr(fact, field))
    return values


def _decision_row_key(values: Mapping[str, object]) -> tuple[object, ...]:
    """Match a PostgreSQL RETURNING row without materializing raw audit data."""
    key = []
    for column in _DECISION_RETURN_COLUMNS:
        value = values[column.name]
        # An ambiguous local datetime can compare unequal to its UTC instant.
        key.append(value.astimezone(UTC) if isinstance(value, datetime) else value)
    return tuple(key)


def _session_metadata(
    facts,
) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str], dict[str, object]] = {}
    users: dict[tuple[str, str], set[str]] = {}
    for fact in facts:
        key = (fact.org_id, fact.session_id)
        captured_at = fact.captured_at.astimezone(UTC)
        if key not in grouped:
            grouped[key] = {
                "org_id": fact.org_id,
                "session_id": fact.session_id,
                "first_observed_at": captured_at,
                "last_observed_at": captured_at,
            }
            users[key] = set()
        grouped[key]["first_observed_at"] = min(
            grouped[key]["first_observed_at"], captured_at
        )
        grouped[key]["last_observed_at"] = max(
            grouped[key]["last_observed_at"], captured_at
        )
        user_id = getattr(fact, "user_id", None)
        if user_id is not None:
            users[key].add(user_id)
    out = []
    for key in sorted(grouped):
        identities = users[key]
        out.append(
            {
                **grouped[key],
                "user_id": next(iter(identities)) if len(identities) == 1 else None,
                "user_id_conflict": len(identities) > 1,
            }
        )
    return out


def _session_upsert(
    fact: (
        InferenceCall
        | DeveloperDecision
        | EditObservation
        | RejectedEdit
        | RetryLinkage
        | SessionCommitObservation
        | ComputeAllocation
    ),
    observed_at: datetime,
):
    return _session_upsert_values(
        {
            "org_id": fact.org_id,
            "session_id": fact.session_id,
            "user_id": getattr(fact, "user_id", None),
            "user_id_conflict": False,
            "first_observed_at": observed_at,
            "last_observed_at": observed_at,
        }
    )


def _session_upsert_values(values: dict[str, object]):
    statement = insert(sessions).values(**values)
    excluded = statement.excluded
    conflict = and_(
        sessions.c.user_id.is_not(None),
        excluded.user_id.is_not(None),
        sessions.c.user_id != excluded.user_id,
    )
    return statement.on_conflict_do_update(
        index_elements=[sessions.c.org_id, sessions.c.session_id],
        set_={
            "first_observed_at": func.least(
                sessions.c.first_observed_at, excluded.first_observed_at
            ),
            "last_observed_at": func.greatest(
                sessions.c.last_observed_at, excluded.last_observed_at
            ),
            "user_id": case(
                (sessions.c.user_id_conflict.is_(True), null()),
                (excluded.user_id_conflict.is_(True), null()),
                (conflict, null()),
                else_=func.coalesce(sessions.c.user_id, excluded.user_id),
            ),
            "user_id_conflict": case(
                (sessions.c.user_id_conflict.is_(True), True),
                (excluded.user_id_conflict.is_(True), True),
                (conflict, True),
                else_=False,
            ),
        },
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
