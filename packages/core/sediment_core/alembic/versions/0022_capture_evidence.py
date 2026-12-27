# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep gateway and edit capture evidence on fresh installations only."""

from alembic import op
from sqlalchemy import Connection, exists, inspect, literal, select, table, text

from sediment_core.postgres_migrations import MigrationError

revision = "0022_capture_evidence"
down_revision = "0021_typed_call_refs"
branch_labels = None
depends_on = None

_PROTECTED = (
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
    "vendor_retention_observations",
    "repositories",
)

_STATEMENTS = (
    r"""
ALTER TABLE inference_calls
 ADD COLUMN actor_kind TEXT NOT NULL DEFAULT 'human',
 ADD COLUMN agent_id TEXT,
 ADD COLUMN upstream_response_id TEXT,
 ADD COLUMN degradation_counts JSON NOT NULL DEFAULT '{}',
 ADD CONSTRAINT ck_inference_calls_actor CHECK (
    actor_kind IN ('human','fleet_agent') AND (actor_kind = 'fleet_agent') = (agent_id IS NOT NULL)),
 ADD CONSTRAINT ck_inference_calls_agent_id CHECK (
    agent_id IS NULL OR (agent_id <> '' AND agent_id = btrim(agent_id, E' \t\n\r'))),
 ADD CONSTRAINT ck_inference_calls_upstream_response_id CHECK (
    upstream_response_id IS NULL OR (upstream_response_id <> '' AND upstream_response_id = btrim(upstream_response_id, E' \t\n\r'))),
 ADD CONSTRAINT ck_inference_calls_degradation_counts CHECK (json_typeof(degradation_counts) = 'object')
""",
    """
ALTER TABLE rejected_edits
 ADD COLUMN removed_text TEXT,
 ADD COLUMN context_before TEXT,
 ADD COLUMN context_after TEXT,
 ADD COLUMN context_coverage TEXT NOT NULL DEFAULT 'unknown',
 ADD CONSTRAINT ck_rejected_edits_context_coverage CHECK (CASE context_coverage
 WHEN 'complete' THEN num_nulls(context_before, context_after) = 0
 WHEN 'partial' THEN num_nulls(context_before, context_after) < 2
 WHEN 'unknown' THEN num_nulls(context_before, context_after) = 2
 ELSE false END)
""",
    "ALTER TABLE rejected_edits ALTER COLUMN context_coverage DROP DEFAULT",
)


def refuse_facts(connection: Connection) -> None:
    """Refuse any retained evidence before Alembic commits a pending revision."""
    existing = set(inspect(connection).get_table_names(schema="public"))
    tables = sorted(existing.intersection(_PROTECTED))
    if not tables:
        return
    connection.execute(text(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE"))
    populated = [
        name
        for name in tables
        if connection.scalar(
            select(exists(select(literal(1)).select_from(table(name))))
        )
    ]
    if populated:
        raise MigrationError(
            "cannot add capture evidence in a database that contains Facts "
            f"({', '.join(populated)})"
            "; no table changed. Create a fresh PostgreSQL 17 database and run "
            "`sediment db upgrade` there (see docs/operate/maintain.md)"
        )


def upgrade() -> None:
    refuse_facts(op.get_bind())
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("Capture evidence is forward-only")
