# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import io
import runpy
from pathlib import Path

import pytest
import sediment_core.postgres_migrations as postgres_migrations
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from sediment_core import DeveloperDecision, FactStore
from sediment_core.postgres_migrations import (
    HEAD_REVISION,
    MIGRATION_LOCK_KEY,
    MigrationError,
    RevisionState,
    inspect_revision,
    upgrade_database,
)
from sediment_core.postgres_schema import metadata


def _cursor_agent_harness_migration_sql(function: str) -> str:
    path = (
        Path(postgres_migrations.__file__).with_name("alembic")
        / "versions"
        / "0003_cursor_agent_harness.py"
    )
    assert path.exists(), "Cursor AgentHarness migration is missing"
    namespace = runpy.run_path(str(path))
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    migration = namespace[function]
    migration.__globals__["op"] = Operations(context)
    migration()
    return " ".join(output.getvalue().split())


def test_postgres_upgrade_creates_complete_schema_and_is_idempotent(
    postgres_database_factory,
) -> None:
    database_url = postgres_database_factory(migrated=False)
    assert inspect_revision(database_url).state is RevisionState.ABSENT

    upgrade_database(database_url)
    assert inspect_revision(database_url).state is RevisionState.AT_HEAD
    upgrade_database(database_url)
    assert inspect_revision(database_url).state is RevisionState.AT_HEAD

    engine = create_engine(database_url)
    try:
        assert set(inspect(engine).get_table_names()) == {
            "alembic_version",
            "sessions",
            "inference_calls",
            "inference_call_aliases",
            "developer_decisions",
            "edit_observations",
            "rejected_edits",
            "retry_linkages",
            "ci_outcomes",
            "pushes",
            "push_commits",
            "pull_request_merges",
            "pull_request_revisions",
            "session_commit_observations",
            "fact_quarantine",
            "repositories",
            "repository_renames",
            "compute_allocations",
            "vendor_retention_observations",
            "tool_call_observations",
        }
    finally:
        engine.dispose()


def test_postgres_baseline_matches_live_metadata(postgres_database_url) -> None:
    engine = create_engine(postgres_database_url)
    try:
        database = inspect(engine)
        for table_name, table in metadata.tables.items():
            assert {column["name"] for column in database.get_columns(table_name)} == {
                column.name for column in table.columns
            }
            assert set(
                database.get_pk_constraint(table_name)["constrained_columns"]
            ) == {column.name for column in table.primary_key.columns}
            expected_indexes = {index.name for index in table.indexes} | {
                constraint.name
                for constraint in table.constraints
                if constraint.__visit_name__ == "unique_constraint"
            }
            assert {
                index["name"] for index in database.get_indexes(table_name)
            } == expected_indexes
            assert {
                check["name"] for check in database.get_check_constraints(table_name)
            } == {
                constraint.name
                for constraint in table.constraints
                if constraint.__visit_name__ == "table_or_column_check_constraint"
            }
    finally:
        engine.dispose()


def test_postgres_autogenerate_reports_no_metadata_drift(
    postgres_database_url,
) -> None:
    engine = create_engine(postgres_database_url)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(
                connection,
                opts={"compare_type": True},
            )
            assert compare_metadata(context, metadata) == []
    finally:
        engine.dispose()


def test_postgres_revision_inspection_distinguishes_behind_and_ahead(
    postgres_database_factory,
) -> None:
    behind_url = postgres_database_factory(migrated=False)
    behind_engine = create_engine(behind_url)
    try:
        with behind_engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            )
        result = inspect_revision(behind_url)
        assert result.state is RevisionState.BEHIND
        assert result.database_revision is None
        assert result.head_revision == HEAD_REVISION
    finally:
        behind_engine.dispose()

    ahead_url = postgres_database_factory(migrated=False)
    ahead_engine = create_engine(ahead_url)
    try:
        with ahead_engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            )
            connection.execute(
                text("INSERT INTO alembic_version (version_num) VALUES ('future_9999')")
            )
        result = inspect_revision(ahead_url)
        assert result.state is RevisionState.AHEAD
        assert result.database_revision == "future_9999"
        assert result.head_revision == HEAD_REVISION
    finally:
        ahead_engine.dispose()


