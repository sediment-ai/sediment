# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, DateTime, Text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from sediment_core.models import (
    CIOutcome,
    ComputeAllocation,
    DeveloperDecision,
    EditObservation,
    InferenceCall,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    RepositoryRename,
    QuarantineRecord,
    RejectedEdit,
    RetryLinkage,
    SessionCommitObservation,
    ToolCallObservation,
    VendorRetentionObservation,
)
from sediment_core.postgres_schema import metadata


_FACT_MODELS = {
    "inference_calls": InferenceCall,
    "developer_decisions": DeveloperDecision,
    "edit_observations": EditObservation,
    "rejected_edits": RejectedEdit,
    "retry_linkages": RetryLinkage,
    "session_commit_observations": SessionCommitObservation,
    "ci_outcomes": CIOutcome,
    "pushes": Push,
    "pull_request_merges": PullRequestMerge,
    "pull_request_revisions": PullRequestRevision,
    "fact_quarantine": QuarantineRecord,
    "repository_renames": RepositoryRename,
    "compute_allocations": ComputeAllocation,
    "vendor_retention_observations": VendorRetentionObservation,
    "tool_call_observations": ToolCallObservation,
}


def _postgres_sql(ddl: object) -> str:
    return str(ddl.compile(dialect=postgresql.dialect())).lower()


def interned_columns(table_name: str, model: type) -> set[str]:
    """Stored columns of a model whose identities and forge are interned."""
    # The JSON Schemas own payload versions, and push_commits holds the list.
    columns = set(model.model_fields) - {"schema_version", "commit_shas"}
    for prefix in ("repository", "head_repository"):
        identity = {f"{prefix}_{part}" for part in ("provider", "host", "id")}
        if identity <= columns:
            columns = columns - identity | {f"{prefix}_pk"}
    if table_name in {"pushes", "pull_request_merges", "pull_request_revisions"}:
        columns.remove("provider")
    return columns


def test_postgres_metadata_defines_complete_fact_and_session_schema() -> None:
    assert set(metadata.tables) == {
        "sessions",
        "inference_call_aliases",
        "push_commits",
        "repositories",
        *_FACT_MODELS,
    }
    for table_name, model in _FACT_MODELS.items():
        columns = set(metadata.tables[table_name].columns.keys())
        if table_name == "fact_quarantine":
            columns.remove("quarantine_revision")
        if table_name == "inference_calls":
            columns -= {
                "input_messages_bytes",
                "output_messages_bytes",
                "raw_bytes",
            }
        assert columns == interned_columns(table_name, model)

    assert set(metadata.tables["inference_call_aliases"].c.keys()) == {
        "inference_call_id",
        "ordinal",
        "org_id",
        "session_id",
        "alias_kind",
        "call_ref_id",
    }

    assert set(metadata.tables["sessions"].columns.keys()) == {
        "org_id",
        "session_id",
    }


def test_postgres_metadata_uses_native_timestamps_booleans_and_identity() -> None:
    for table in metadata.tables.values():
        for column in table.columns:
            if column.name.endswith("_at"):
                assert isinstance(column.type, DateTime)
                assert column.type.timezone is True

    assert isinstance(metadata.tables["pushes"].c.forced.type, Boolean)

    revision = metadata.tables["fact_quarantine"].c.quarantine_revision
    assert isinstance(revision.type, BigInteger)
    assert revision.identity is not None
    assert revision.identity.always is True
    assert "generated always as identity" in _postgres_sql(
        CreateTable(metadata.tables["fact_quarantine"])
    )


def test_postgres_metadata_stores_content_as_native_text_and_json() -> None:
    content_columns = {
        "inference_calls": {"input_messages", "output_messages", "raw"},
        "developer_decisions": {"raw"},
        "edit_observations": {
            "applied_text",
            "observed_file_text",
            "raw",
        },
        "rejected_edits": {"proposed", "raw"},
        "retry_linkages": {"raw"},
        "ci_outcomes": {"raw"},
    }
    for table_name, column_names in content_columns.items():
        table = metadata.tables[table_name]
        for column_name in column_names:
            expected = (
                Text
                if column_name in {"applied_text", "observed_file_text", "proposed"}
                else postgresql.JSON
            )
            assert isinstance(table.c[column_name].type, expected)
    # JSONB reorders keys and rewrites numbers, so no column may use it.
    for table in metadata.tables.values():
        assert not any(isinstance(c.type, postgresql.JSONB) for c in table.c)
        assert "schema_version" not in table.c


