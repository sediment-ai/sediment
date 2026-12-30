# SPDX-License-Identifier: AGPL-3.0-or-later
"""ADR 0032: every physical column and Fact field has a representation contract."""

from datetime import UTC, datetime, timedelta
import inspect

import pytest
from pydantic import BaseModel, ValidationError
import sediment_core.models as models
from sediment_core import FactTable
from sediment_core.postgres_schema import metadata
from test_postgres_metadata import interned_columns
from sqlalchemy import event, text

# Frozen review inventory. A field addition must declare its treatment here.
INVENTORY = {
    "repositories": {
        "Physical integer": ["repository_pk"],
        "Identity": ["org_id", "host", "provider_repository_id"],
        "Closed vocabulary": ["provider"],
    },
    "sessions": {
        "Identity": ["org_id", "session_id"],
    },
    "inference_calls": {
        "Physical integer": [
            "input_messages_bytes",
            "output_messages_bytes",
            "raw_bytes",
        ],
        "Integer": [
            "input_tokens?",
            "output_tokens?",
            "duration_ms?",
        ],
        "Identity": [
            "inference_call_id",
            "org_id",
            "session_id",
            "user_id?",
            "model_provider?",
            "model?",
            "model_call_id?",
            "agent_id?",
            "upstream_response_id?",
        ],
        "Closed vocabulary": ["gateway_provider", "actor_kind"],
        "Opaque content": [
            "input_messages",
            "output_messages",
            "raw",
            "degradation_counts",
        ],
        "Transformation audit": ["ingest_transformations"],
        "Aware timestamp": ["observed_at", "occurred_at?", "captured_at"],
    },
    "inference_call_aliases": {
        "Identity": ["inference_call_id", "org_id", "session_id", "call_ref_id"],
        "Closed vocabulary": ["alias_kind"],
        "Integer": ["ordinal"],
    },
    "developer_decisions": {
        "Identity": [
            "decision_id",
            "org_id",
            "session_id",
            "user_id?",
            "source_event_id?",
            "file_path?",
            "tool_name?",
            "commit_sha?",
            "call_ref_id?",
        ],
        "Closed vocabulary": [
            "agent_harness",
            "verdict_kind",
            "interaction_mode",
            "call_ref_kind?",
        ],
        "Aware timestamp": ["occurred_at?", "captured_at"],
        "Opaque content": ["raw"],
        "Transformation audit": ["ingest_transformations"],
    },
    "edit_observations": {
        "Identity": [
            "observation_id",
            "org_id",
            "session_id",
            "user_id?",
            "source_event_id?",
            "call_ref_id",
            "tool_name?",
            "file_path",
        ],
        "Closed vocabulary": [
            "agent_harness",
            "call_ref_kind",
            "operation",
            "context_coverage",
        ],
        "Opaque content": [
            "applied_text",
            "removed_text?",
            "context_before?",
            "context_after?",
            "observed_file_text",
            "raw",
        ],
        "Transformation audit": ["ingest_transformations"],
        "Integer": [
            "edit_part_index?",
            "external_lines_added?",
            "external_lines_removed?",
        ],
        "Aware timestamp": ["occurred_at", "observed_at?", "captured_at"],
    },
    "rejected_edits": {
        "Identity": [
            "rejection_id",
            "org_id",
            "session_id",
            "user_id?",
            "source_event_id?",
            "call_ref_id",
            "tool_name?",
            "file_path",
        ],
        "Closed vocabulary": [
            "agent_harness",
            "call_ref_kind",
            "operation",
            "context_coverage",
        ],
        "Integer": ["edit_part_index?"],
        "Opaque content": [
            "proposed",
            "raw",
            "removed_text?",
            "context_before?",
            "context_after?",
        ],
        "Transformation audit": ["ingest_transformations"],
        "Aware timestamp": ["occurred_at", "captured_at"],
    },
    "vendor_retention_observations": {
        "Identity": [
            "retention_observation_id",
            "org_id",
            "session_id",
            "user_id?",
            "source_event_id?",
            "call_ref_id",
            "file_path",
        ],
        "Closed vocabulary": ["agent_harness", "call_ref_kind", "metric_kind"],
        "Bounded float": ["score"],
        "Integer": ["observation_delay_ms?"],
        "Opaque content": ["raw"],
        "Transformation audit": ["ingest_transformations"],
        "Aware timestamp": ["occurred_at?", "captured_at"],
    },
    "tool_call_observations": {
        "Identity": [
            "observation_id",
            "org_id",
            "session_id",
            "user_id?",
            "client_id",
            "tool_name",
            "call_ref_id?",
        ],
        "Identity list": ["file_paths"],
        "Closed vocabulary": [
            "agent_harness",
            "attestation",
            "phase",
            "call_ref_kind?",
            "verdict_kind?",
        ],
        "Content digest": ["tool_input_sha256?"],
        "Nanosecond remainder": ["submicrosecond_ns"],
        "Opaque content": ["tool_input?", "raw"],
        "Transformation audit": ["ingest_transformations"],
        "Aware timestamp": ["occurred_at?", "captured_at"],
    },
    "retry_linkages": {
        "Identity": [
            "retry_linkage_id",
            "org_id",
            "session_id",
            "user_id?",
            "file_path",
            "tool_name",
            "rejected_call_id",
            "accepted_call_id",
        ],
        "Closed vocabulary": ["agent_harness"],
        "Aware timestamp": ["occurred_at", "captured_at"],
        "Opaque content": ["raw"],
        "Transformation audit": ["ingest_transformations"],
    },
    "compute_allocations": {
        "Identity": ["allocation_id", "org_id", "session_id"],
        "Closed vocabulary": ["allocation_source", "attestation"],
        "Integer": ["cpu_millicores?", "memory_bytes?", "allocation_seq?"],
        "Aware timestamp": ["occurred_at", "captured_at"],
    },
    "ci_outcomes": {
        "Interned repository": ["repository_pk"],
        "Integer": ["run_attempt?"],
        "Identity": [
            "outcome_id",
            "org_id",
            "run_id",
            "repo?",
            "commit_sha",
            "branch",
            "workflow_id?",
            "workflow_path?",
            "source_event_id?",
            "ci_instance_host?",
        ],
        "Closed vocabulary": ["provider", "result", "attestation"],
        "Integer list": ["pr_numbers"],
        "Descriptive content": [
            "workflow_name",
            "run_url?",
            "provider_result?",
            "error_type?",
            "reason?",
            "source_event_type?",
            "source_spec_version?",
        ],
        "Aware timestamp": ["occurred_at?", "captured_at"],
        "Opaque content": ["raw"],
        "Transformation audit": ["ingest_transformations"],
    },
    "pushes": {
        "Interned repository": ["repository_pk"],
        "Identity": [
            "push_id",
            "org_id",
            "repo?",
            "ref",
            "before_sha?",
            "after_sha",
        ],
        "Descriptive content": ["clone_url"],
        "Transformation audit": ["ingest_transformations"],
        "Closed vocabulary": ["commit_coverage"],
        "Integer": ["declared_commit_count?"],
        "Boolean": ["forced"],
        "Aware timestamp": ["occurred_at?", "captured_at"],
    },
    "push_commits": {
        "Interned repository": ["repository_pk"],
        "Identity": ["org_id", "push_id", "commit_sha"],
        "Integer": ["ordinal"],
    },
    "session_commit_observations": {
        "Interned repository": ["repository_pk"],
        "Identity": [
            "observation_id",
            "org_id",
            "repo",
            "commit_sha",
            "session_id",
        ],
        "Closed vocabulary": ["attestation"],
        "Aware timestamp": ["occurred_at?", "captured_at"],
    },
    "pull_request_merges": {
        "Interned repository": ["repository_pk", "head_repository_pk?"],
        "Identity": [
            "merge_id",
            "org_id",
            "repo",
            "head_repo?",
            "head_ref",
            "head_sha",
            "base_ref",
            "base_sha",
            "merge_commit_sha",
            "source_event_id?",
        ],
        "Integer": ["pr_number"],
        "Aware timestamp": ["merged_at", "occurred_at?", "captured_at"],
    },
    "pull_request_revisions": {
        "Interned repository": ["repository_pk", "head_repository_pk?"],
        "Identity": [
            "revision_id",
            "org_id",
            "repo",
            "head_repo?",
            "head_ref",
            "head_sha",
            "base_ref",
            "base_sha",
            "previous_head_sha?",
            "source_event_id?",
        ],
        "Integer": ["pr_number"],
        "Aware timestamp": ["occurred_at?", "captured_at"],
    },
    "repository_renames": {
        "Interned repository": ["repository_pk"],
        "Identity": [
            "rename_id",
            "org_id",
            "old_repo",
            "new_repo",
            "source_event_id?",
        ],
        "Aware timestamp": ["occurred_at?", "captured_at"],
    },
    "fact_quarantine": {
        "Integer": ["quarantine_revision"],
        "Identity": ["quarantine_id", "org_id", "fact_id"],
        "Closed vocabulary": ["fact_table", "action"],
        "Descriptive content": ["reason"],
        "Aware timestamp": ["recorded_at"],
    },
}

