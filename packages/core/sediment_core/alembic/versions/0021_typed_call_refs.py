# SPDX-License-Identifier: AGPL-3.0-or-later
"""Type call references and define edit Fact identities (ADR 0003, ADR 0023).

Revision ID: 0021_typed_call_refs
Revises: 0020_session_identity

An existing reference doesn't say whether it names a model call or a tool call,
and an existing decision doesn't say who refused a change. Nothing can recover
either, so the migration refuses a database that contains any Fact, Session or
Quarantine record before it changes a table. Start from a fresh database (see
``docs/operate/maintain.md``).
"""

from alembic import op
from sqlalchemy import Connection, exists, inspect, literal, select, table, text

from sediment_core.postgres_migrations import MigrationError

revision = "0021_typed_call_refs"
down_revision = "0020_session_identity"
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
)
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
    "session_commit_observations",
    "repository_renames",
    "compute_allocations",
)
_TRIM = r"E' \t\n\r'"

_STATEMENTS = (
    # Every recreated table is empty, so nothing depends on its old rows.
    "DROP TABLE inference_call_aliases, developer_decisions, "
    "edit_observations, rejected_edits",
    "ALTER TABLE inference_calls DROP COLUMN call_alias_count, "
    "DROP CONSTRAINT ck_inference_calls_gateway_provider, "
    "ADD CONSTRAINT ck_inference_calls_gateway_provider "
    "CHECK (gateway_provider IN ('litellm'))",
    # One model call ID can belong to a call in each of two Sessions.
    "DROP INDEX uq_inference_calls_model_call",
    "CREATE UNIQUE INDEX uq_inference_calls_model_call ON inference_calls "
    "(org_id, session_id, gateway_provider, model_call_id) "
    "WHERE model_call_id IS NOT NULL",
    "ALTER TABLE retry_linkages DROP CONSTRAINT ck_retry_linkages_tool_name, "
    "ADD CONSTRAINT ck_retry_linkages_tool_name "
    f"CHECK (tool_name <> '' AND tool_name = btrim(tool_name, {_TRIM}))",
    "ALTER TABLE fact_quarantine DROP CONSTRAINT ck_quarantine_table, "
    "ADD CONSTRAINT ck_quarantine_table CHECK (fact_table IN "
    f"({', '.join(repr(name) for name in _FACT_TABLES)}))",
    r"""
    CREATE TABLE inference_call_aliases (
        inference_call_id TEXT NOT NULL,
        ordinal BIGINT NOT NULL,
        org_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        alias_kind TEXT NOT NULL,
        call_ref_id TEXT NOT NULL,
        CONSTRAINT pk_inference_call_aliases PRIMARY KEY (inference_call_id, ordinal),
        CONSTRAINT ck_inference_call_aliases_ordinal CHECK (ordinal >= 0),
        CONSTRAINT ck_inference_call_aliases_org_id CHECK (org_id ~
            '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_inference_call_aliases_session_id CHECK (session_id <> '' AND session_id
            = btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_inference_call_aliases_alias_kind CHECK (alias_kind IN ('model_call',
            'tool_call')),
        CONSTRAINT ck_inference_call_aliases_call_ref_id CHECK (call_ref_id <> '' AND
            call_ref_id = btrim(call_ref_id, E' \t\n\r')),
        FOREIGN KEY(inference_call_id) REFERENCES inference_calls (inference_call_id) ON DELETE
            CASCADE
    )
    """,
    r"""
    CREATE INDEX ix_inference_call_aliases_lookup ON inference_call_aliases USING hash
        ((ARRAY[org_id, session_id, alias_kind, call_ref_id]))
    """,
    r"""
    CREATE TABLE developer_decisions (
        decision_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        user_id TEXT,
        agent_harness TEXT NOT NULL,
        source_event_id TEXT,
        verdict_kind TEXT NOT NULL,
        interaction_mode TEXT NOT NULL,
        file_path TEXT,
        tool_name TEXT,
        commit_sha TEXT,
        call_ref_kind TEXT,
        call_ref_id TEXT,
        occurred_at TIMESTAMP WITH TIME ZONE,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        raw JSON NOT NULL,
        ingest_transformations JSON DEFAULT '[]' NOT NULL,
        PRIMARY KEY (decision_id),
        CONSTRAINT ck_decisions_decision_id CHECK (decision_id <> '' AND decision_id =
            btrim(decision_id, E' \t\n\r')),
        CONSTRAINT ck_decisions_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_decisions_session_id CHECK (session_id <> '' AND session_id =
            btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_decisions_user_id CHECK (user_id IS NULL OR (user_id <> '' AND user_id =
            btrim(user_id, E' \t\n\r'))),
        CONSTRAINT ck_decisions_agent_harness CHECK (agent_harness IN ('claude-code',
            'copilot', 'codex', 'cursor', 'pi')),
        CONSTRAINT ck_decisions_call_ref_kind CHECK (call_ref_kind IN ('model_call',
            'tool_call')),
        CONSTRAINT ck_decisions_source_event_id CHECK (source_event_id IS NULL OR
            (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_decisions_call_ref_id CHECK (call_ref_id IS NULL OR (call_ref_id <> ''
            AND call_ref_id = btrim(call_ref_id, E' \t\n\r'))),
        CONSTRAINT ck_decisions_file_path CHECK (file_path <> ''),
        CONSTRAINT ck_decisions_call_ref_complete CHECK ((call_ref_kind IS NULL) = (call_ref_id
            IS NULL)),
        CONSTRAINT ck_decisions_verdict_kind CHECK (verdict_kind IN ('explicit_accept',
            'explicit_reject', 'implicit_apply', 'policy_deny', 'auto_classifier_deny')),
        CONSTRAINT ck_decisions_tool_name CHECK (tool_name <> ''),
        CONSTRAINT ck_decisions_interaction_mode CHECK (interaction_mode IN ('agent',
            'inline')),
        CONSTRAINT ck_decisions_commit_sha CHECK (commit_sha IS NULL OR (commit_sha ~
            '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'))
    )
    """,
    r"""
    CREATE INDEX ix_decisions_session_time ON developer_decisions (org_id, session_id,
        occurred_at, decision_id)
    """,
    r"""
    CREATE INDEX ix_developer_decisions_session_captured ON developer_decisions (org_id,
        session_id, captured_at)
    """,
    r"""
    CREATE UNIQUE INDEX uq_decisions_applied ON developer_decisions (org_id, agent_harness,
        session_id, call_ref_id, file_path) NULLS NOT DISTINCT WHERE source_event_id IS NULL
        AND occurred_at IS NULL AND call_ref_kind = 'tool_call' AND verdict_kind =
        'implicit_apply'
    """,
    r"""
    CREATE UNIQUE INDEX uq_decisions_source ON developer_decisions (org_id, agent_harness,
        session_id, source_event_id, file_path) NULLS NOT DISTINCT WHERE source_event_id IS NOT
        NULL
    """,
    r"""
    CREATE UNIQUE INDEX uq_decisions_timed ON developer_decisions (org_id, agent_harness,
        session_id, occurred_at, call_ref_kind, call_ref_id, file_path, verdict_kind,
        interaction_mode) NULLS NOT DISTINCT WHERE source_event_id IS NULL AND occurred_at IS
        NOT NULL AND (call_ref_id IS NOT NULL OR file_path IS NOT NULL)
    """,
    r"""
    CREATE TABLE edit_observations (
        observation_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        user_id TEXT,
        agent_harness TEXT NOT NULL,
        source_event_id TEXT,
        call_ref_kind TEXT NOT NULL,
        call_ref_id TEXT NOT NULL,
        tool_name TEXT,
        operation TEXT NOT NULL,
        file_path TEXT NOT NULL,
        edit_part_index BIGINT,
        applied_text TEXT NOT NULL,
        removed_text TEXT,
        context_before TEXT,
        context_after TEXT,
        context_coverage TEXT NOT NULL,
        observed_file_text TEXT NOT NULL,
        external_lines_added BIGINT,
        external_lines_removed BIGINT,
        occurred_at TIMESTAMP WITH TIME ZONE NOT NULL,
        observed_at TIMESTAMP WITH TIME ZONE,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        raw JSON NOT NULL,
        ingest_transformations JSON DEFAULT '[]' NOT NULL,
        PRIMARY KEY (observation_id),
        CONSTRAINT ck_edit_observations_observation_id CHECK (observation_id <> '' AND
            observation_id = btrim(observation_id, E' \t\n\r')),
        CONSTRAINT ck_edit_observations_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_edit_observations_session_id CHECK (session_id <> '' AND session_id =
            btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_edit_observations_user_id CHECK (user_id IS NULL OR (user_id <> '' AND
            user_id = btrim(user_id, E' \t\n\r'))),
        CONSTRAINT ck_edit_observations_agent_harness CHECK (agent_harness IN ('claude-code',
            'copilot', 'codex', 'cursor', 'pi')),
        CONSTRAINT ck_edit_observations_call_ref_kind CHECK (call_ref_kind IN ('model_call',
            'tool_call')),
        CONSTRAINT ck_edit_observations_source_event_id CHECK (source_event_id IS NULL OR
            (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_edit_observations_call_ref_id CHECK (call_ref_id IS NULL OR (call_ref_id
            <> '' AND call_ref_id = btrim(call_ref_id, E' \t\n\r'))),
        CONSTRAINT ck_edit_observations_file_path CHECK (file_path <> ''),
        CONSTRAINT ck_edit_observations_tool_name CHECK (tool_name <> ''),
        CONSTRAINT ck_edit_observations_operation CHECK (operation IN ('create', 'replace',
            'delete', 'rename')),
        CONSTRAINT ck_edit_observations_edit_part_index CHECK (edit_part_index IS NULL OR
            edit_part_index >= 0),
        CONSTRAINT ck_edit_observations_context_coverage CHECK (CASE context_coverage WHEN
            'complete' THEN num_nulls(context_before, context_after) = 0 WHEN 'partial' THEN
            num_nulls(context_before, context_after) < 2 WHEN 'unknown' THEN
            num_nulls(context_before, context_after) = 2 ELSE false END),
        CONSTRAINT ck_edit_observations_external_counts CHECK ((external_lines_added IS NULL OR
            external_lines_added >= 0) AND (external_lines_removed IS NULL OR
            external_lines_removed >= 0))
    )
    """,
    r"""
    CREATE INDEX ix_edit_observations_session_captured ON edit_observations (org_id,
        session_id, captured_at)
    """,
    r"""
    CREATE INDEX ix_edit_observations_session_time ON edit_observations (org_id, session_id,
        occurred_at, observation_id)
    """,
    r"""
    CREATE UNIQUE INDEX uq_edit_observations_snapshot ON edit_observations (org_id,
        agent_harness, session_id, call_ref_kind, call_ref_id, file_path, edit_part_index,
        observed_at) NULLS NOT DISTINCT WHERE source_event_id IS NULL
    """,
    r"""
    CREATE UNIQUE INDEX uq_edit_observations_source ON edit_observations (org_id,
        agent_harness, session_id, source_event_id, file_path, edit_part_index) NULLS NOT
        DISTINCT WHERE source_event_id IS NOT NULL
    """,
    r"""
    CREATE TABLE rejected_edits (
        rejection_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        user_id TEXT,
        agent_harness TEXT NOT NULL,
        source_event_id TEXT,
        call_ref_kind TEXT NOT NULL,
        call_ref_id TEXT NOT NULL,
        tool_name TEXT,
        operation TEXT NOT NULL,
        file_path TEXT NOT NULL,
        edit_part_index BIGINT,
        proposed TEXT NOT NULL,
        occurred_at TIMESTAMP WITH TIME ZONE NOT NULL,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        raw JSON NOT NULL,
        ingest_transformations JSON DEFAULT '[]' NOT NULL,
        PRIMARY KEY (rejection_id),
        CONSTRAINT ck_rejected_edits_rejection_id CHECK (rejection_id <> '' AND rejection_id =
            btrim(rejection_id, E' \t\n\r')),
        CONSTRAINT ck_rejected_edits_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_rejected_edits_session_id CHECK (session_id <> '' AND session_id =
            btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_rejected_edits_user_id CHECK (user_id IS NULL OR (user_id <> '' AND
            user_id = btrim(user_id, E' \t\n\r'))),
        CONSTRAINT ck_rejected_edits_agent_harness CHECK (agent_harness IN ('claude-code',
            'copilot', 'codex', 'cursor', 'pi')),
        CONSTRAINT ck_rejected_edits_call_ref_kind CHECK (call_ref_kind IN ('model_call',
            'tool_call')),
        CONSTRAINT ck_rejected_edits_source_event_id CHECK (source_event_id IS NULL OR
            (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_rejected_edits_call_ref_id CHECK (call_ref_id IS NULL OR (call_ref_id <>
            '' AND call_ref_id = btrim(call_ref_id, E' \t\n\r'))),
        CONSTRAINT ck_rejected_edits_file_path CHECK (file_path <> ''),
        CONSTRAINT ck_rejected_edits_tool_name CHECK (tool_name <> ''),
        CONSTRAINT ck_rejected_edits_operation CHECK (operation IN ('create', 'replace',
            'delete', 'rename')),
        CONSTRAINT ck_rejected_edits_edit_part_index CHECK (edit_part_index IS NULL OR
            edit_part_index >= 0)
    )
    """,
    r"""
    CREATE INDEX ix_rejected_edits_session_captured ON rejected_edits (org_id, session_id,
        captured_at)
    """,
    r"""
    CREATE INDEX ix_rejected_edits_session_time ON rejected_edits (org_id, session_id,
        occurred_at, rejection_id)
    """,
    r"""
    CREATE UNIQUE INDEX uq_rejected_edits_part ON rejected_edits (org_id, agent_harness,
        session_id, call_ref_kind, call_ref_id, file_path, edit_part_index) NULLS NOT DISTINCT
        WHERE source_event_id IS NULL
    """,
    r"""
    CREATE UNIQUE INDEX uq_rejected_edits_source ON rejected_edits (org_id, agent_harness,
        session_id, source_event_id, file_path, edit_part_index) NULLS NOT DISTINCT WHERE
        source_event_id IS NOT NULL
    """,
    r"""
    CREATE TABLE vendor_retention_observations (
        retention_observation_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        user_id TEXT,
        agent_harness TEXT NOT NULL,
        source_event_id TEXT,
        call_ref_kind TEXT NOT NULL,
        call_ref_id TEXT NOT NULL,
        file_path TEXT NOT NULL,
        observation_delay_ms BIGINT,
        metric_kind TEXT NOT NULL,
        score FLOAT NOT NULL,
        occurred_at TIMESTAMP WITH TIME ZONE,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        raw JSON NOT NULL,
        ingest_transformations JSON DEFAULT '[]' NOT NULL,
        PRIMARY KEY (retention_observation_id),
        CONSTRAINT ck_vendor_retention_retention_observation_id CHECK (retention_observation_id
            <> '' AND retention_observation_id = btrim(retention_observation_id, E' \t\n\r')),
        CONSTRAINT ck_vendor_retention_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_vendor_retention_session_id CHECK (session_id <> '' AND session_id =
            btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_vendor_retention_user_id CHECK (user_id IS NULL OR (user_id <> '' AND
            user_id = btrim(user_id, E' \t\n\r'))),
        CONSTRAINT ck_vendor_retention_agent_harness CHECK (agent_harness IN ('claude-code',
            'copilot', 'codex', 'cursor', 'pi')),
        CONSTRAINT ck_vendor_retention_call_ref_kind CHECK (call_ref_kind IN ('model_call',
            'tool_call')),
        CONSTRAINT ck_vendor_retention_source_event_id CHECK (source_event_id IS NULL OR
            (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_vendor_retention_call_ref_id CHECK (call_ref_id IS NULL OR (call_ref_id
            <> '' AND call_ref_id = btrim(call_ref_id, E' \t\n\r'))),
        CONSTRAINT ck_vendor_retention_file_path CHECK (file_path <> ''),
        CONSTRAINT ck_vendor_retention_metric_kind CHECK (metric_kind IN
            ('four_gram_symmetric', 'no_revert')),
        CONSTRAINT ck_vendor_retention_score CHECK (score BETWEEN 0.0 AND 1.0),
        CONSTRAINT ck_vendor_retention_observation_delay_ms CHECK (observation_delay_ms IS NULL
            OR observation_delay_ms >= 0)
    )
    """,
    r"""
    CREATE INDEX ix_vendor_retention_observations_session_captured ON
        vendor_retention_observations (org_id, session_id, captured_at)
    """,
    r"""
    CREATE INDEX ix_vendor_retention_session_time ON vendor_retention_observations (org_id,
        session_id, occurred_at, retention_observation_id)
    """,
    r"""
    CREATE UNIQUE INDEX uq_vendor_retention_source ON vendor_retention_observations (org_id,
        agent_harness, session_id, source_event_id, file_path, metric_kind,
        observation_delay_ms) NULLS NOT DISTINCT WHERE source_event_id IS NOT NULL
    """,
    r"""
    CREATE UNIQUE INDEX uq_vendor_retention_window ON vendor_retention_observations (org_id,
        agent_harness, session_id, occurred_at, call_ref_kind, call_ref_id, file_path,
        metric_kind, observation_delay_ms) NULLS NOT DISTINCT WHERE source_event_id IS NULL AND
        occurred_at IS NOT NULL
    """,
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
            "cannot type call references in a database that contains Facts "
            f"({', '.join(populated)})"
            "; no table changed. Create a fresh PostgreSQL 17 database and run "
            "`sediment db upgrade` there (see docs/operate/maintain.md)"
        )


def upgrade() -> None:
    refuse_facts(op.get_bind())
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("Typed call references are forward-only")
