# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLAlchemy Core metadata for the PostgreSQL fact store."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import get_args

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    and_,
    or_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSON, array
from sqlalchemy.sql.expression import Grouping

from .models import (
    CI_REASON_MAX_LENGTH,
    AgentHarness,
    AttestationSource,
    CIProvider,
    CIResult,
    CallRefKind,
    ComputeAllocationSource,
    DecisionVerdictKind,
    EditOperation,
    FactTable,
    ForgeProvider,
    GatewayProvider,
    InteractionMode,
    PushCommitCoverage,
    QuarantineAction,
    ToolCallPhase,
    VendorRetentionMetric,
)


metadata = MetaData()

_INT64_MAX = 2**63 - 1
_TRIM_CHARS = "E' \\t\\n\\r'"
_HOST_PATTERN = (
    "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _enum_sql(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(f'{m.value!r}' for m in enum)})"


def _non_empty_sql(column: str) -> str:
    return f"{column} <> '' AND {column} = btrim({column}, {_TRIM_CHARS})"


def _nullable_non_empty_sql(column: str) -> str:
    return f"{column} IS NULL OR ({_non_empty_sql(column)})"


def _org_sql() -> str:
    return "org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'"


def _repo_sql(column: str = "repo") -> str:
    return f"{column} = lower({column}) AND {column} ~ '^[^/]+/[^/]+$'"


def _nullable_repo_sql(column: str = "repo") -> str:
    return f"{column} IS NULL OR ({_repo_sql(column)})"


def _host_sql(column: str) -> str:
    return f"length({column}) <= 253 AND {column} ~ '{_HOST_PATTERN}'"


def _sha_sql(column: str) -> str:
    return f"{column} ~ '^(?:[0-9a-f]{{40}}|[0-9a-f]{{64}})$'"


def _branch_sql(column: str, *, required: bool = False) -> str:
    prefix = f"{column} <> '' AND " if required else ""
    return (
        f"{prefix}{column} NOT LIKE 'refs/heads/%' "
        f"AND {column} = btrim({column}, {_TRIM_CHARS})"
    )


def _transformations() -> Column:
    """The audit of changes made before storage; empty when nothing changed."""
    return Column("ingest_transformations", JSON, nullable=False, server_default="[]")


def _content_bytes(column: str) -> Column:
    """The stored length, so a capacity check never decompresses content."""
    return Column(
        f"{column}_bytes",
        BigInteger,
        Computed(f"octet_length({column}::text)", persisted=True),
        nullable=False,
    )


def _attestation() -> Column:
    return Column("attestation", Text, nullable=False)


def _attestation_check(prefix: str) -> CheckConstraint:
    return CheckConstraint(
        _enum_sql("attestation", AttestationSource), name=f"ck_{prefix}_attestation"
    )


def _repository_reference(
    table: str, prefix: str = "repository", *, nullable: bool = False
) -> list[Column | ForeignKeyConstraint]:
    """An interned Repository identity in the same organization as its Fact."""
    column = f"{prefix}_pk"
    return [
        Column(column, BigInteger, nullable=nullable),
        ForeignKeyConstraint(
            ["org_id", column],
            ["repositories.org_id", "repositories.repository_pk"],
            name=f"fk_{table}_{prefix}",
        ),
    ]


def _session_fact_checks(
    prefix: str, pk: str, *, with_user: bool = True, with_harness: bool = False
) -> list[CheckConstraint]:
    checks = [
        CheckConstraint(_non_empty_sql(pk), name=f"ck_{prefix}_{pk}"),
        CheckConstraint(_org_sql(), name=f"ck_{prefix}_org_id"),
        CheckConstraint(_non_empty_sql("session_id"), name=f"ck_{prefix}_session_id"),
    ]
    if with_user:
        checks.append(
            CheckConstraint(
                _nullable_non_empty_sql("user_id"), name=f"ck_{prefix}_user_id"
            )
        )
    if with_harness:
        checks.append(
            CheckConstraint(
                _enum_sql("agent_harness", AgentHarness),
                name=f"ck_{prefix}_agent_harness",
            )
        )
    return checks


def _call_reference(*, nullable: bool = False) -> list[Column]:
    return [
        Column("call_ref_kind", Text, nullable=nullable),
        Column("call_ref_id", Text, nullable=nullable),
    ]


def _call_ref_kind_check(prefix: str, column: str = "call_ref_kind"):
    kinds = ", ".join(f"{kind!r}" for kind in get_args(CallRefKind))
    return CheckConstraint(f"{column} IN ({kinds})", name=f"ck_{prefix}_{column}")


def _edit_checks(prefix: str) -> list[CheckConstraint]:
    """Checks on the columns that every Fact about one edit shares."""
    return [
        _call_ref_kind_check(prefix),
        CheckConstraint(
            _nullable_non_empty_sql("source_event_id"),
            name=f"ck_{prefix}_source_event_id",
        ),
        CheckConstraint(
            _nullable_non_empty_sql("call_ref_id"), name=f"ck_{prefix}_call_ref_id"
        ),
        # Exact, so padding stays part of the name. Absence is NULL, never ''.
        CheckConstraint("file_path <> ''", name=f"ck_{prefix}_file_path"),
    ]


def _edit_part_columns() -> list[Column]:
    return [
        Column("tool_name", Text),
        Column("operation", Text, nullable=False),
        Column("file_path", Text, nullable=False),
        Column("edit_part_index", BigInteger),
    ]


def _edit_part_checks(prefix: str) -> list[CheckConstraint]:
    return [
        CheckConstraint("tool_name <> ''", name=f"ck_{prefix}_tool_name"),
        CheckConstraint(
            _enum_sql("operation", EditOperation), name=f"ck_{prefix}_operation"
        ),
        CheckConstraint(
            "edit_part_index IS NULL OR edit_part_index >= 0",
            name=f"ck_{prefix}_edit_part_index",
        ),
    ]


@dataclass(frozen=True)
class SessionFactKey:
    """One way that a Session Fact proves its identity (ADR 0003).

    ``applies`` takes any relation's columns, so the UNIQUE index and the lookup
    of a retained row share one rule. ``optional`` names the components whose
    absence is itself equal to another absence. The rule excludes a NULL in the
    others.
    """

    name: str
    columns: tuple[str, ...]
    applies: Callable[[object], object]
    optional: frozenset[str] = frozenset()
    source: bool = False


SESSION_FACT_KEYS: dict[str, tuple[SessionFactKey, ...]] = {}


def _session_fact_keys(table: Table, *keys: SessionFactKey) -> None:
    for key in keys:
        applies = key.applies(table.c)
        Index(
            key.name,
            *(table.c[column] for column in key.columns),
            unique=True,
            postgresql_nulls_not_distinct=bool(key.optional),
            **({} if applies is None else {"postgresql_where": applies}),
        )
    SESSION_FACT_KEYS[table.name] = keys


# A producer's event ID means nothing outside its organization, harness and Session.
_EVENT_SCOPE = ("org_id", "agent_harness", "session_id")


def _source_key(name: str, *parts: str, optional: set[str]) -> SessionFactKey:
    """One event can emit several Facts, which ``parts`` tell apart."""
    return SessionFactKey(
        name,
        (*_EVENT_SCOPE, "source_event_id", *parts),
        lambda c: c.source_event_id.is_not(None),
        optional=frozenset(optional),
        source=True,
    )


def _session_time_index(
    name: str, table: Table, pk: str, time_col: str = "occurred_at"
) -> None:
    Index(name, table.c.org_id, table.c.session_id, table.c[time_col], table.c[pk])
    Index(
        f"ix_{table.name}_session_captured",
        table.c.org_id,
        table.c.session_id,
        table.c.captured_at,
    )


def _pr_table(
    table_name: str,
    ck_prefix: str,
    pk: str,
    extra_cols: list[Column],
    extra_checks: list[CheckConstraint],
) -> Table:
    return Table(
        table_name,
        metadata,
        Column(pk, Text, primary_key=True),
        Column("org_id", Text, nullable=False),
        *_repository_reference(table_name),
        # A deleted contributor fork has no head repository.
        *_repository_reference(table_name, "head_repository", nullable=True),
        Column("repo", Text, nullable=False),
        Column("pr_number", BigInteger, nullable=False),
        Column("head_repo", Text),
        Column("head_ref", Text, nullable=False),
        Column("head_sha", Text, nullable=False),
        Column("base_ref", Text, nullable=False),
        Column("base_sha", Text, nullable=False),
        *extra_cols,
        Column("source_event_id", Text),
        Column("occurred_at", DateTime(timezone=True)),
        Column("captured_at", DateTime(timezone=True), nullable=False),
        CheckConstraint(_non_empty_sql(pk), name=f"ck_{ck_prefix}_{pk}"),
        CheckConstraint(_org_sql(), name=f"ck_{ck_prefix}_org_id"),
        CheckConstraint(_repo_sql(), name=f"ck_{ck_prefix}_repo"),
        CheckConstraint(
            f"pr_number BETWEEN 1 AND {_INT64_MAX}", name=f"ck_{ck_prefix}_pr_number"
        ),
        CheckConstraint(
            _nullable_repo_sql("head_repo"), name=f"ck_{ck_prefix}_head_repo"
        ),
        CheckConstraint(
            "(head_repo IS NULL) = (head_repository_pk IS NULL)",
            name=f"ck_{ck_prefix}_head_repository_complete",
        ),
        CheckConstraint(
            _branch_sql("head_ref", required=True), name=f"ck_{ck_prefix}_head_ref"
        ),
        CheckConstraint(_sha_sql("head_sha"), name=f"ck_{ck_prefix}_head_sha"),
        CheckConstraint(
            _branch_sql("base_ref", required=True), name=f"ck_{ck_prefix}_base_ref"
        ),
        CheckConstraint(_sha_sql("base_sha"), name=f"ck_{ck_prefix}_base_sha"),
        *extra_checks,
        CheckConstraint(
            _nullable_non_empty_sql("source_event_id"),
            name=f"ck_{ck_prefix}_source_event_id",
        ),
    )


# Interned identities, not independently captured Facts (ADR 0001). A row alone
# never establishes that a Repository is visible.
repositories = Table(
    "repositories",
    metadata,
    Column("repository_pk", BigInteger, Identity(always=True), primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("host", Text, nullable=False),
    Column("provider_repository_id", Text, nullable=False),
    UniqueConstraint(
        "org_id",
        "provider",
        "host",
        "provider_repository_id",
        name="uq_repositories_identity",
    ),
    UniqueConstraint("org_id", "repository_pk", name="uq_repositories_org_pk"),
    CheckConstraint(_org_sql(), name="ck_repositories_org_id"),
    CheckConstraint(
        _enum_sql("provider", ForgeProvider), name="ck_repositories_provider"
    ),
    CheckConstraint(
        _host_sql("host"),
        name="ck_repositories_host",
    ),
    CheckConstraint(
        "provider_repository_id ~ '^[1-9][0-9]{0,19}$'",
        name="ck_repositories_provider_repository_id",
    ),
)

sessions = Table(
    "sessions",
    metadata,
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    PrimaryKeyConstraint("org_id", "session_id", name="pk_sessions"),
    CheckConstraint(_org_sql(), name="ck_sessions_org_id"),
    CheckConstraint(_non_empty_sql("session_id"), name="ck_sessions_session_id"),
)

inference_calls = Table(
    "inference_calls",
    metadata,
    Column("inference_call_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("gateway_provider", Text, nullable=False),
    Column("actor_kind", Text, nullable=False, server_default="human"),
    Column("agent_id", Text),
    Column("upstream_response_id", Text),
    Column("degradation_counts", JSON, nullable=False, server_default="{}"),
    CheckConstraint(
        "actor_kind IN ('human','fleet_agent') AND (actor_kind = 'fleet_agent') = (agent_id IS NOT NULL)",
        name="ck_inference_calls_actor",
    ),
    CheckConstraint(
        _nullable_non_empty_sql("agent_id"), name="ck_inference_calls_agent_id"
    ),
    CheckConstraint(
        _nullable_non_empty_sql("upstream_response_id"),
        name="ck_inference_calls_upstream_response_id",
    ),
    CheckConstraint(
        "json_typeof(degradation_counts) = 'object'",
        name="ck_inference_calls_degradation_counts",
    ),
    Column("model_provider", Text),
    Column("model", Text),
    Column("input_messages", JSON, nullable=False),
    Column("output_messages", JSON, nullable=False),
    Column("input_tokens", BigInteger),
    Column("output_tokens", BigInteger),
    Column("duration_ms", BigInteger),
    Column("model_call_id", Text),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *(
        _content_bytes(column)
        for column in ("input_messages", "output_messages", "raw")
    ),
    *_session_fact_checks("inference_calls", "inference_call_id"),
    CheckConstraint(
        _enum_sql("gateway_provider", GatewayProvider),
        name="ck_inference_calls_gateway_provider",
    ),
    CheckConstraint(
        "(input_tokens IS NULL OR input_tokens >= 0) AND "
        "(output_tokens IS NULL OR output_tokens >= 0) AND "
        "(duration_ms IS NULL OR duration_ms >= 0)",
        name="ck_inference_calls_usage",
    ),
    CheckConstraint(
        _nullable_non_empty_sql("model_call_id"),
        name="ck_inference_calls_model_call_id",
    ),
)
# The gateway assigns the ID. Two Sessions can carry the same one.
Index(
    "uq_inference_calls_model_call",
    inference_calls.c.org_id,
    inference_calls.c.session_id,
    inference_calls.c.gateway_provider,
    inference_calls.c.model_call_id,
    unique=True,
    postgresql_where=inference_calls.c.model_call_id.is_not(None),
)
Index(
    "ix_inference_calls_org_time",
    inference_calls.c.org_id,
    inference_calls.c.observed_at,
)
Index(
    "ix_inference_calls_org_captured",
    inference_calls.c.org_id,
    inference_calls.c.captured_at,
)
_session_time_index(
    "ix_inference_calls_session_time",
    inference_calls,
    "inference_call_id",
    "observed_at",
)

# Physical copies of canonical identifiers, not independently captured Facts.
inference_call_aliases = Table(
    "inference_call_aliases",
    metadata,
    Column(
        "inference_call_id",
        Text,
        ForeignKey("inference_calls.inference_call_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("ordinal", BigInteger, nullable=False),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("alias_kind", Text, nullable=False),
    Column("call_ref_id", Text, nullable=False),
    PrimaryKeyConstraint(
        "inference_call_id", "ordinal", name="pk_inference_call_aliases"
    ),
    CheckConstraint("ordinal >= 0", name="ck_inference_call_aliases_ordinal"),
    CheckConstraint(_org_sql(), name="ck_inference_call_aliases_org_id"),
    CheckConstraint(
        _non_empty_sql("session_id"), name="ck_inference_call_aliases_session_id"
    ),
    _call_ref_kind_check("inference_call_aliases", "alias_kind"),
    CheckConstraint(
        _non_empty_sql("call_ref_id"), name="ck_inference_call_aliases_call_ref_id"
    ),
)
# Neither ID has a length ceiling, and a B-tree entry stops at 2,704 bytes. A
# hash entry fits every ID. Equality on the array still decides each match.
Index(
    "ix_inference_call_aliases_lookup",
    Grouping(
        array(
            [
                inference_call_aliases.c.org_id,
                inference_call_aliases.c.session_id,
                inference_call_aliases.c.alias_kind,
                inference_call_aliases.c.call_ref_id,
            ]
        )
    ),
    postgresql_using="hash",
)

developer_decisions = Table(
    "developer_decisions",
    metadata,
    Column("decision_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("agent_harness", Text, nullable=False),
    Column("source_event_id", Text),
    Column("verdict_kind", Text, nullable=False),
    Column("interaction_mode", Text, nullable=False),
    Column("file_path", Text),
    Column("tool_name", Text),
    Column("commit_sha", Text),
    *_call_reference(nullable=True),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *_session_fact_checks("decisions", "decision_id", with_harness=True),
    *_edit_checks("decisions"),
    CheckConstraint(
        "(call_ref_kind IS NULL) = (call_ref_id IS NULL)",
        name="ck_decisions_call_ref_complete",
    ),
    CheckConstraint(
        _enum_sql("verdict_kind", DecisionVerdictKind),
        name="ck_decisions_verdict_kind",
    ),
    CheckConstraint("tool_name <> ''", name="ck_decisions_tool_name"),
    CheckConstraint(
        _enum_sql("interaction_mode", InteractionMode),
        name="ck_decisions_interaction_mode",
    ),
    CheckConstraint(
        f"commit_sha IS NULL OR ({_sha_sql('commit_sha')})",
        name="ck_decisions_commit_sha",
    ),
)
_session_fact_keys(
    developer_decisions,
    _source_key("uq_decisions_source", "file_path", optional={"file_path"}),
    # One instant holds one verdict on a named call or file.
    SessionFactKey(
        "uq_decisions_timed",
        (
            *_EVENT_SCOPE,
            "occurred_at",
            "call_ref_kind",
            "call_ref_id",
            "file_path",
            "verdict_kind",
            "interaction_mode",
        ),
        lambda c: and_(
            c.source_event_id.is_(None),
            c.occurred_at.is_not(None),
            or_(c.call_ref_id.is_not(None), c.file_path.is_not(None)),
        ),
        optional=frozenset({"call_ref_kind", "call_ref_id", "file_path"}),
    ),
    # A tool call applies its change to a file once, so it needs no time. A
    # person can answer twice, so an untimed gesture has no key.
    SessionFactKey(
        "uq_decisions_applied",
        (*_EVENT_SCOPE, "call_ref_id", "file_path"),
        lambda c: and_(
            c.source_event_id.is_(None),
            c.occurred_at.is_(None),
            c.call_ref_kind == "tool_call",
            c.verdict_kind == DecisionVerdictKind.IMPLICIT_APPLY.value,
        ),
        optional=frozenset({"file_path"}),
    ),
)
_session_time_index("ix_decisions_session_time", developer_decisions, "decision_id")

edit_observations = Table(
    "edit_observations",
    metadata,
    Column("observation_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("agent_harness", Text, nullable=False),
    Column("source_event_id", Text),
    *_call_reference(),
    *_edit_part_columns(),
    Column("applied_text", Text, nullable=False),
    Column("removed_text", Text),
    Column("context_before", Text),
    Column("context_after", Text),
    Column("context_coverage", Text, nullable=False),
    Column("observed_file_text", Text, nullable=False),
    Column("external_lines_added", BigInteger),
    Column("external_lines_removed", BigInteger),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("observed_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *_session_fact_checks("edit_observations", "observation_id", with_harness=True),
    *_edit_checks("edit_observations"),
    *_edit_part_checks("edit_observations"),
    CheckConstraint(
        "CASE context_coverage "
        "WHEN 'complete' THEN num_nulls(context_before, context_after) = 0 "
        "WHEN 'partial' THEN num_nulls(context_before, context_after) < 2 "
        "WHEN 'unknown' THEN num_nulls(context_before, context_after) = 2 "
        "ELSE false END",
        name="ck_edit_observations_context_coverage",
    ),
    CheckConstraint(
        "(external_lines_added IS NULL OR external_lines_added >= 0) AND "
        "(external_lines_removed IS NULL OR external_lines_removed >= 0)",
        name="ck_edit_observations_external_counts",
    ),
)
_session_fact_keys(
    edit_observations,
    _source_key(
        "uq_edit_observations_source",
        "file_path",
        "edit_part_index",
        optional={"edit_part_index"},
    ),
    # One read of the file per edit part and instant. A producer that sends no
    # ``observed_at`` claims a single observation of each part.
    SessionFactKey(
        "uq_edit_observations_snapshot",
        (
            *_EVENT_SCOPE,
            "call_ref_kind",
            "call_ref_id",
            "file_path",
            "edit_part_index",
            "observed_at",
        ),
        lambda c: c.source_event_id.is_(None),
        optional=frozenset({"edit_part_index", "observed_at"}),
    ),
)
_session_time_index(
    "ix_edit_observations_session_time", edit_observations, "observation_id"
)

rejected_edits = Table(
    "rejected_edits",
    metadata,
    Column("rejection_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("agent_harness", Text, nullable=False),
    Column("source_event_id", Text),
    *_call_reference(),
    *_edit_part_columns(),
    Column("removed_text", Text),
    Column("context_before", Text),
    Column("context_after", Text),
    Column("context_coverage", Text, nullable=False),
    Column("proposed", Text, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *_session_fact_checks("rejected_edits", "rejection_id", with_harness=True),
    *_edit_checks("rejected_edits"),
    *_edit_part_checks("rejected_edits"),
    CheckConstraint(
        "CASE context_coverage "
        "WHEN 'complete' THEN num_nulls(context_before, context_after) = 0 "
        "WHEN 'partial' THEN num_nulls(context_before, context_after) < 2 "
        "WHEN 'unknown' THEN num_nulls(context_before, context_after) = 2 "
        "ELSE false END",
        name="ck_rejected_edits_context_coverage",
    ),
)
_session_fact_keys(
    rejected_edits,
    _source_key(
        "uq_rejected_edits_source",
        "file_path",
        "edit_part_index",
        optional={"edit_part_index"},
    ),
    # A call proposes each of its parts once.
    SessionFactKey(
        "uq_rejected_edits_part",
        (
            *_EVENT_SCOPE,
            "call_ref_kind",
            "call_ref_id",
            "file_path",
            "edit_part_index",
        ),
        lambda c: c.source_event_id.is_(None),
        optional=frozenset({"edit_part_index"}),
    ),
)
_session_time_index("ix_rejected_edits_session_time", rejected_edits, "rejection_id")

vendor_retention_observations = Table(
    "vendor_retention_observations",
    metadata,
    Column("retention_observation_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("agent_harness", Text, nullable=False),
    Column("source_event_id", Text),
    *_call_reference(),
    Column("file_path", Text, nullable=False),
    Column("observation_delay_ms", BigInteger),
    Column("metric_kind", Text, nullable=False),
    Column("score", Float, nullable=False),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *_session_fact_checks(
        "vendor_retention", "retention_observation_id", with_harness=True
    ),
    *_edit_checks("vendor_retention"),
    CheckConstraint(
        _enum_sql("metric_kind", VendorRetentionMetric),
        name="ck_vendor_retention_metric_kind",
    ),
    CheckConstraint("score BETWEEN 0.0 AND 1.0", name="ck_vendor_retention_score"),
    CheckConstraint(
        "observation_delay_ms IS NULL OR observation_delay_ms >= 0",
        name="ck_vendor_retention_observation_delay_ms",
    ),
)
_session_fact_keys(
    vendor_retention_observations,
    _source_key(
        "uq_vendor_retention_source",
        "file_path",
        "metric_kind",
        "observation_delay_ms",
        optional={"observation_delay_ms"},
    ),
    # Two edits of one file can share a call and a window, so only the event
    # time proves one measurement. Without it, each delivery is a new Fact.
    SessionFactKey(
        "uq_vendor_retention_window",
        (
            *_EVENT_SCOPE,
            "occurred_at",
            "call_ref_kind",
            "call_ref_id",
            "file_path",
            "metric_kind",
            "observation_delay_ms",
        ),
        lambda c: and_(c.source_event_id.is_(None), c.occurred_at.is_not(None)),
        optional=frozenset({"observation_delay_ms"}),
    ),
)
_session_time_index(
    "ix_vendor_retention_session_time",
    vendor_retention_observations,
    "retention_observation_id",
)

tool_call_observations = Table(
    "tool_call_observations",
    metadata,
    Column("observation_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("agent_harness", Text, nullable=False),
    Column("client_id", Text, nullable=False),
    _attestation(),
    Column("phase", Text, nullable=False),
    Column("tool_name", Text, nullable=False),
    *_call_reference(nullable=True),
    Column("verdict_kind", Text),
    Column("file_paths", ARRAY(Text), nullable=False),
    Column("tool_input", Text),
    Column("tool_input_sha256", Text),
    Column("submicrosecond_ns", BigInteger, nullable=False),
    CheckConstraint(
        "submicrosecond_ns BETWEEN 0 AND 999 AND (occurred_at IS NOT NULL OR submicrosecond_ns = 0)",
        name="ck_tool_calls_submicrosecond",
    ),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *_session_fact_checks("tool_calls", "observation_id", with_harness=True),
    _attestation_check("tool_calls"),
    _call_ref_kind_check("tool_calls"),
    CheckConstraint(_non_empty_sql("client_id"), name="ck_tool_calls_client_id"),
    CheckConstraint(
        _nullable_non_empty_sql("call_ref_id"), name="ck_tool_calls_call_ref_id"
    ),
    CheckConstraint(
        "(call_ref_kind IS NULL) = (call_ref_id IS NULL)",
        name="ck_tool_calls_call_ref_complete",
    ),
    CheckConstraint("tool_name <> ''", name="ck_tool_calls_tool_name"),
    CheckConstraint(_enum_sql("phase", ToolCallPhase), name="ck_tool_calls_phase"),
    CheckConstraint(
        _enum_sql("verdict_kind", DecisionVerdictKind),
        name="ck_tool_calls_verdict_kind",
    ),
    CheckConstraint(
        "CASE phase WHEN 'decision' THEN verdict_kind IS NOT NULL "
        "AND occurred_at IS NOT NULL AND cardinality(file_paths) = 0 "
        "AND tool_input IS NULL "
        "ELSE verdict_kind IS NULL AND call_ref_id IS NOT NULL END",
        name="ck_tool_calls_half",
    ),
    CheckConstraint(
        "array_position(file_paths, NULL) IS NULL "
        "AND array_position(file_paths, '') IS NULL",
        name="ck_tool_calls_file_paths",
    ),
    CheckConstraint(
        "(tool_input IS NULL) = (tool_input_sha256 IS NULL) "
        "AND (tool_input_sha256 IS NULL OR tool_input_sha256 ~ '^[0-9a-f]{64}$')",
        name="ck_tool_calls_tool_input_sha256",
    ),
)
# Halves from two credentials stay apart, so neither can suppress the other.
_TOOL_CALL_SCOPE = (
    *_EVENT_SCOPE,
    "client_id",
    "attestation",
    "tool_name",
    "call_ref_kind",
    "call_ref_id",
    "user_id",
    "occurred_at",
    "submicrosecond_ns",
)
_session_fact_keys(
    tool_call_observations,
    # One instant holds one verdict of each kind on a named call.
    SessionFactKey(
        "uq_tool_calls_decision",
        (*_TOOL_CALL_SCOPE, "verdict_kind"),
        lambda c: and_(
            c.phase == ToolCallPhase.DECISION.value, c.call_ref_id.is_not(None)
        ),
        optional=frozenset({"user_id"}),
    ),
    # The digest keeps contradictory results apart. It never merges two events
    # that the other fields don't already identify.
    SessionFactKey(
        "uq_tool_calls_result",
        (*_TOOL_CALL_SCOPE, "tool_input_sha256"),
        lambda c: and_(
            c.phase == ToolCallPhase.RESULT.value, c.occurred_at.is_not(None)
        ),
        optional=frozenset({"user_id", "tool_input_sha256"}),
    ),
)
_session_time_index(
    "ix_tool_calls_session_time", tool_call_observations, "observation_id"
)

retry_linkages = Table(
    "retry_linkages",
    metadata,
    Column("retry_linkage_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("user_id", Text),
    Column("agent_harness", Text, nullable=False),
    Column("file_path", Text, nullable=False),
    Column("tool_name", Text, nullable=False),
    Column("rejected_call_id", Text, nullable=False),
    Column("accepted_call_id", Text, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    *_session_fact_checks("retry_linkages", "retry_linkage_id", with_harness=True),
    CheckConstraint(_non_empty_sql("file_path"), name="ck_retry_linkages_file_path"),
    CheckConstraint(_non_empty_sql("tool_name"), name="ck_retry_linkages_tool_name"),
    CheckConstraint(
        _non_empty_sql("rejected_call_id"), name="ck_retry_linkages_rejected_call_id"
    ),
    CheckConstraint(
        _non_empty_sql("accepted_call_id"), name="ck_retry_linkages_accepted_call_id"
    ),
    CheckConstraint(
        "rejected_call_id <> accepted_call_id",
        name="ck_retry_linkages_distinct_calls",
    ),
)
_session_fact_keys(
    retry_linkages,
    # The two calls are the linkage, so it needs no time and no event ID.
    SessionFactKey(
        "uq_retry_linkages_calls",
        (
            *_EVENT_SCOPE,
            "tool_name",
            "file_path",
            "rejected_call_id",
            "accepted_call_id",
        ),
        lambda c: None,
    ),
)
_session_time_index(
    "ix_retry_linkages_session_time", retry_linkages, "retry_linkage_id"
)

compute_allocations = Table(
    "compute_allocations",
    metadata,
    Column("allocation_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("allocation_source", Text, nullable=False),
    Column("cpu_millicores", BigInteger),
    Column("memory_bytes", BigInteger),
    Column("allocation_seq", BigInteger),
    _attestation(),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    *_session_fact_checks("compute_allocations", "allocation_id", with_user=False),
    CheckConstraint(
        _enum_sql("allocation_source", ComputeAllocationSource),
        name="ck_compute_allocations_allocation_source",
    ),
    CheckConstraint(
        "cpu_millicores IS NULL OR cpu_millicores >= 1",
        name="ck_compute_allocations_cpu_millicores",
    ),
    CheckConstraint(
        "memory_bytes IS NULL OR memory_bytes >= 1",
        name="ck_compute_allocations_memory_bytes",
    ),
    CheckConstraint(
        "allocation_seq IS NULL OR allocation_seq >= 0",
        name="ck_compute_allocations_allocation_seq",
    ),
    _attestation_check("compute_allocations"),
    CheckConstraint(
        "cpu_millicores IS NOT NULL OR memory_bytes IS NOT NULL",
        name="ck_compute_allocations_limit_present",
    ),
)
Index(
    "uq_compute_allocations_natural",
    compute_allocations.c.org_id,
    compute_allocations.c.session_id,
    compute_allocations.c.occurred_at,
    compute_allocations.c.allocation_seq,
    compute_allocations.c.allocation_source,
    compute_allocations.c.cpu_millicores,
    compute_allocations.c.memory_bytes,
    compute_allocations.c.attestation,
    unique=True,
    postgresql_nulls_not_distinct=True,
)
_session_time_index(
    "ix_compute_allocations_session_time", compute_allocations, "allocation_id"
)

ci_outcomes = Table(
    "ci_outcomes",
    metadata,
    Column("outcome_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    *_repository_reference("ci_outcomes"),
    Column("provider", Text, nullable=False),
    Column("run_id", Text, nullable=False),
    Column("run_attempt", BigInteger),
    Column("ci_instance_host", Text),
    Column("repo", Text),
    Column("commit_sha", Text, nullable=False),
    Column("branch", Text, nullable=False),
    Column("result", Text, nullable=False),
    Column("workflow_name", Text, nullable=False),
    Column("workflow_id", Text),
    Column("workflow_path", Text),
    Column("run_url", Text),
    Column("provider_result", Text),
    Column("error_type", Text),
    Column("reason", Text),
    Column("source_event_type", Text),
    Column("source_spec_version", Text),
    Column("source_event_id", Text),
    Column("pr_numbers", ARRAY(BigInteger), nullable=False, server_default="{}"),
    _attestation(),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("raw", JSON, nullable=False),
    _transformations(),
    CheckConstraint(_non_empty_sql("outcome_id"), name="ck_ci_outcomes_outcome_id"),
    CheckConstraint(_org_sql(), name="ck_ci_outcomes_org_id"),
    CheckConstraint(_enum_sql("provider", CIProvider), name="ck_ci_outcomes_provider"),
    CheckConstraint(_non_empty_sql("run_id"), name="ck_ci_outcomes_run_id"),
    CheckConstraint(
        f"run_attempt IS NULL OR run_attempt BETWEEN 1 AND {_INT64_MAX}",
        name="ck_ci_outcomes_run_attempt",
    ),
    CheckConstraint(_nullable_repo_sql(), name="ck_ci_outcomes_repo"),
    CheckConstraint(_sha_sql("commit_sha"), name="ck_ci_outcomes_commit_sha"),
    CheckConstraint(_branch_sql("branch"), name="ck_ci_outcomes_branch"),
    CheckConstraint(_enum_sql("result", CIResult), name="ck_ci_outcomes_result"),
    CheckConstraint(
        _nullable_non_empty_sql("workflow_id"), name="ck_ci_outcomes_workflow_id"
    ),
    CheckConstraint(
        _nullable_non_empty_sql("source_event_id"),
        name="ck_ci_outcomes_source_event_id",
    ),
    CheckConstraint(
        "0 < ALL (pr_numbers) AND array_position(pr_numbers, NULL) IS NULL",
        name="ck_ci_outcomes_pr_numbers",
    ),
    CheckConstraint(
        f"ci_instance_host IS NULL OR ({_host_sql('ci_instance_host')})",
        name="ck_ci_outcomes_ci_instance_host",
    ),
    *(
        CheckConstraint(
            _nullable_non_empty_sql(column), name=f"ck_ci_outcomes_{column}"
        )
        for column in (
            "run_url",
            "provider_result",
            "error_type",
            "source_event_type",
            "source_spec_version",
        )
    ),
    CheckConstraint(
        f"reason IS NULL OR char_length(reason) <= {CI_REASON_MAX_LENGTH}",
        name="ck_ci_outcomes_reason",
    ),
    _attestation_check("ci_outcomes"),
)
Index(
    "uq_ci_run",
    ci_outcomes.c.org_id,
    ci_outcomes.c.provider,
    ci_outcomes.c.ci_instance_host,
    ci_outcomes.c.repository_pk,
    ci_outcomes.c.run_id,
    ci_outcomes.c.run_attempt,
    ci_outcomes.c.attestation,
    unique=True,
    postgresql_nulls_not_distinct=True,
)
# One run belongs to one Repository in a forge, so claims are read across them.
Index("ix_ci_org_run", ci_outcomes.c.org_id, ci_outcomes.c.run_id)
Index("ix_ci_org_commit", ci_outcomes.c.org_id, ci_outcomes.c.commit_sha)
Index(
    "ix_ci_failure_lookup",
    ci_outcomes.c.org_id,
    ci_outcomes.c.repository_pk,
    ci_outcomes.c.result,
    ci_outcomes.c.captured_at,
    ci_outcomes.c.outcome_id,
)
Index(
    "ix_ci_repo_commit",
    ci_outcomes.c.org_id,
    ci_outcomes.c.repository_pk,
    ci_outcomes.c.commit_sha,
    ci_outcomes.c.captured_at,
    ci_outcomes.c.outcome_id,
)
Index(
    "ix_ci_outcomes_org_time",
    ci_outcomes.c.org_id,
    ci_outcomes.c.captured_at,
    ci_outcomes.c.outcome_id,
)

pushes = Table(
    "pushes",
    metadata,
    Column("push_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    *_repository_reference("pushes"),
    Column("repo", Text),
    Column("clone_url", Text, nullable=False),
    Column("ref", Text, nullable=False),
    Column("before_sha", Text),
    Column("after_sha", Text, nullable=False),
    Column("forced", Boolean, nullable=False),
    Column("commit_coverage", Text, nullable=False),
    Column("declared_commit_count", BigInteger),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    _transformations(),
    CheckConstraint(_non_empty_sql("push_id"), name="ck_pushes_push_id"),
    CheckConstraint(_org_sql(), name="ck_pushes_org_id"),
    CheckConstraint(_nullable_repo_sql(), name="ck_pushes_repo"),
    CheckConstraint(_non_empty_sql("ref"), name="ck_pushes_ref"),
    CheckConstraint(
        f"before_sha IS NULL OR ({_sha_sql('before_sha')} AND before_sha !~ '^0+$')",
        name="ck_pushes_before_sha",
    ),
    CheckConstraint(
        _enum_sql("commit_coverage", PushCommitCoverage),
        name="ck_pushes_commit_coverage",
    ),
    CheckConstraint(
        "declared_commit_count IS NULL OR declared_commit_count >= 0",
        name="ck_pushes_declared_commit_count",
    ),
    # The parent key that push_commits references.
    UniqueConstraint(
        "org_id", "repository_pk", "push_id", name="uq_pushes_org_repository_push"
    ),
    CheckConstraint(_sha_sql("after_sha"), name="ck_pushes_after_sha"),
)
Index(
    "uq_pushes_natural",
    pushes.c.org_id,
    pushes.c.repository_pk,
    pushes.c.ref,
    pushes.c.before_sha,
    pushes.c.after_sha,
    unique=True,
    postgresql_nulls_not_distinct=True,
)
Index(
    "ix_pushes_repo_after",
    pushes.c.org_id,
    pushes.c.repository_pk,
    pushes.c.after_sha,
    pushes.c.captured_at,
    pushes.c.push_id,
)
Index("ix_pushes_org_time", pushes.c.org_id, pushes.c.captured_at, pushes.c.push_id)

# Physical members of a Push's captured commit list, not separate Facts.
push_commits = Table(
    "push_commits",
    metadata,
    Column("org_id", Text, nullable=False),
    Column("repository_pk", BigInteger, nullable=False),
    Column("push_id", Text, nullable=False),
    Column("ordinal", BigInteger, nullable=False),
    Column("commit_sha", Text, nullable=False),
    PrimaryKeyConstraint(
        "org_id", "repository_pk", "push_id", "ordinal", name="pk_push_commits"
    ),
    ForeignKeyConstraint(
        ["org_id", "repository_pk", "push_id"],
        ["pushes.org_id", "pushes.repository_pk", "pushes.push_id"],
        name="fk_push_commits_push",
    ),
    CheckConstraint("ordinal >= 0", name="ck_push_commits_ordinal"),
    CheckConstraint(_sha_sql("commit_sha"), name="ck_push_commits_commit_sha"),
)
Index(
    "ix_push_commits_commit",
    push_commits.c.org_id,
    push_commits.c.repository_pk,
    push_commits.c.commit_sha,
)

session_commit_observations = Table(
    "session_commit_observations",
    metadata,
    Column("observation_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    *_repository_reference("session_commit_observations"),
    Column("repo", Text, nullable=False),
    Column("commit_sha", Text, nullable=False),
    Column("session_id", Text, nullable=False),
    _attestation(),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        _non_empty_sql("observation_id"),
        name="ck_session_commit_observations_observation_id",
    ),
    CheckConstraint(_org_sql(), name="ck_session_commit_observations_org_id"),
    CheckConstraint(_repo_sql(), name="ck_session_commit_observations_repo"),
    CheckConstraint(
        _sha_sql("commit_sha"), name="ck_session_commit_observations_commit_sha"
    ),
    CheckConstraint(
        _non_empty_sql("session_id"), name="ck_session_commit_observations_session_id"
    ),
    _attestation_check("session_commit_observations"),
)
Index(
    "uq_session_commit_observations_edge",
    session_commit_observations.c.org_id,
    session_commit_observations.c.repository_pk,
    session_commit_observations.c.commit_sha,
    session_commit_observations.c.session_id,
    session_commit_observations.c.attestation,
    unique=True,
)
Index(
    "ix_session_commit_observations_as_of",
    session_commit_observations.c.org_id,
    session_commit_observations.c.captured_at,
    session_commit_observations.c.observation_id,
)
Index(
    "ix_session_commit_observations_org_session_time",
    session_commit_observations.c.org_id,
    session_commit_observations.c.session_id,
    session_commit_observations.c.captured_at,
)
Index(
    "ix_session_commit_observations_org_commit",
    session_commit_observations.c.org_id,
    session_commit_observations.c.commit_sha,
)

pull_request_merges = _pr_table(
    "pull_request_merges",
    "pr_merges",
    "merge_id",
    [
        Column("merge_commit_sha", Text, nullable=False),
        Column("merged_at", DateTime(timezone=True), nullable=False),
    ],
    [
        CheckConstraint(
            _sha_sql("merge_commit_sha"), name="ck_pr_merges_merge_commit_sha"
        )
    ],
)
Index(
    "uq_pull_request_merges_natural",
    pull_request_merges.c.org_id,
    pull_request_merges.c.repository_pk,
    pull_request_merges.c.pr_number,
    unique=True,
)
Index(
    "ix_pull_request_merges_org_repo",
    pull_request_merges.c.org_id,
    pull_request_merges.c.repository_pk,
    pull_request_merges.c.merged_at,
)

pull_request_revisions = _pr_table(
    "pull_request_revisions",
    "pr_revisions",
    "revision_id",
    [Column("previous_head_sha", Text)],
    [
        CheckConstraint(
            f"previous_head_sha IS NULL OR ({_sha_sql('previous_head_sha')})",
            name="ck_pr_revisions_previous_head_sha",
        )
    ],
)
Index(
    "uq_pull_request_revisions_natural",
    pull_request_revisions.c.org_id,
    pull_request_revisions.c.repository_pk,
    pull_request_revisions.c.pr_number,
    pull_request_revisions.c.head_sha,
    pull_request_revisions.c.base_sha,
    unique=True,
)
Index(
    "ix_pull_request_revisions_org_repo_pr",
    pull_request_revisions.c.org_id,
    pull_request_revisions.c.repository_pk,
    pull_request_revisions.c.pr_number,
)

repository_renames = Table(
    "repository_renames",
    metadata,
    Column("rename_id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    *_repository_reference("repository_renames"),
    Column("old_repo", Text, nullable=False),
    Column("new_repo", Text, nullable=False),
    Column("source_event_id", Text),
    Column("occurred_at", DateTime(timezone=True)),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        _non_empty_sql("rename_id"), name="ck_repository_renames_rename_id"
    ),
    CheckConstraint(_org_sql(), name="ck_repository_renames_org_id"),
    CheckConstraint(_repo_sql("old_repo"), name="ck_repository_renames_old_repo"),
    CheckConstraint(_repo_sql("new_repo"), name="ck_repository_renames_new_repo"),
    CheckConstraint(
        "old_repo <> new_repo", name="ck_repository_renames_distinct_names"
    ),
    CheckConstraint(
        _nullable_non_empty_sql("source_event_id"),
        name="ck_repository_renames_source_event_id",
    ),
)
Index(
    "uq_repository_renames_delivery",
    repository_renames.c.org_id,
    repository_renames.c.repository_pk,
    repository_renames.c.source_event_id,
    unique=True,
    postgresql_where=repository_renames.c.source_event_id.is_not(None),
)
Index(
    "ix_repository_renames_as_of",
    repository_renames.c.org_id,
    repository_renames.c.captured_at,
    repository_renames.c.rename_id,
)

# Selected identities and reused names read their evidence through these.
Index(
    "ix_repository_renames_org_delivery",
    repository_renames.c.org_id,
    repository_renames.c.source_event_id,
    postgresql_where=repository_renames.c.source_event_id.is_not(None),
)
Index(
    "ix_repository_renames_repository",
    repository_renames.c.org_id,
    repository_renames.c.repository_pk,
)
for _table in (pull_request_merges, pull_request_revisions):
    Index(
        f"ix_{_table.name}_head_repository",
        _table.c.org_id,
        _table.c.head_repository_pk,
    )
for _table, _names in (
    (ci_outcomes, ("repo",)),
    (pushes, ("repo",)),
    (session_commit_observations, ("repo",)),
    (pull_request_merges, ("repo", "head_repo")),
    (pull_request_revisions, ("repo", "head_repo")),
    (repository_renames, ("old_repo", "new_repo")),
):
    for _name in _names:
        Index(f"ix_{_table.name}_{_name}", _table.c.org_id, _table.c[_name])

fact_quarantine = Table(
    "fact_quarantine",
    metadata,
    Column(
        "quarantine_revision",
        BigInteger,
        Identity(always=True),
        primary_key=True,
    ),
    Column("quarantine_id", Text, nullable=False),
    Column("org_id", Text, nullable=False),
    Column("fact_table", Text, nullable=False),
    Column("fact_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("reason", Text, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("quarantine_id", name="uq_quarantine_id"),
    CheckConstraint(
        _non_empty_sql("quarantine_id"), name="ck_quarantine_quarantine_id"
    ),
    CheckConstraint(_org_sql(), name="ck_quarantine_org_id"),
    CheckConstraint(_enum_sql("fact_table", FactTable), name="ck_quarantine_table"),
    CheckConstraint(_non_empty_sql("fact_id"), name="ck_quarantine_fact_id"),
    CheckConstraint(_enum_sql("action", QuarantineAction), name="ck_quarantine_action"),
    CheckConstraint(f"btrim(reason, {_TRIM_CHARS}) <> ''", name="ck_quarantine_reason"),
)
Index(
    "ix_quarantine_fact",
    fact_quarantine.c.org_id,
    fact_quarantine.c.fact_table,
    fact_quarantine.c.fact_id,
    fact_quarantine.c.quarantine_revision,
)
