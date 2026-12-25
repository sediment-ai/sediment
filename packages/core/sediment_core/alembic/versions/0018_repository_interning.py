# SPDX-License-Identifier: AGPL-3.0-or-later
"""Intern tenant-scoped Repository identities (ADR 0001, ADR 0003).

Revision ID: 0018_repository_interning
Revises: 0017_session_commit_lookup

Drops and recreates the six repository-scoped Fact tables around one
``repositories`` table. It migrates no data, so it refuses a database that
contains any Fact, Session, or Quarantine record before it changes a table.
Start from a fresh database (see ``docs/operate/maintain.md``).
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import Connection, exists, literal, select, table as sql_table, text

from sediment_core.postgres_migrations import MigrationError

revision = "0018_repository_interning"
down_revision = "0017_session_commit_lookup"
branch_labels = None
depends_on = None

_REPOSITORY_FACT_TABLES = (
    "ci_outcomes",
    "pushes",
    "session_commit_observations",
    "pull_request_merges",
    "pull_request_revisions",
    "repository_renames",
)
_POPULATED_TABLES = (
    *_REPOSITORY_FACT_TABLES,
    "compute_allocations",
    "developer_decisions",
    "edit_observations",
    "fact_quarantine",
    "inference_calls",
    "rejected_edits",
    "retry_linkages",
    "sessions",
)

_CREATE = (
    r"""
    CREATE TABLE repositories (
        repository_pk BIGINT GENERATED ALWAYS AS IDENTITY NOT NULL,
        org_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        host TEXT NOT NULL,
        provider_repository_id TEXT NOT NULL,
        PRIMARY KEY (repository_pk),
        CONSTRAINT uq_repositories_identity UNIQUE (org_id, provider, host, provider_repository_id),
        CONSTRAINT uq_repositories_org_pk UNIQUE (org_id, repository_pk),
        CONSTRAINT ck_repositories_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_repositories_provider CHECK (provider IN ('github')),
        CONSTRAINT ck_repositories_host CHECK (length(host) <= 253 AND host ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$'),
        CONSTRAINT ck_repositories_provider_repository_id CHECK (provider_repository_id ~ '^[1-9][0-9]{0,19}$')
    )
    """,
    r"""
    CREATE TABLE ci_outcomes (
        schema_version BIGINT NOT NULL,
        outcome_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        provider TEXT NOT NULL,
        run_id TEXT NOT NULL,
        run_attempt BIGINT,
        repo TEXT,
        commit_sha TEXT NOT NULL,
        branch TEXT NOT NULL,
        result TEXT NOT NULL,
        workflow_name TEXT NOT NULL,
        workflow_id TEXT,
        workflow_path TEXT,
        run_url TEXT,
        provider_result TEXT,
        error_type TEXT,
        reason TEXT,
        source_event_type TEXT,
        source_spec_version TEXT,
        source_event_id TEXT,
        pr_number BIGINT,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        raw TEXT NOT NULL,
        PRIMARY KEY (outcome_id),
        CONSTRAINT fk_ci_outcomes_repository FOREIGN KEY(org_id, repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT ck_ci_outcomes_schema_version CHECK (schema_version = 2),
        CONSTRAINT ck_ci_outcomes_outcome_id CHECK (outcome_id <> '' AND outcome_id = btrim(outcome_id, E' \t\n\r')),
        CONSTRAINT ck_ci_outcomes_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_ci_outcomes_provider CHECK (provider IN ('github_actions', 'jenkins', 'gitlab_ci', 'circleci', 'buildkite', 'other')),
        CONSTRAINT ck_ci_outcomes_run_id CHECK (run_id <> '' AND run_id = btrim(run_id, E' \t\n\r')),
        CONSTRAINT ck_ci_outcomes_run_attempt CHECK (run_attempt IS NULL OR run_attempt BETWEEN 1 AND 9223372036854775807),
        CONSTRAINT ck_ci_outcomes_repo CHECK (repo IS NULL OR (repo = lower(repo) AND repo ~ '^[^/]+/[^/]+$')),
        CONSTRAINT ck_ci_outcomes_commit_sha CHECK (commit_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_ci_outcomes_branch CHECK (branch NOT LIKE 'refs/heads/%' AND branch = btrim(branch, E' \t\n\r')),
        CONSTRAINT ck_ci_outcomes_result CHECK (result IN ('passed', 'failed', 'error', 'timed_out', 'cancelled', 'skipped', 'neutral', 'unknown')),
        CONSTRAINT ck_ci_outcomes_workflow_id CHECK (workflow_id IS NULL OR (workflow_id <> '' AND workflow_id = btrim(workflow_id, E' \t\n\r'))),
        CONSTRAINT ck_ci_outcomes_source_event_id CHECK (source_event_id IS NULL OR (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_ci_outcomes_pr_number CHECK (pr_number IS NULL OR pr_number BETWEEN 1 AND 9223372036854775807)
    )
    """,
    r"""
    CREATE INDEX ix_ci_failure_lookup
        ON ci_outcomes (org_id, repository_pk, result, captured_at, outcome_id)
    """,
    "CREATE INDEX ix_ci_org_commit ON ci_outcomes (org_id, commit_sha)",
    "CREATE INDEX ix_ci_org_run ON ci_outcomes (org_id, run_id)",
    r"""
    CREATE INDEX ix_ci_outcomes_org_time
        ON ci_outcomes (org_id, captured_at, outcome_id)
    """,
    "CREATE INDEX ix_ci_outcomes_repo ON ci_outcomes (org_id, repo)",
    r"""
    CREATE INDEX ix_ci_repo_commit
        ON ci_outcomes (org_id, repository_pk, commit_sha, captured_at, outcome_id)
    """,
    r"""
    CREATE UNIQUE INDEX uq_ci_run
        ON ci_outcomes (org_id, repository_pk, provider, run_id, run_attempt)
        NULLS NOT DISTINCT
    """,
    r"""
    CREATE TABLE pushes (
        schema_version BIGINT NOT NULL,
        push_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        repo TEXT,
        clone_url TEXT NOT NULL,
        ref TEXT NOT NULL,
        before_sha TEXT NOT NULL,
        after_sha TEXT NOT NULL,
        forced BOOLEAN NOT NULL,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (push_id),
        CONSTRAINT fk_pushes_repository FOREIGN KEY(org_id, repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT ck_pushes_push_id CHECK (push_id <> '' AND push_id = btrim(push_id, E' \t\n\r')),
        CONSTRAINT ck_pushes_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_pushes_repo CHECK (repo IS NULL OR (repo = lower(repo) AND repo ~ '^[^/]+/[^/]+$')),
        CONSTRAINT ck_pushes_ref CHECK (ref <> '' AND ref = btrim(ref, E' \t\n\r')),
        CONSTRAINT ck_pushes_before_sha CHECK (before_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_pushes_after_sha CHECK (after_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_pushes_schema_version CHECK (schema_version = 2)
    )
    """,
    "CREATE INDEX ix_pushes_org_time ON pushes (org_id, captured_at, push_id)",
    "CREATE INDEX ix_pushes_repo ON pushes (org_id, repo)",
    r"""
    CREATE INDEX ix_pushes_repo_after
        ON pushes (org_id, repository_pk, after_sha, captured_at, push_id)
    """,
    r"""
    CREATE UNIQUE INDEX uq_pushes_natural
        ON pushes (org_id, repository_pk, ref, before_sha, after_sha)
    """,
    r"""
    CREATE TABLE session_commit_observations (
        schema_version BIGINT NOT NULL,
        observation_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        repo TEXT NOT NULL,
        commit_sha TEXT NOT NULL,
        session_id TEXT NOT NULL,
        source_push_id TEXT NOT NULL,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (observation_id),
        CONSTRAINT fk_session_commit_observations_repository FOREIGN KEY(org_id, repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT ck_session_commit_observations_schema_version CHECK (schema_version = 2),
        CONSTRAINT ck_session_commit_observations_observation_id CHECK (observation_id <> '' AND observation_id = btrim(observation_id, E' \t\n\r')),
        CONSTRAINT ck_session_commit_observations_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_session_commit_observations_repo CHECK (repo = lower(repo) AND repo ~ '^[^/]+/[^/]+$'),
        CONSTRAINT ck_session_commit_observations_commit_sha CHECK (commit_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_session_commit_observations_session_id CHECK (session_id <> '' AND session_id = btrim(session_id, E' \t\n\r')),
        CONSTRAINT ck_session_commit_observations_source_push_id CHECK (source_push_id <> '' AND source_push_id = btrim(source_push_id, E' \t\n\r'))
    )
    """,
    r"""
    CREATE INDEX ix_session_commit_observations_as_of
        ON session_commit_observations (org_id, captured_at, observation_id)
    """,
    r"""
    CREATE INDEX ix_session_commit_observations_org_commit
        ON session_commit_observations (org_id, commit_sha)
    """,
    r"""
    CREATE INDEX ix_session_commit_observations_org_session_time
        ON session_commit_observations (org_id, session_id, captured_at)
    """,
    r"""
    CREATE INDEX ix_session_commit_observations_repo
        ON session_commit_observations (org_id, repo)
    """,
    r"""
    CREATE UNIQUE INDEX uq_session_commit_observations_edge
        ON session_commit_observations (org_id, repository_pk, commit_sha, session_id)
    """,
    r"""
    CREATE TABLE pull_request_merges (
        schema_version BIGINT NOT NULL,
        merge_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        head_repository_pk BIGINT,
        repo TEXT NOT NULL,
        pr_number BIGINT NOT NULL,
        head_repo TEXT,
        head_ref TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        base_ref TEXT NOT NULL,
        base_sha TEXT NOT NULL,
        merge_commit_sha TEXT NOT NULL,
        merged_at TIMESTAMP WITH TIME ZONE NOT NULL,
        source_event_id TEXT,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (merge_id),
        CONSTRAINT ck_pr_merges_merge_commit_sha CHECK (merge_commit_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT fk_pull_request_merges_repository FOREIGN KEY(org_id, repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT fk_pull_request_merges_head_repository FOREIGN KEY(org_id, head_repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT ck_pr_merges_merge_id CHECK (merge_id <> '' AND merge_id = btrim(merge_id, E' \t\n\r')),
        CONSTRAINT ck_pr_merges_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_pr_merges_repo CHECK (repo = lower(repo) AND repo ~ '^[^/]+/[^/]+$'),
        CONSTRAINT ck_pr_merges_pr_number CHECK (pr_number BETWEEN 1 AND 9223372036854775807),
        CONSTRAINT ck_pr_merges_head_repo CHECK (head_repo IS NULL OR (head_repo = lower(head_repo) AND head_repo ~ '^[^/]+/[^/]+$')),
        CONSTRAINT ck_pr_merges_head_repository_complete CHECK ((head_repo IS NULL) = (head_repository_pk IS NULL)),
        CONSTRAINT ck_pr_merges_head_ref CHECK (head_ref <> '' AND head_ref NOT LIKE 'refs/heads/%' AND head_ref = btrim(head_ref, E' \t\n\r')),
        CONSTRAINT ck_pr_merges_head_sha CHECK (head_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_pr_merges_base_ref CHECK (base_ref <> '' AND base_ref NOT LIKE 'refs/heads/%' AND base_ref = btrim(base_ref, E' \t\n\r')),
        CONSTRAINT ck_pr_merges_base_sha CHECK (base_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_pr_merges_source_event_id CHECK (source_event_id IS NULL OR (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_pull_request_merges_schema_version CHECK (schema_version = 2)
    )
    """,
    r"""
    CREATE INDEX ix_pull_request_merges_head_repo
        ON pull_request_merges (org_id, head_repo)
    """,
    r"""
    CREATE INDEX ix_pull_request_merges_head_repository
        ON pull_request_merges (org_id, head_repository_pk)
    """,
    r"""
    CREATE INDEX ix_pull_request_merges_org_repo
        ON pull_request_merges (org_id, repository_pk, merged_at)
    """,
    "CREATE INDEX ix_pull_request_merges_repo ON pull_request_merges (org_id, repo)",
    r"""
    CREATE UNIQUE INDEX uq_pull_request_merges_natural
        ON pull_request_merges (org_id, repository_pk, pr_number)
    """,
    r"""
    CREATE TABLE pull_request_revisions (
        schema_version BIGINT NOT NULL,
        revision_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        head_repository_pk BIGINT,
        repo TEXT NOT NULL,
        pr_number BIGINT NOT NULL,
        head_repo TEXT,
        head_ref TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        base_ref TEXT NOT NULL,
        base_sha TEXT NOT NULL,
        previous_head_sha TEXT,
        source_event_id TEXT,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (revision_id),
        CONSTRAINT ck_pr_revisions_previous_head_sha CHECK (previous_head_sha IS NULL OR (previous_head_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$')),
        CONSTRAINT fk_pull_request_revisions_repository FOREIGN KEY(org_id, repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT fk_pull_request_revisions_head_repository FOREIGN KEY(org_id, head_repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT ck_pr_revisions_revision_id CHECK (revision_id <> '' AND revision_id = btrim(revision_id, E' \t\n\r')),
        CONSTRAINT ck_pr_revisions_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_pr_revisions_repo CHECK (repo = lower(repo) AND repo ~ '^[^/]+/[^/]+$'),
        CONSTRAINT ck_pr_revisions_pr_number CHECK (pr_number BETWEEN 1 AND 9223372036854775807),
        CONSTRAINT ck_pr_revisions_head_repo CHECK (head_repo IS NULL OR (head_repo = lower(head_repo) AND head_repo ~ '^[^/]+/[^/]+$')),
        CONSTRAINT ck_pr_revisions_head_repository_complete CHECK ((head_repo IS NULL) = (head_repository_pk IS NULL)),
        CONSTRAINT ck_pr_revisions_head_ref CHECK (head_ref <> '' AND head_ref NOT LIKE 'refs/heads/%' AND head_ref = btrim(head_ref, E' \t\n\r')),
        CONSTRAINT ck_pr_revisions_head_sha CHECK (head_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_pr_revisions_base_ref CHECK (base_ref <> '' AND base_ref NOT LIKE 'refs/heads/%' AND base_ref = btrim(base_ref, E' \t\n\r')),
        CONSTRAINT ck_pr_revisions_base_sha CHECK (base_sha ~ '^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),
        CONSTRAINT ck_pr_revisions_source_event_id CHECK (source_event_id IS NULL OR (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r'))),
        CONSTRAINT ck_pull_request_revisions_schema_version CHECK (schema_version = 2)
    )
    """,
    r"""
    CREATE INDEX ix_pull_request_revisions_head_repo
        ON pull_request_revisions (org_id, head_repo)
    """,
    r"""
    CREATE INDEX ix_pull_request_revisions_head_repository
        ON pull_request_revisions (org_id, head_repository_pk)
    """,
    r"""
    CREATE INDEX ix_pull_request_revisions_org_repo_pr
        ON pull_request_revisions (org_id, repository_pk, pr_number)
    """,
    r"""
    CREATE INDEX ix_pull_request_revisions_repo
        ON pull_request_revisions (org_id, repo)
    """,
    r"""
    CREATE UNIQUE INDEX uq_pull_request_revisions_natural
        ON pull_request_revisions (org_id, repository_pk, pr_number, head_sha, base_sha)
    """,
    r"""
    CREATE TABLE repository_renames (
        schema_version BIGINT NOT NULL,
        rename_id TEXT NOT NULL,
        org_id TEXT NOT NULL,
        repository_pk BIGINT NOT NULL,
        old_repo TEXT NOT NULL,
        new_repo TEXT NOT NULL,
        source_event_id TEXT,
        occurred_at TIMESTAMP WITH TIME ZONE,
        captured_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (rename_id),
        CONSTRAINT fk_repository_renames_repository FOREIGN KEY(org_id, repository_pk) REFERENCES repositories (org_id, repository_pk),
        CONSTRAINT ck_repository_renames_schema_version CHECK (schema_version = 1),
        CONSTRAINT ck_repository_renames_rename_id CHECK (rename_id <> '' AND rename_id = btrim(rename_id, E' \t\n\r')),
        CONSTRAINT ck_repository_renames_org_id CHECK (org_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
        CONSTRAINT ck_repository_renames_old_repo CHECK (old_repo = lower(old_repo) AND old_repo ~ '^[^/]+/[^/]+$'),
        CONSTRAINT ck_repository_renames_new_repo CHECK (new_repo = lower(new_repo) AND new_repo ~ '^[^/]+/[^/]+$'),
        CONSTRAINT ck_repository_renames_distinct_names CHECK (old_repo <> new_repo),
        CONSTRAINT ck_repository_renames_source_event_id CHECK (source_event_id IS NULL OR (source_event_id <> '' AND source_event_id = btrim(source_event_id, E' \t\n\r')))
    )
    """,
    r"""
    CREATE INDEX ix_repository_renames_as_of
        ON repository_renames (org_id, captured_at, rename_id)
    """,
    r"""
    CREATE INDEX ix_repository_renames_new_repo
        ON repository_renames (org_id, new_repo)
    """,
    r"""
    CREATE INDEX ix_repository_renames_old_repo
        ON repository_renames (org_id, old_repo)
    """,
    r"""
    CREATE INDEX ix_repository_renames_org_delivery
        ON repository_renames (org_id, source_event_id)
        WHERE source_event_id IS NOT NULL
    """,
    r"""
    CREATE INDEX ix_repository_renames_repository
        ON repository_renames (org_id, repository_pk)
    """,
    r"""
    CREATE UNIQUE INDEX uq_repository_renames_delivery
        ON repository_renames (org_id, repository_pk, source_event_id)
        WHERE source_event_id IS NOT NULL
    """,
)


def refuse_facts(connection: Connection) -> None:
    """Raise if any source table holds a row, whatever the earlier revision."""
    tables = [
        table
        for table in _POPULATED_TABLES
        if connection.scalar(
            text("SELECT to_regclass(:name)"), {"name": f"public.{table}"}
        )
    ]
    if not tables:
        return
    # Hold off writers, so no Fact can arrive between the check and the drop.
    connection.execute(text(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE"))
    populated = [
        table
        for table in tables
        if connection.scalar(
            select(exists(select(literal(1)).select_from(sql_table(table))))
        )
    ]
    if populated:
        raise MigrationError(
            "cannot intern repository identities in a database that contains "
            f"Facts ({', '.join(populated)}); no table changed. Create a fresh "
            "PostgreSQL 17 database and run `sediment db upgrade` there "
            "(see docs/operate/maintain.md)"
        )


def upgrade() -> None:
    refuse_facts(op.get_bind())
    for table in _REPOSITORY_FACT_TABLES:
        op.execute(f"DROP TABLE {table}")
    for statement in _CREATE:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("repository identity interning is forward-only")
