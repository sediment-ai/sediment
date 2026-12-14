# SPDX-License-Identifier: AGPL-3.0-or-later
"""Require canonical repository identity and collapse paired UNIQUE indexes.

Revision ID: 0016_require_repository_identity
Revises: 0015_api_lookup_indexes

Fails loudly before altering any table if legacy schema_version=1 or
NULL-identity rows remain in any repository-scoped Fact table. Operators must
archive or backfill verified provider repository identities before upgrading
(see ``docs/operate/maintain.md``).

As in ``0010_repository_identity`` and ``0015_api_lookup_indexes``, Alembic
runs each revision inside a single transaction, so ``CREATE UNIQUE INDEX``
cannot use ``CONCURRENTLY``. Run this revision in a maintenance window on a
history-heavy deployment.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

from sediment_core.postgres_migrations import MigrationError

revision = "0016_require_repository_identity"
down_revision = "0015_api_lookup_indexes"
branch_labels = None
depends_on = None

_SINGLE_ROLE_TABLES = (
    "ci_outcomes",
    "pushes",
    "session_commit_observations",
)
_DUAL_ROLE_TABLES = (
    "pull_request_merges",
    "pull_request_revisions",
)
_REPOSITORY_FACT_TABLES = (*_SINGLE_ROLE_TABLES, *_DUAL_ROLE_TABLES)


def _check_no_legacy_rows() -> None:
    connection = op.get_bind()
    legacy_counts: list[str] = []
    for table in _REPOSITORY_FACT_TABLES:
        predicate = (
            "schema_version <> 2 "
            "OR repository_provider IS NULL "
            "OR repository_host IS NULL "
            "OR repository_id IS NULL"
        )
        if table in _DUAL_ROLE_TABLES:
            predicate += (
                " OR head_repository_provider IS NULL "
                "OR head_repository_host IS NULL "
                "OR head_repository_id IS NULL"
            )
        count = int(
            connection.execute(
                text(f"SELECT count(*) FROM {table} WHERE {predicate}")
            ).scalar_one()
        )
        if count:
            legacy_counts.append(f"{table}={count}")
    if legacy_counts:
        summary = ", ".join(legacy_counts)
        raise MigrationError(
            "cannot enforce single repository identity while unmigrated legacy "
            f"rows exist ({summary}); archive legacy history or backfill "
            "verified provider repository identities before running "
            "`sediment db upgrade` (see docs/operate/maintain.md)"
        )


def upgrade() -> None:
    _check_no_legacy_rows()

    for table in _REPOSITORY_FACT_TABLES:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_repository_legacy")
        op.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_repository_complete"
        )
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_schema_version")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_schema_version "
            "CHECK (schema_version = 2)"
        )
        op.execute(f"ALTER TABLE {table} ALTER COLUMN repository_provider SET NOT NULL")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN repository_host SET NOT NULL")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN repository_id SET NOT NULL")

    for table in _DUAL_ROLE_TABLES:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_head_legacy")
        op.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_head_repository_complete"
        )
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN head_repository_provider SET NOT NULL"
        )
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN head_repository_host SET NOT NULL"
        )
        op.execute(f"ALTER TABLE {table} ALTER COLUMN head_repository_id SET NOT NULL")

    op.execute(
        "ALTER TABLE repository_renames "
        "DROP CONSTRAINT ck_repository_renames_repository_complete"
    )

    op.execute("DROP INDEX uq_ci_run")
    op.execute("DROP INDEX uq_ci_run_identified")
    op.execute(
        "CREATE UNIQUE INDEX uq_ci_run ON ci_outcomes "
        "(org_id, repository_provider, repository_host, provider, run_id, "
        "coalesce(run_attempt, 0))"
    )

    op.execute("DROP INDEX uq_pushes_natural")
    op.execute("DROP INDEX uq_pushes_natural_identified")
    op.execute(
        "CREATE UNIQUE INDEX uq_pushes_natural ON pushes "
        "(org_id, repository_provider, repository_host, repository_id, "
        "ref, before_sha, after_sha)"
    )

    op.execute("DROP INDEX uq_session_commit_observations_edge")
    op.execute("DROP INDEX uq_session_commit_observations_edge_identified")
    op.execute(
        "CREATE UNIQUE INDEX uq_session_commit_observations_edge "
        "ON session_commit_observations "
        "(org_id, repository_provider, repository_host, repository_id, "
        "commit_sha, session_id)"
    )

    op.execute("DROP INDEX uq_pull_request_merges_natural")
    op.execute("DROP INDEX uq_pull_request_merges_natural_identified")
    op.execute(
        "CREATE UNIQUE INDEX uq_pull_request_merges_natural ON pull_request_merges "
        "(org_id, repository_provider, repository_host, repository_id, pr_number)"
    )

    op.execute("DROP INDEX uq_pull_request_revisions_natural")
    op.execute("DROP INDEX uq_pull_request_revisions_natural_identified")
    op.execute(
        "CREATE UNIQUE INDEX uq_pull_request_revisions_natural "
        "ON pull_request_revisions "
        "(org_id, repository_provider, repository_host, repository_id, "
        "pr_number, head_sha, base_sha)"
    )


def downgrade() -> None:
    raise NotImplementedError("single repository identity migration is forward-only")
