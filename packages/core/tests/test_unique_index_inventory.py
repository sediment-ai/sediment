# SPDX-License-Identifier: AGPL-3.0-or-later
"""Frozen UNIQUE-index inventory for Fact identity (ADR 0003).

Alembic and ``sediment_core.postgres_schema.metadata`` own the physical
keys. This allowlist is the contract agents used to read from
``docs/agents/fact-store.md``; adding or removing a Fact natural-key UNIQUE
index requires updating the frozen set here.

``uq_quarantine_id`` is a UniqueConstraint on quarantine rows, not Fact
natural-key dedup — asserted separately. Keep in step with
``test_postgres_metadata_preserves_natural_key_unique_indexes``.
"""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

from sediment_core.postgres_schema import metadata

# Name → owning table. Partial legacy/identified pairs share a root name.
EXPECTED_FACT_NATURAL_KEY_INDEXES: frozenset[tuple[str, str]] = frozenset(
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
    }
)

QUARANTINE_UNIQUE_NAME = "uq_quarantine_id"


def _metadata_unique_indexes() -> set[tuple[str, str]]:
    return {
        (index.name, table.name)
        for table in metadata.tables.values()
        for index in table.indexes
        if index.unique and index.name is not None
    }


def _metadata_unique_constraint_names() -> set[str]:
    return {
        constraint.name
        for table in metadata.tables.values()
        for constraint in table.constraints
        if getattr(constraint, "__visit_name__", None) == "unique_constraint"
        and constraint.name is not None
    }


def test_metadata_fact_natural_key_indexes_match_frozen_inventory() -> None:
    assert _metadata_unique_indexes() == EXPECTED_FACT_NATURAL_KEY_INDEXES
    assert _metadata_unique_constraint_names() == {QUARANTINE_UNIQUE_NAME}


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
        quarantine = {
            (name, table) for name, table in live if name == QUARANTINE_UNIQUE_NAME
        }
        fact_keys = live - quarantine
        assert fact_keys == EXPECTED_FACT_NATURAL_KEY_INDEXES
        assert quarantine == {(QUARANTINE_UNIQUE_NAME, "fact_quarantine")}
    finally:
        engine.dispose()