FACT_MODELS = {
    "inference_calls": models.InferenceCall,
    "developer_decisions": models.DeveloperDecision,
    "edit_observations": models.EditObservation,
    "rejected_edits": models.RejectedEdit,
    "retry_linkages": models.RetryLinkage,
    "vendor_retention_observations": models.VendorRetentionObservation,
    "tool_call_observations": models.ToolCallObservation,
    "compute_allocations": models.ComputeAllocation,
    "ci_outcomes": models.CIOutcome,
    "pushes": models.Push,
    "session_commit_observations": models.SessionCommitObservation,
    "pull_request_merges": models.PullRequestMerge,
    "pull_request_revisions": models.PullRequestRevision,
    "fact_quarantine": models.QuarantineRecord,
    "repository_renames": models.RepositoryRename,
}
T0 = datetime(2026, 9, 6, tzinfo=UTC)


def fact(table, **changes):
    values = dict(
        org_id="acme",
        session_id="session-1",
        user_id="user-1",
        gateway_provider="litellm",
        model="model-1",
        model_provider="provider-1",
        input_messages=[],
        output_messages=[],
        agent_harness="claude-code",
        file_path="app.py",
        call_ref_kind="tool_call",
        call_ref_id="call-1",
        verdict_kind="explicit_accept",
        interaction_mode="agent",
        occurred_at=T0,
        captured_at=T0,
        observed_at=T0,
        recorded_at=T0,
        operation="replace",
        applied_text="applied",
        observed_file_text="observed",
        proposed="proposed",
        tool_name="Edit",
        metric_kind="four_gram_symmetric",
        score=0.5,
        client_id="laptop",
        phase="decision",
        rejected_call_id="rejected-1",
        accepted_call_id="accepted-1",
        provider="github_actions" if table == "ci_outcomes" else "github",
        repository_provider="github",
        repository_host="github.com",
        repository_id="123",
        head_repository_provider="github",
        head_repository_host="github.com",
        head_repository_id="123",
        run_id="run-1",
        repo="acme/service",
        commit_sha="a" * 40,
        branch="main",
        result="passed",
        clone_url="",
        ref="refs/heads/main",
        before_sha="b" * 40,
        after_sha="a" * 40,
        pr_number=1,
        head_repo="acme/service",
        head_ref="feature",
        head_sha="a" * 40,
        base_ref="main",
        base_sha="b" * 40,
        merge_commit_sha="c" * 40,
        merged_at=T0,
        allocation_source="default",
        cpu_millicores=1000,
        fact_table="inference_calls",
        fact_id="call-1",
        action="quarantine",
        reason="review",
    )
    if table == "repository_renames":
        values.update(
            repository_provider="github",
            repository_host="github.com",
            repository_id="123",
            old_repo="acme/old",
            new_repo="acme/new",
        )
    values.update(changes)
    model = FACT_MODELS[table]
    return model.model_validate(
        {k: v for k, v in values.items() if k in model.model_fields}
    )