def test_postgres_revision_inspection_known_behind_revision(
    postgres_database_factory,
) -> None:
    """A known, non-head stored revision classifies as BEHIND with that revision.

    Exercises the ``known_revision is not None`` -> BEHIND branch, which no
    existing test covered with a real revision string.
    """
    database_url = postgres_database_factory(migrated=False)
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            )
            connection.execute(
                text(
                    "INSERT INTO alembic_version (version_num) "
                    "VALUES ('0002_retry_linkages')"
                )
            )
        inspection = inspect_revision(database_url)
        assert inspection.state is RevisionState.BEHIND
        assert inspection.database_revision == "0002_retry_linkages"
        assert inspection.head_revision == HEAD_REVISION
    finally:
        engine.dispose()


def test_postgres_revision_inspection_propagates_corrupt_script_directory(
    postgres_database_factory,
    monkeypatch,
    tmp_path,
) -> None:
    """A broken script directory propagates instead of reporting AHEAD.

    A stored known-behind revision plus an unimportable version file must
    surface as ``MigrationError``, not be silently reclassified as AHEAD.
    """
    database_url = postgres_database_factory(migrated=False)
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            )
            connection.execute(
                text(
                    "INSERT INTO alembic_version (version_num) "
                    "VALUES ('0002_retry_linkages')"
                )
            )
    finally:
        engine.dispose()

    script_dir = tmp_path / "alembic"
    versions = script_dir / "versions"
    versions.mkdir(parents=True)
    real_versions = Path(postgres_migrations.__file__).with_name("alembic") / "versions"
    for path in real_versions.glob("*.py"):
        if path.name == "__init__.py":
            continue
        (versions / path.name).write_bytes(path.read_bytes())
    (versions / "0009_corrupt.py").write_text(
        'raise RuntimeError("boom during import of version file")\n'
    )

    def _corrupt_alembic_config() -> Config:
        config = Config()
        config.set_main_option("script_location", str(script_dir))
        return config

    monkeypatch.setattr(postgres_migrations, "_alembic_config", _corrupt_alembic_config)

    try:
        inspect_revision(database_url)
    except MigrationError as exc:
        assert str(exc) == "could not inspect database revision"
        assert isinstance(exc.__cause__, RuntimeError)
    else:  # pragma: no cover - assertion branch
        raise AssertionError("corrupt script directory did not raise MigrationError")


def test_postgres_revision_inspection_does_not_mutate_absent_database(
    postgres_database_factory,
) -> None:
    database_url = postgres_database_factory(migrated=False)
    assert inspect_revision(database_url).state is RevisionState.ABSENT

    engine = create_engine(database_url)
    try:
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_postgres_upgrade_fails_when_advisory_lock_is_held(
    postgres_database_factory,
    monkeypatch,
) -> None:
    monkeypatch.setattr(postgres_migrations, "MIGRATION_LOCK_WAIT_SECONDS", 0.2)
    database_url = postgres_database_factory(migrated=False)
    engine = create_engine(database_url)
    try:
        with engine.connect() as lock_connection:
            assert lock_connection.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
            ).scalar_one()
            try:
                upgrade_database(database_url)
            except MigrationError as exc:
                assert str(exc) == (
                    "database migration lock is held by another process after "
                    "waiting 0.2 seconds"
                )
            else:  # pragma: no cover - assertion branch
                raise AssertionError("upgrade acquired an advisory lock twice")
    finally:
        engine.dispose()


def test_postgres_baseline_revision_is_frozen_from_live_metadata() -> None:
    revision = (
        Path(postgres_migrations.__file__).with_name("alembic")
        / "versions"
        / "0001_postgresql_baseline.py"
    ).read_text(encoding="utf-8")
    assert "postgres_schema" not in revision
    assert "metadata.create_all" not in revision


