# SPDX-License-Identifier: AGPL-3.0-or-later
"""Frozen UNIQUE-index inventory for Fact identity (ADR 0003).

Alembic and ``sediment_core.postgres_schema.metadata`` own the physical
keys. This allowlist is the contract agents used to read from
``docs/agents/fact-store.md``; adding or removing a UNIQUE index requires
updating the frozen set here.
"""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

from sediment_core.postgres_schema import metadata

# Name → owning table. Partial legacy/identified pairs share a root name.
EXPECTED_UNIQUE_INDEXES: frozenset[tuple[str, str]] = frozenset(
    {
        ("uq_inference_calls_model_call", "inference_calls"),
        ("uq_decisions_keyed", "developer_decisions"),
        ("uq_decisions_natural", "developer_decisions"),
        ("uq_edit_observations_call", "edit_observations"),
        ("uq_rejected_edits_call", "rejected_edits"),
        ("uq_retry_linkages_calls", "retry_linkages"),
        ("uq_compute_allocations_natural", "compute_allocations"),
        ("uq_ci_run", "ci_outcomes"),
        ("uq_ci_run_identified", "ci_outcomes"),
        ("uq_pushes_natural", "pushes"),
        ("uq_pushes_natural_identified", "pushes"),
        ("uq_session_commit_observations_edge", "session_commit_observations"),
        (
            "uq_session_commit_observations_edge_identified",
            "session_commit_observations",
        ),
        ("uq_pull_request_merges_natural", "pull_request_merges"),
        ("uq_pull_request_merges_natural_identified", "pull_request_merges"),
        ("uq_pull_request_revisions_natural", "pull_request_revisions"),
        (
            "uq_pull_request_revisions_natural_identified",
            "pull_request_revisions",
        ),
        ("uq_repository_renames_delivery", "repository_renames"),
        ("uq_quarantine_id", "fact_quarantine"),
    }
)


def _metadata_unique() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for table in metadata.tables.values():
        for index in table.indexes:
            if index.unique and index.name is not None:
                found.add((index.name, table.name))
        for constraint in table.constraints:
            if (
                getattr(constraint, "__visit_name__", None) == "unique_constraint"
                and constraint.name is not None
            ):
                found.add((constraint.name, table.name))
    return found


def test_metadata_unique_indexes_match_frozen_inventory() -> None:
    assert _metadata_unique() == EXPECTED_UNIQUE_INDEXES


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
        # Primary keys are unique but are not Fact dedup indexes.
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
        assert live == EXPECTED_UNIQUE_INDEXES
    finally:
        engine.dispose()
