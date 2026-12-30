# SPDX-License-Identifier: AGPL-3.0-or-later
"""Frozen UNIQUE-index inventory for Fact identity (ADR 0003).

Alembic and ``sediment_core.postgres_schema.metadata`` own the physical
keys. When a Fact natural-key UNIQUE index changes, update the frozen set here.

Unique constraints aren't Fact natural-key dedup, so they have their own set.
Keep in step with
``test_postgres_metadata_preserves_natural_key_unique_indexes``.
"""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

from sediment_core.postgres_schema import metadata

# Name → owning table.
EXPECTED_FACT_NATURAL_KEY_INDEXES: frozenset[tuple[str, str]] = frozenset(
    {
        ("uq_inference_calls_model_call", "inference_calls"),
        ("uq_decisions_source", "developer_decisions"),
        ("uq_decisions_timed", "developer_decisions"),
        ("uq_decisions_applied", "developer_decisions"),
        ("uq_edit_observations_source", "edit_observations"),
        ("uq_edit_observations_snapshot", "edit_observations"),
        ("uq_rejected_edits_source", "rejected_edits"),
        ("uq_rejected_edits_part", "rejected_edits"),
        ("uq_vendor_retention_source", "vendor_retention_observations"),
        ("uq_vendor_retention_window", "vendor_retention_observations"),
        ("uq_tool_calls_decision", "tool_call_observations"),
        ("uq_tool_calls_result", "tool_call_observations"),
        ("uq_retry_linkages_calls", "retry_linkages"),
        ("uq_compute_allocations_natural", "compute_allocations"),
        ("uq_ci_run", "ci_outcomes"),
        ("uq_pushes_natural", "pushes"),
        ("uq_session_commit_observations_edge", "session_commit_observations"),
        ("uq_pull_request_merges_natural", "pull_request_merges"),
        ("uq_pull_request_revisions_natural", "pull_request_revisions"),
        ("uq_repository_renames_delivery", "repository_renames"),
    }
)

# Constraints, not Fact natural keys: the audit log's ID, the interned identity,
# and the targets of the tenant-scoped repository and Push foreign keys.
EXPECTED_UNIQUE_CONSTRAINTS = frozenset(
    {
        ("uq_quarantine_id", "fact_quarantine"),
        ("uq_repositories_identity", "repositories"),
        ("uq_repositories_org_pk", "repositories"),
        ("uq_pushes_org_repository_push", "pushes"),
    }
)


def _metadata_unique_indexes() -> set[tuple[str, str]]:
    return {
        (index.name, table.name)
        for table in metadata.tables.values()
        for index in table.indexes
        if index.unique and index.name is not None
    }


def _metadata_unique_constraints() -> set[tuple[str, str]]:
    return {
        (constraint.name, table.name)
        for table in metadata.tables.values()
        for constraint in table.constraints
        if getattr(constraint, "__visit_name__", None) == "unique_constraint"
        and constraint.name is not None
    }


def test_metadata_fact_natural_key_indexes_match_frozen_inventory() -> None:
    assert _metadata_unique_indexes() == EXPECTED_FACT_NATURAL_KEY_INDEXES
    assert _metadata_unique_constraints() == EXPECTED_UNIQUE_CONSTRAINTS


def test_live_schema_unique_indexes_match_frozen_inventory(
    postgres_database_url: str,
) -> None:
    engine = create_engine(postgres_database_url)
    try:
        database = inspect(engine)
        live: set[tuple[str, str]] = set()
        for table_name in database.get_table_names():
            if table_name == "alembic_version":
                continue
            for index in database.get_indexes(table_name):
                if index.get("unique") and index.get("name"):
                    live.add((index["name"], table_name))
            for constraint in database.get_unique_constraints(table_name):
                name = constraint.get("name")
                if name:
                    live.add((name, table_name))
        with engine.connect() as connection:
            pk_names = {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT c.conname FROM pg_constraint c "
                        "JOIN pg_class t ON c.conrelid = t.oid "
                        "WHERE c.contype = 'p'"
                    )
                )
            }
        live = {(name, table) for name, table in live if name not in pk_names}
        assert live == EXPECTED_FACT_NATURAL_KEY_INDEXES | EXPECTED_UNIQUE_CONSTRAINTS
    finally:
        engine.dispose()