def test_cursor_agent_harness_migration_replaces_all_four_checks() -> None:
    assert postgres_migrations.HEAD_REVISION == "0023_tool_call_observations"
    constraints = {
        "developer_decisions": "ck_decisions_agent_harness",
        "edit_observations": "ck_edit_observations_agent_harness",
        "rejected_edits": "ck_rejected_edits_agent_harness",
        "retry_linkages": "ck_retry_linkages_agent_harness",
    }

    upgrade_sql = _cursor_agent_harness_migration_sql("upgrade")
    downgrade_sql = _cursor_agent_harness_migration_sql("downgrade")

    for table, constraint in constraints.items():
        assert f"ALTER TABLE {table} DROP CONSTRAINT {constraint}" in upgrade_sql
        assert f"ALTER TABLE {table} DROP CONSTRAINT {constraint}" in downgrade_sql
    upgrade_check = (
        "CHECK (agent_harness IN ('claude-code', 'copilot', 'codex', 'cursor', 'pi'))"
    )
    downgrade_check = (
        "CHECK (agent_harness IN ('claude-code', 'copilot', 'codex', 'pi'))"
    )
    assert upgrade_sql.count(upgrade_check) == len(constraints)
    assert downgrade_sql.count(downgrade_check) == len(constraints)


def test_postgres_baseline_accepts_empty_branch_sentinel(
    postgres_database_url,
) -> None:
    engine = create_engine(postgres_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "WITH interned AS (INSERT INTO repositories "
                    "(org_id, provider, host, provider_repository_id) "
                    "VALUES ('acme', 'github', 'github.com', '42') "
                    "RETURNING repository_pk) "
                    "INSERT INTO ci_outcomes "
                    "(attestation, outcome_id, org_id, provider, run_id, "
                    "repository_pk, "
                    "commit_sha, branch, result, workflow_name, captured_at, raw) "
                    "SELECT 'forge_hmac', 'outcome-absent-branch', 'acme', 'github_actions', "
                    "'run-1', repository_pk, :sha, '', "
                    "'passed', '', now(), '{}' FROM interned"
                ),
                {"sha": "a" * 40},
            )
            branch = connection.execute(
                text(
                    "SELECT branch FROM ci_outcomes "
                    "WHERE outcome_id = 'outcome-absent-branch'"
                )
            ).scalar_one()
        assert branch == ""
    finally:
        engine.dispose()


def _upgrade_to_revision(database_url: str, revision: str) -> None:
    from alembic import command

    config = postgres_migrations._alembic_config()
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
    finally:
        engine.dispose()


def test_migration_0016_upgrades_identified_0015_rows(
    postgres_database_factory,
) -> None:
    database_url = postgres_database_factory(migrated=False)
    _upgrade_to_revision(database_url, "0015_api_lookup_indexes")
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO pushes "
                    "(schema_version, push_id, org_id, provider, repo, "
                    "repository_provider, repository_host, repository_id, "
                    "clone_url, ref, before_sha, after_sha, forced, captured_at) "
                    "VALUES (2, 'push-1', 'acme', 'github', 'acme/app', "
                    "'github', 'github.com', '101', '', 'refs/heads/main', "
                    ":before, :after, false, now())"
                ),
                {"before": "a" * 40, "after": "b" * 40},
            )
            connection.execute(
                text(
                    "INSERT INTO pull_request_merges "
                    "(schema_version, merge_id, org_id, provider, repo, "
                    "repository_provider, repository_host, repository_id, "
                    "pr_number, head_repo, head_repository_provider, "
                    "head_repository_host, head_repository_id, head_ref, "
                    "head_sha, base_ref, base_sha, merge_commit_sha, "
                    "merged_at, captured_at) "
                    "VALUES (2, 'merge-1', 'acme', 'github', 'acme/app', "
                    "'github', 'github.com', '101', 1, 'acme/app', 'github', "
                    "'github.com', '101', 'feat', :head, 'main', :base, "
                    ":merge, now(), now())"
                ),
                {"head": "a" * 40, "base": "b" * 40, "merge": "c" * 40},
            )
        _upgrade_to_revision(database_url, "0017_session_commit_lookup")
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT count(*) FROM pushes")).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    text("SELECT count(*) FROM pull_request_merges")
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()