def test_representation_inventory_covers_every_column_and_fact_field():
    assert set(INVENTORY) == set(metadata.tables)
    part_models = {
        models.InferenceMessage,
        models.TextPart,
        models.ReasoningPart,
        models.ToolCallPart,
        models.ToolCallResponsePart,
    }
    part_fields = {
        models.InferenceMessage: {
            "role": "content",
            "parts": "nested",
            "finish_reason": "nullable content",
        },
        models.TextPart: {"type": "closed", "content": "content"},
        models.ReasoningPart: {"type": "closed", "content": "content"},
        models.ToolCallPart: {
            "type": "closed",
            "id": "identity",
            "name": "content",
            "arguments": "opaque",
            "arguments_raw": "opaque",
        },
        models.ToolCallResponsePart: {
            "type": "closed",
            "id": "identity",
            "result": "opaque",
        },
    }
    assert part_models == set(part_fields)
    for model, fields in part_fields.items():
        assert set(fields) == set(model.model_fields)
    canonical_models = {
        value
        for name, value in inspect.getmembers(models, inspect.isclass)
        if issubclass(value, BaseModel)
        and value is not BaseModel
        and not name.startswith("_")
    }
    assert canonical_models == {
        *FACT_MODELS.values(),
        *part_models,
        models.IngestTransformation,
    }
    for table_name, treatments in INVENTORY.items():
        columns = [column for names in treatments.values() for column in names]
        assert len(columns) == len(set(columns))
        declared = {column.rstrip("?"): column.endswith("?") for column in columns}
        table = metadata.tables[table_name]
        assert declared == {column.name: column.nullable for column in table.columns}
        if table_name in FACT_MODELS:
            assert set(declared) - {
                "quarantine_revision",
                "input_messages_bytes",
                "output_messages_bytes",
                "raw_bytes",
            } == interned_columns(table_name, FACT_MODELS[table_name])


