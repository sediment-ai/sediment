# SPDX-License-Identifier: AGPL-3.0-or-later
"""Store each half of a split tool call as a Fact (ADR 0033).

The revision only adds a table and widens one CHECK, so it accepts a database
that already holds Facts.
"""

from alembic import op

revision = "0023_tool_call_observations"
down_revision = "0022_capture_evidence"
branch_labels = None
depends_on = None

_FACT_TABLES = (
    "inference_calls",
    "developer_decisions",
    "ci_outcomes",
    "pushes",
    "pull_request_merges",
    "pull_request_revisions",
    "edit_observations",
    "rejected_edits",
    "retry_linkages",
    "vendor_retention_observations",
    "tool_call_observations",
    "session_commit_observations",
    "repository_renames",
    "compute_allocations",
)

_STATEMENTS = (
    "ALTER TABLE fact_quarantine DROP CONSTRAINT ck_quarantine_table, "
    "ADD CONSTRAINT ck_quarantine_table CHECK (fact_table IN "
    f"({', '.join(repr(name) for name in _FACT_TABLES)}))",
    r"""
    CREATE TABLE tool_call_observations (
        observation_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        user_id TEXT,
        agent_harness TEXT NOT NULL,
        client_id TEXT NOT NULL,
        attestation TEXT NOT NULL,
        phase TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        call_ref_kind TEXT,
        call_ref_id TEXT,
        verdict_kind TEXT,
        file_paths TEXT[] NOT NULL,
        tool_input TEXT,
        tool_input_sha256 TEXT,
        submicrosecond_ns BIGINT NOT NULL,
        CONSTRAINT ck_tool_calls_submicrosecond CHECK (submicrosecond_ns BETWEEN 0 AND 999
            AND (occurred_at IS NOT NULL OR submicrosecond_ns = 0)),
        occurred_at TIMESTAMP WITH TIME ZONE,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        raw JSON NOT NULL,
        ingest_transformations JSON DEFAULT '[]' NOT NULL,
        PRIMARY KEY (observation_id),
        CONSTRAINT ck_tool_calls_observation_id CHECK (observation_id <> '' AND
            observation_id = btrim(observation_id, E' \t\n\r')),
        CONSTRAINT ck_tool_calls_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_tool_calls_session_id CHECK (session_id <> '' AND session_id =
            btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_tool_calls_user_id CHECK (user_id IS NULL OR (user_id <> '' AND
            user_id = btrim(user_id, E' \t\n\r'))),
        CONSTRAINT ck_tool_calls_agent_harness CHECK (agent_harness IN ('claude-code',
            'copilot', 'codex', 'cursor', 'pi')),
        CONSTRAINT ck_tool_calls_attestation CHECK (attestation IN ('client_self_asserted',
            'gateway', 'ci_integration', 'platform', 'forge_hmac')),
        CONSTRAINT ck_tool_calls_call_ref_kind CHECK (call_ref_kind IN ('model_call',
            'tool_call')),
        CONSTRAINT ck_tool_calls_client_id CHECK (client_id <> '' AND client_id =
            btrim(client_id, E' \t\n\r')),
        CONSTRAINT ck_tool_calls_call_ref_id CHECK (call_ref_id IS NULL OR (call_ref_id <>
            '' AND call_ref_id = btrim(call_ref_id, E' \t\n\r'))),
        CONSTRAINT ck_tool_calls_call_ref_complete CHECK ((call_ref_kind IS NULL) =
            (call_ref_id IS NULL)),
        CONSTRAINT ck_tool_calls_tool_name CHECK (tool_name <> ''),
        CONSTRAINT ck_tool_calls_phase CHECK (phase IN ('decision', 'result')),
        CONSTRAINT ck_tool_calls_verdict_kind CHECK (verdict_kind IN ('explicit_accept',
            'explicit_reject', 'implicit_apply', 'policy_deny', 'auto_classifier_deny')),
        CONSTRAINT ck_tool_calls_half CHECK (CASE phase WHEN 'decision' THEN verdict_kind IS
            NOT NULL AND occurred_at IS NOT NULL AND cardinality(file_paths) = 0 AND
            tool_input IS NULL ELSE verdict_kind IS NULL AND call_ref_id IS NOT NULL END),
        CONSTRAINT ck_tool_calls_file_paths CHECK (array_position(file_paths, NULL) IS NULL
            AND array_position(file_paths, '') IS NULL),
        CONSTRAINT ck_tool_calls_tool_input_sha256 CHECK ((tool_input IS NULL) =
            (tool_input_sha256 IS NULL) AND (tool_input_sha256 IS NULL OR tool_input_sha256
            ~ '^[0-9a-f]{64}$'))
    )
    """,
    r"""
    CREATE INDEX ix_tool_call_observations_session_captured ON tool_call_observations
        (org_id, session_id, captured_at)
    """,
    r"""
    CREATE INDEX ix_tool_calls_session_time ON tool_call_observations (org_id, session_id,
        occurred_at, observation_id)
    """,
    r"""
    CREATE UNIQUE INDEX uq_tool_calls_decision ON tool_call_observations (org_id,
        agent_harness, session_id, client_id, attestation, tool_name, call_ref_kind,
        call_ref_id, user_id, occurred_at, submicrosecond_ns, verdict_kind) NULLS NOT DISTINCT WHERE phase =
        'decision' AND call_ref_id IS NOT NULL
    """,
    r"""
    CREATE UNIQUE INDEX uq_tool_calls_result ON tool_call_observations (org_id,
        agent_harness, session_id, client_id, attestation, tool_name, call_ref_kind,
        call_ref_id, user_id, occurred_at, submicrosecond_ns, tool_input_sha256) NULLS NOT DISTINCT WHERE phase
        = 'result' AND occurred_at IS NOT NULL
    """,
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("Tool-call observations are forward-only")