def test_migration_0016_fails_loudly_on_unmigrated_legacy_rows(
    postgres_database_factory,
) -> None:
    database_url = postgres_database_factory(migrated=False)
    _upgrade_to_revision(database_url, "0015_api_lookup_indexes")
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO pushes "
                    "(schema_version, push_id, org_id, provider, repo, "
                    "clone_url, ref, before_sha, after_sha, forced, captured_at) "
                    "VALUES (1, 'legacy-push', 'acme', 'github', 'acme/app', "
                    "'', 'refs/heads/main', :before, :after, false, now())"
                ),
                {"before": "a" * 40, "after": "b" * 40},
            )
            connection.execute(
                text(
                    "INSERT INTO pull_request_merges "
                    "(schema_version, merge_id, org_id, provider, repo, "
                    "repository_provider, repository_host, repository_id, "
                    "pr_number, head_repo, head_ref, head_sha, base_ref, "
                    "base_sha, merge_commit_sha, merged_at, captured_at) "
                    "VALUES (2, 'partial-pr-head', 'acme', 'github', 'acme/app', "
                    "'github', 'github.com', '101', 1, 'acme/app', 'feat', "
                    ":head, 'main', :base, :merge, now(), now())"
                ),
                {"head": "a" * 40, "base": "b" * 40, "merge": "c" * 40},
            )
        try:
            _upgrade_to_revision(database_url, "0016_require_repository_identity")
        except MigrationError as exc:
            message = str(exc)
            assert "pushes=1" in message
            assert "pull_request_merges=1" in message
            assert "docs/operate/maintain.md" in message
        else:  # pragma: no cover - assertion branch
            raise AssertionError("0016 did not reject unmigrated legacy rows")
        inspection = inspect_revision(database_url)
        assert inspection.state is RevisionState.BEHIND
        assert inspection.database_revision == "0015_api_lookup_indexes"
    finally:
        engine.dispose()


def _schema(database_url: str) -> list[tuple]:
    """Every column and index definition, to prove a refusal changed nothing."""
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            return [
                tuple(row)
                for query in (
                    "SELECT table_name, column_name, data_type, is_nullable "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' ORDER BY 1, 2",
                    "SELECT tablename, indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' ORDER BY 1, 2",
                    "SELECT version_num FROM alembic_version",
                )
                for row in connection.execute(text(query))
            ]
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "revision",
    [
        "0017_session_commit_lookup",
        "0018_repository_interning",
        "0019_fact_clocks_attestation",
        "0020_session_identity",
        "0021_typed_call_refs",
    ],
)
def test_forward_revisions_upgrade_an_empty_database(
    postgres_database_factory, postgres_database_url, revision
) -> None:
    database_url = postgres_database_factory(migrated=False)
    _upgrade_to_revision(database_url, revision)
    upgrade_database(database_url)
    assert inspect_revision(database_url).state is RevisionState.AT_HEAD
    assert _schema(database_url) == _schema(postgres_database_url)


