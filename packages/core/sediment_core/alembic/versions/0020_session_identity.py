# SPDX-License-Identifier: AGPL-3.0-or-later
"""Intern Session identities and index receipt-time reads (ADR 0002)."""

from alembic import op
from sqlalchemy import Connection, exists, inspect, literal, select, table, text

from sediment_core.postgres_migrations import MigrationError

revision = "0020_session_identity"
down_revision = "0019_fact_clocks_attestation"
branch_labels = None
depends_on = None

# Session-to-commit observations already have this index at 0019.
_NEED_INDEX = (
    "compute_allocations",
    "developer_decisions",
    "edit_observations",
    "inference_calls",
    "rejected_edits",
    "retry_linkages",
)
_PROTECTED = (
    *_NEED_INDEX,
    "session_commit_observations",
    "ci_outcomes",
    "pull_request_merges",
    "pull_request_revisions",
    "pushes",
    "repository_renames",
    "fact_quarantine",
    "sessions",
)


def refuse_facts(connection: Connection) -> None:
    """Check older schemas before Alembic commits any intermediate revision."""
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
            "cannot replace Session metadata in a database that contains Facts "
            f"({', '.join(populated)})"
            "; no table changed. Create a fresh PostgreSQL 17 database and run "
            "`sediment db upgrade` there (see docs/operate/maintain.md)"
        )


def upgrade() -> None:
    refuse_facts(op.get_bind())
    op.execute(
        "ALTER TABLE sessions DROP COLUMN user_id, DROP COLUMN user_id_conflict, "
        "DROP COLUMN first_observed_at, DROP COLUMN last_observed_at"
    )
    for name in _NEED_INDEX:
        op.create_index(
            f"ix_{name}_session_captured", name, ["org_id", "session_id", "captured_at"]
        )


def downgrade() -> None:
    raise NotImplementedError("Session identities are forward-only")
