# SPDX-License-Identifier: AGPL-3.0-or-later
"""Native JSON, uniform clocks, attestation and Push coverage (ADR 0032).

Revision ID: 0019_fact_clocks_attestation
Revises: 0018_repository_interning

Existing rows lack a receipt time, a verified source and an audit of what
capture changed. None of these can be recovered, so the migration refuses a
database that contains any Fact, Session, or Quarantine record before it
changes a table. Start from a fresh database (see ``docs/operate/maintain.md``).
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import Connection, exists, literal, select, table as sql_table, text

from sediment_core.postgres_migrations import MigrationError

revision = "0019_fact_clocks_attestation"
down_revision = "0018_repository_interning"
branch_labels = None
depends_on = None

_POPULATED_TABLES = (
    "ci_outcomes",
    "compute_allocations",
    "developer_decisions",
    "edit_observations",
    "fact_quarantine",
    "inference_calls",
    "pull_request_merges",
    "pull_request_revisions",
    "pushes",
    "rejected_edits",
    "repository_renames",
    "retry_linkages",
    "session_commit_observations",
    "sessions",
)
_ATTESTATIONS = (
    "'client_self_asserted', 'gateway', 'ci_integration', 'platform', 'forge_hmac'"
)
_TRIM = r"E' \t\n\r'"


def _native_json(table: str, *columns: str) -> str:
    changes = ", ".join(
        f"ALTER COLUMN {column} TYPE JSON USING {column}::json" for column in columns
    )
    return (
        f"ALTER TABLE {table} {changes}, "
        "ADD COLUMN ingest_transformations JSON NOT NULL DEFAULT '[]'"
    )


def _attestation(table: str) -> str:
    return (
        f"ALTER TABLE {table} ADD COLUMN attestation TEXT NOT NULL, "
        f"ADD CONSTRAINT ck_{table}_attestation "
        f"CHECK (attestation IN ({_ATTESTATIONS}))"
    )


def _optional_text_check(column: str) -> str:
    return (
        f"ALTER TABLE ci_outcomes ADD CONSTRAINT ck_ci_outcomes_{column} CHECK "
        f"({column} IS NULL OR ({column} <> '' AND {column} = btrim({column}, {_TRIM})))"
    )


_STATEMENTS = (
    # The JSON Schemas own payload versions. Dropping the column drops its check.
    *(
        f"ALTER TABLE {table} DROP COLUMN schema_version"
        for table in (
            "inference_calls",
            "ci_outcomes",
            "pushes",
            "session_commit_observations",
            "pull_request_merges",
            "pull_request_revisions",
            "repository_renames",
        )
    ),
    _native_json("inference_calls", "input_messages", "output_messages", "raw"),
    # Capacity checks read these lengths without decompressing the content.
    *(
        f"ALTER TABLE inference_calls ADD COLUMN {column}_bytes BIGINT NOT NULL "
        f"GENERATED ALWAYS AS (octet_length({column}::text)) STORED"
        for column in ("input_messages", "output_messages", "raw")
    ),
    *(
        _native_json(table, "raw")
        for table in (
            "developer_decisions",
            "edit_observations",
            "rejected_edits",
            "retry_linkages",
            "ci_outcomes",
        )
    ),
    *(
        f"ALTER TABLE {table} ADD COLUMN occurred_at TIMESTAMP WITH TIME ZONE"
        for table in (
            "inference_calls",
            "ci_outcomes",
            "pushes",
            "session_commit_observations",
            "pull_request_merges",
            "pull_request_revisions",
        )
    ),
    "ALTER TABLE inference_calls "
    "ADD COLUMN captured_at TIMESTAMP WITH TIME ZONE NOT NULL",
    "CREATE INDEX ix_inference_calls_org_captured "
    "ON inference_calls (org_id, captured_at)",
    *(
        _attestation(table)
        for table in (
            "ci_outcomes",
            "compute_allocations",
            "session_commit_observations",
        )
    ),
    # Restore the checks that revision 0009 dropped for encoded text.
    *(
        _optional_text_check(column)
        for column in (
            "run_url",
            "provider_result",
            "error_type",
            "source_event_type",
            "source_spec_version",
        )
    ),
    "ALTER TABLE ci_outcomes ADD CONSTRAINT ck_ci_outcomes_reason "
    "CHECK (reason IS NULL OR char_length(reason) <= 4096)",
    "ALTER TABLE fact_quarantine ADD CONSTRAINT ck_quarantine_reason "
    f"CHECK (btrim(reason, {_TRIM}) <> '')",
    r"""
    ALTER TABLE ci_outcomes
        DROP COLUMN pr_number,
        ADD COLUMN pr_numbers BIGINT[] NOT NULL DEFAULT '{}',
        ADD COLUMN ci_instance_host TEXT,
        ADD CONSTRAINT ck_ci_outcomes_pr_numbers
            CHECK (0 < ALL (pr_numbers) AND array_position(pr_numbers, NULL) IS NULL),
        ADD CONSTRAINT ck_ci_outcomes_ci_instance_host
            CHECK (ci_instance_host IS NULL OR (length(ci_instance_host) <= 253 AND ci_instance_host ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$'))
    """,
    "DROP INDEX uq_ci_run",
    """
    CREATE UNIQUE INDEX uq_ci_run
        ON ci_outcomes (org_id, provider, ci_instance_host, repository_pk, run_id, run_attempt, attestation)
        NULLS NOT DISTINCT
    """,
    """
    ALTER TABLE compute_allocations
        ADD COLUMN allocation_seq BIGINT,
        ADD CONSTRAINT ck_compute_allocations_allocation_seq
            CHECK (allocation_seq IS NULL OR allocation_seq >= 0)
    """,
    "DROP INDEX uq_compute_allocations_natural",
    """
    CREATE UNIQUE INDEX uq_compute_allocations_natural
        ON compute_allocations (org_id, session_id, occurred_at, allocation_seq, allocation_source, cpu_millicores, memory_bytes, attestation)
        NULLS NOT DISTINCT
    """,
    "ALTER TABLE session_commit_observations DROP COLUMN source_push_id",
    "DROP INDEX uq_session_commit_observations_edge",
    """
    CREATE UNIQUE INDEX uq_session_commit_observations_edge
        ON session_commit_observations (org_id, repository_pk, commit_sha, session_id, attestation)
    """,
    r"""
    ALTER TABLE pushes
        ALTER COLUMN before_sha DROP NOT NULL,
        DROP CONSTRAINT ck_pushes_before_sha,
        ADD CONSTRAINT ck_pushes_before_sha
            CHECK (before_sha IS NULL OR (before_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$' AND before_sha !~ '^0+$')),
        ADD COLUMN ingest_transformations JSON NOT NULL DEFAULT '[]',
        ADD COLUMN commit_coverage TEXT NOT NULL,
        ADD COLUMN declared_commit_count BIGINT,
        ADD CONSTRAINT ck_pushes_commit_coverage
            CHECK (commit_coverage IN ('complete', 'partial', 'unknown')),
        ADD CONSTRAINT ck_pushes_declared_commit_count
            CHECK (declared_commit_count IS NULL OR declared_commit_count >= 0),
        ADD CONSTRAINT uq_pushes_org_repository_push
            UNIQUE (org_id, repository_pk, push_id)
    """,
    "DROP INDEX uq_pushes_natural",
    """
    CREATE UNIQUE INDEX uq_pushes_natural
        ON pushes (org_id, repository_pk, ref, before_sha, after_sha)
        NULLS NOT DISTINCT
    """,
    r"""
    CREATE TABLE push_commits (
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        push_id TEXT NOT NULL,
        ordinal BIGINT NOT NULL,
        commit_sha TEXT NOT NULL,
        CONSTRAINT pk_push_commits PRIMARY KEY (org_id, repository_pk, push_id, ordinal),
        CONSTRAINT fk_push_commits_push FOREIGN KEY (org_id, repository_pk, push_id)
            REFERENCES pushes (org_id, repository_pk, push_id),
        CONSTRAINT ck_push_commits_ordinal CHECK (ordinal >= 0),
        CONSTRAINT ck_push_commits_commit_sha
            CHECK (commit_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
    )
    """,
    "CREATE INDEX ix_push_commits_commit "
    "ON push_commits (org_id, repository_pk, commit_sha)",
)


def refuse_facts(connection: Connection) -> None:
    """Raise if any source table holds a row, whatever the earlier revision."""
    tables = [
        table
        for table in _POPULATED_TABLES
        if connection.scalar(
            text("SELECT to_regclass(:name)"), {"name": f"public.{table}"}
        )
    ]
    if not tables:
        return
    # Hold off writers, so no Fact can arrive between the check and the change.
    connection.execute(text(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE"))
    populated = [
        table
        for table in tables
        if connection.scalar(
            select(exists(select(literal(1)).select_from(sql_table(table))))
        )
    ]
    if populated:
        raise MigrationError(
            "cannot add verified sources and receipt times to a database that "
            f"contains Facts ({', '.join(populated)}); no table changed. Create a "
            "fresh PostgreSQL 17 database and run `sediment db upgrade` there "
            "(see docs/operate/maintain.md)"
        )


def upgrade() -> None:
    refuse_facts(op.get_bind())
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("Fact clocks and attestation are forward-only")