@pytest.mark.parametrize(
    "revision", ["0011_inference_call_aliases", "0017_session_commit_lookup"]
)
@pytest.mark.parametrize(
    ("table", "row"),
    [
        (
            "pushes",
            "(schema_version, push_id, org_id, provider, repo, repository_provider, "
            "repository_host, repository_id, clone_url, ref, before_sha, after_sha, "
            "forced, captured_at) VALUES (2, 'push', 'acme', 'github', 'acme/app', "
            "'github', 'github.com', '101', '\"\"', 'refs/heads/main', "
            "repeat('0', 40), repeat('a', 40), false, now())",
        ),
        (
            "sessions",
            "(org_id, session_id, first_observed_at, last_observed_at) "
            "VALUES ('acme', 'session', now(), now())",
        ),
    ],
)
def test_interning_refuses_facts_before_any_change(
    postgres_database_factory, revision, table, row
) -> None:
    # Alembic commits each revision, so an older database must also stay put.
    database_url = postgres_database_factory(migrated=False)
    _upgrade_to_revision(database_url, revision)
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"INSERT INTO {table} {row}"))
        before = _schema(database_url)
        with pytest.raises(MigrationError, match="Create a fresh") as refused:
            upgrade_database(database_url)
        assert f"({table})" in str(refused.value)
        assert _schema(database_url) == before
        with engine.connect() as connection:
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 1
        # The migration has its own guard, for a direct Alembic run.
        if revision.startswith("0017"):
            with pytest.raises(MigrationError, match="no table changed"):
                _upgrade_to_revision(database_url, HEAD_REVISION)
            assert _schema(database_url) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "revision",
    [
        "0018_repository_interning",
        "0019_fact_clocks_attestation",
        "0020_session_identity",
        "0021_typed_call_refs",
    ],
)
@pytest.mark.parametrize(
    ("table", "row"),
    [
        (
            "inference_calls",
            "(schema_version, inference_call_id, org_id, session_id, "
            "gateway_provider, input_messages, output_messages, call_alias_count, "
            "observed_at, raw) VALUES (1, 'call', 'acme', 'session', 'litellm', "
            "'[]', '[]', 0, now(), '{}')",
        ),
        (
            "fact_quarantine",
            "(quarantine_id, org_id, fact_table, fact_id, action, reason, "
            "recorded_at) VALUES ('q', 'acme', 'pushes', 'p', 'quarantine', "
            "'\"review\"', now())",
        ),
    ],
)
def test_reset_revisions_refuse_populated_database_unchanged(
    postgres_database_factory, revision, table, row
) -> None:
    database_url = postgres_database_factory(migrated=False)
    _upgrade_to_revision(database_url, revision)
    if revision != "0018_repository_interning" and table == "inference_calls":
        row = (
            "(inference_call_id, org_id, session_id, gateway_provider, "
            "input_messages, output_messages, call_alias_count, observed_at, "
            "captured_at, raw) VALUES ('call', 'acme', 'session', 'litellm', "
            "'[]', '[]', 0, now(), now(), '{}')"
        )
    if revision == "0021_typed_call_refs" and table == "inference_calls":
        row = row.replace("call_alias_count, ", "").replace("0, now(),", "now(),")
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"INSERT INTO {table} {row}"))
        before = _schema(database_url)
        for upgrade in (
            lambda: upgrade_database(database_url),
            lambda: _upgrade_to_revision(database_url, HEAD_REVISION),
        ):
            with pytest.raises(MigrationError, match="no table changed") as refused:
                upgrade()
            assert f"({table})" in str(refused.value)
            assert _schema(database_url) == before
        with engine.connect() as connection:
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 1
    finally:
        engine.dispose()


def test_tool_call_migration_keeps_existing_facts(postgres_database_factory) -> None:
    url = postgres_database_factory(migrated=False)
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            config = postgres_migrations._alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, "0022_capture_evidence")
        store = FactStore(engine)
        decision = DeveloperDecision(
            org_id="acme",
            session_id="s1",
            agent_harness="cursor",
            verdict_kind="explicit_accept",
            interaction_mode="agent",
        )
        assert store.store_decision(decision)
        store.quarantine_fact(
            "acme", "developer_decisions", decision.decision_id, reason="review"
        )
        upgrade_database(url)
        assert store.read_decisions("acme", include_quarantined=True) == [decision]
        assert store.read_decisions("acme") == []
        store.quarantine_fact("acme", "tool_call_observations", "half", reason="review")
        assert store.count_quarantine_log("acme") == 2
    finally:
        engine.dispose()