def test_postgres_metadata_preserves_natural_key_unique_indexes() -> None:
    expected = {
        "uq_inference_calls_model_call",
        "uq_decisions_source",
        "uq_decisions_timed",
        "uq_decisions_applied",
        "uq_edit_observations_source",
        "uq_edit_observations_snapshot",
        "uq_rejected_edits_source",
        "uq_rejected_edits_part",
        "uq_vendor_retention_source",
        "uq_vendor_retention_window",
        "uq_tool_calls_decision",
        "uq_tool_calls_result",
        "uq_retry_linkages_calls",
        "uq_ci_run",
        "uq_pushes_natural",
        "uq_pull_request_merges_natural",
        "uq_pull_request_revisions_natural",
        "uq_session_commit_observations_edge",
        "uq_repository_renames_delivery",
        "uq_compute_allocations_natural",
    }
    indexes = {
        index.name: index
        for table in metadata.tables.values()
        for index in table.indexes
        if index.unique
    }
    assert set(indexes) == expected

    inference_sql = _postgres_sql(CreateIndex(indexes["uq_inference_calls_model_call"]))
    assert "where model_call_id is not null" in inference_sql

    # No key names a harness, and no key turns an absent value into a real one.
    for index in indexes.values():
        sql = _postgres_sql(CreateIndex(index))
        assert "claude-code" not in sql
        assert "coalesce" not in sql

    ci_sql = _postgres_sql(CreateIndex(indexes["uq_ci_run"]))
    assert "coalesce" not in ci_sql
    assert "nulls not distinct" in ci_sql

    allocation_sql = _postgres_sql(
        CreateIndex(indexes["uq_compute_allocations_natural"])
    )
    assert "nulls not distinct" in allocation_sql
    assert "coalesce" not in allocation_sql
    push_sql = _postgres_sql(CreateIndex(indexes["uq_pushes_natural"]))
    assert "nulls not distinct" in push_sql
    # Independent sources keep separate Facts; retries within one collapse.
    for sql in (
        ci_sql,
        allocation_sql,
        _postgres_sql(CreateIndex(indexes["uq_session_commit_observations_edge"])),
    ):
        assert "attestation" in sql

    edit_sql = _postgres_sql(CreateIndex(indexes["uq_edit_observations_snapshot"]))
    assert "file_path, edit_part_index, observed_at) nulls not distinct" in edit_sql


def test_postgres_metadata_names_domain_check_constraints() -> None:
    constraint_names = {
        constraint.name
        for table in metadata.tables.values()
        for constraint in table.constraints
        if constraint.name is not None
    }
    assert {
        "ck_inference_calls_usage",
        "ck_decisions_call_ref_complete",
        "ck_decisions_verdict_kind",
        "ck_edit_observations_context_coverage",
        "ck_vendor_retention_score",
        "ck_edit_observations_external_counts",
        "ck_ci_outcomes_run_attempt",
        "ck_ci_outcomes_pr_numbers",
        "ck_ci_outcomes_run_url",
        "ck_ci_outcomes_provider_result",
        "ck_ci_outcomes_error_type",
        "ck_ci_outcomes_reason",
        "ck_ci_outcomes_source_event_type",
        "ck_ci_outcomes_source_spec_version",
        "ck_quarantine_reason",
        "ck_ci_outcomes_attestation",
        "ck_compute_allocations_attestation",
        "ck_session_commit_observations_attestation",
    } <= constraint_names


def test_postgres_metadata_accepts_the_absent_branch_sentinel() -> None:
    constraint = next(
        constraint
        for constraint in metadata.tables["ci_outcomes"].constraints
        if constraint.name == "ck_ci_outcomes_branch"
    )
    sql = str(constraint.sqltext)
    assert "branch <> ''" not in sql
    assert "branch = btrim" in sql