IDENTITIES = [
    (table, name.rstrip("?"))
    for table, groups in INVENTORY.items()
    if table in FACT_MODELS
    for name in groups.get("Identity", [])
    if name.rstrip("?") in FACT_MODELS[table].model_fields
] + [
    (table, name)
    for table, model in FACT_MODELS.items()
    for name in (
        "repository_host",
        "repository_id",
        "head_repository_host",
        "head_repository_id",
    )
    if name in model.model_fields
]


@pytest.mark.parametrize(("table", "field"), IDENTITIES)
@pytest.mark.parametrize("bad", ["\x00", "\ud800", "\udfff"])
def test_native_identities_reject_unrepresentable_characters(table, field, bad):
    original = fact(table).model_dump(mode="python")
    original[field] = (original.get(field) or "identity") + bad
    with pytest.raises(ValidationError):
        FACT_MODELS[table].model_validate(original)


@pytest.mark.parametrize("part", [models.ToolCallPart, models.ToolCallResponsePart])
@pytest.mark.parametrize("bad", ["\x00", "\ud800", "\udfff"])
def test_tool_call_identity_inside_opaque_content_is_validated(part, bad):
    with pytest.raises(ValidationError):
        part(id="tool" + bad, name="Edit", result=None)


def test_tool_clock_requires_a_bounded_remainder_and_an_event_time():
    table = "tool_call_observations"
    assert fact(table, submicrosecond_ns=999).submicrosecond_ns == 999
    for value in (-1, 1000, True):
        with pytest.raises(ValidationError):
            fact(table, submicrosecond_ns=value)
    with pytest.raises(ValidationError):
        fact(
            table,
            phase="result",
            verdict_kind=None,
            occurred_at=None,
            submicrosecond_ns=1,
        )


INTEGER_FIELDS = [
    (table, field.rstrip("?"))
    for table, groups in INVENTORY.items()
    if table in FACT_MODELS
    for field in groups.get("Integer", [])
    if field not in {"schema_version", "quarantine_revision"}
]


@pytest.mark.parametrize(("table", "field"), INTEGER_FIELDS)
def test_bigint_bounds_match_canonical_validation(table, field):
    assert getattr(fact(table, **{field: 2**63 - 1}), field) == 2**63 - 1
    with pytest.raises(ValidationError):
        fact(table, **{field: 2**63})


@pytest.mark.parametrize("value", ["", '"quoted"', "é\\u0000", "é" * 4096])
def test_descriptive_content_roundtrips_full_and_projected_reads(
    postgres_store, postgres_engine, value
):
    nonempty = value or "nonempty"
    outcome = fact(
        "ci_outcomes",
        workflow_name=value,
        reason=value,
        run_url=nonempty,
        provider_result=nonempty,
        error_type=nonempty,
        source_event_type=nonempty,
        source_spec_version=nonempty,
    )
    assert postgres_store.store_ci_outcome(outcome)
    assert postgres_store.read_ci_outcomes("acme") == [outcome]
    with postgres_store.read_snapshot() as snapshot:
        assert snapshot.read_ci_outcomes("acme") == [outcome]
    rows = postgres_store.read_ci_outcome_summaries(
        "acme",
        repository_key=(models.ForgeProvider.GITHUB, "github.com", "123"),
        result=models.CIResult.PASSED,
        captured_between=(T0, T0 + timedelta(seconds=1)),
        limit=10,
        workflow_name=value,
    )
    assert len(rows) == 1
    assert rows[0].workflow_name == value
    assert rows[0].reason == value
    assert rows[0].run_url == nonempty
    assert (
        postgres_store.read_ci_outcome_by_run(
            "acme", models.CIProvider.GITHUB_ACTIONS, "run-1", run_attempt=None
        )
        == rows[0]
    )
    push = fact("pushes", clone_url=value)
    assert postgres_store.store_push(push)
    assert postgres_store.read_pushes("acme") == [push]
    postgres_store.quarantine_fact(
        "acme", FactTable.PUSHES, push.push_id, reason=nonempty
    )
    assert postgres_store.read_quarantine_log("acme")[0].reason == nonempty
    assert postgres_store.read_pushes("acme") == []
    with postgres_engine.connect() as connection:
        stored = connection.execute(
            text("SELECT workflow_name, reason FROM ci_outcomes")
        ).one()
        assert stored == (value, value)


def test_compatibility_projection_decodes_opaque_content_without_raw(
    postgres_store, postgres_engine
):
    output = [
        models.InferenceMessage(
            role="assistant",
            parts=[
                models.TextPart(content="nul\x00and\ud800"),
                models.ToolCallPart(
                    id="tool-2", name="Edit", arguments={"value": float("nan")}
                ),
                models.ToolCallPart(
                    id="tool-1", name="Edit", arguments={"value": 10**500}
                ),
                models.ToolCallPart(id="tool-2", name="Edit"),
            ],
        )
    ]
    call = fact("inference_calls", output_messages=output, raw={"private": "unused"})
    assert postgres_store.store_inference_call(call)
    loaded = postgres_store.read_inference_calls("acme")[0]
    assert loaded.output_messages[0].parts[0].content == "nul\ufffdand\ufffd"
    assert loaded.output_messages[0].parts[1].arguments == {"value": None}
    assert loaded.output_messages[0].parts[2].arguments == {"value": 10**500}
    statements = []

    def track(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", track)
    try:
        rows = postgres_store.read_compatibility_inference_evidence("acme", "session-1")
    finally:
        event.remove(postgres_engine, "before_cursor_execute", track)
    assert [row.tool_call_ids for row in rows] == [("tool-1", "tool-2")]
    assert "inference_calls.raw" not in statements[0]
    assert "jsonb" not in statements[0].lower()
    with pytest.raises(ValueError, match="compatibility limit"):
        postgres_store.read_compatibility_inference_evidence(
            "acme", "session-1", limit=0
        )
    postgres_store.quarantine_fact(
        "acme", FactTable.INFERENCE_CALLS, call.inference_call_id, reason="test"
    )
    assert (
        postgres_store.read_compatibility_inference_evidence("acme", "session-1") == []
    )


def test_descriptive_validators_preserve_empty_null_and_trimming_contracts(
    postgres_store,
):
    outcome = fact(
        "ci_outcomes", workflow_name="  ", run_url=None, reason=None, workflow_path="  "
    )
    assert outcome.workflow_name == ""
    assert outcome.workflow_path == ""
    assert postgres_store.store_ci_outcome(outcome)
    assert postgres_store.read_ci_outcomes("acme") == [outcome]
    for name in [
        "run_url",
        "provider_result",
        "error_type",
        "source_event_type",
        "source_spec_version",
    ]:
        assert (
            getattr(fact("ci_outcomes", **{name: " padded\x00\ud800 "}), name)
            == "padded\x00\ud800"
        )
        with pytest.raises(ValidationError):
            fact("ci_outcomes", **{name: "  "})
    with pytest.raises(ValidationError):
        fact("ci_outcomes", reason="\ud800" * 4097)
    for table in ["developer_decisions", "edit_observations", "rejected_edits"]:
        with pytest.raises(ValidationError):
            fact(table, file_path="")
        assert fact(table, file_path=" padded ").file_path == " padded "
    assert fact("inference_calls", model_provider="").model_provider == ""
    assert (
        fact("inference_calls", model_provider=" padded ").model_provider == " padded "
    )
