# SPDX-License-Identifier: AGPL-3.0-or-later
"""Explicit PostgreSQL schema migration and revision operations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from .postgres_engine import (
    DatabaseOperationError,
    DatabaseURLValidationError,
    create_postgres_engine,
    verify_minimum_server_version,
)

HEAD_REVISION = "0018_repository_interning"
MIGRATION_LOCK_KEY = 7_315_324_899_385_581_412
# A replica that finds the lock held waits for the one migrating, as
# coder/coder's startup migration does, then fails with a diagnostic.
MIGRATION_LOCK_WAIT_SECONDS = 120.0


class MigrationError(RuntimeError):
    """An expected public database migration failure."""


class RevisionState(StrEnum):
    ABSENT = "absent"
    BEHIND = "behind"
    AT_HEAD = "at_head"
    AHEAD = "ahead"


@dataclass(frozen=True)
class RevisionInspection:
    state: RevisionState
    database_revision: str | None
    head_revision: str = HEAD_REVISION


def inspect_revision(database_url: str) -> RevisionInspection:
    engine = None
    try:
        engine = create_postgres_engine(database_url)
        return inspect_engine_revision(engine)
    except (DatabaseOperationError, DatabaseURLValidationError, MigrationError):
        raise
    except Exception as exc:
        raise MigrationError("could not inspect database revision") from exc
    finally:
        if engine is not None:
            engine.dispose()


def inspect_engine_revision(engine: Engine) -> RevisionInspection:
    """Inspect the revision through a borrowed process-owned engine."""
    with engine.connect() as connection:
        return inspect_connection_revision(connection)


def inspect_connection_revision(connection: Connection) -> RevisionInspection:
    """Inspect the revision inside the caller's transaction without writes."""
    if not inspect(connection).has_table("alembic_version"):
        return RevisionInspection(RevisionState.ABSENT, None)
    database_revision = MigrationContext.configure(connection).get_current_revision()
    if database_revision is None:
        return RevisionInspection(RevisionState.BEHIND, None)
    if database_revision == HEAD_REVISION:
        return RevisionInspection(RevisionState.AT_HEAD, database_revision)

    script = ScriptDirectory.from_config(_alembic_config())
    try:
        known_revision = script.get_revision(database_revision)
    except CommandError:
        known_revision = None
    state = RevisionState.BEHIND if known_revision is not None else RevisionState.AHEAD
    return RevisionInspection(state, database_revision)


def upgrade_database(
    database_url: str,
    *,
    before_upgrade: Callable[[Connection], None] | None = None,
    after_upgrade: Callable[[Connection], None] | None = None,
) -> None:
    """Upgrade to head under the migration lock.

    Both hooks run on the connection that holds the lock: ``before_upgrade``
    before Alembic, ``after_upgrade`` after it. Alembic commits each revision
    itself, so a failing ``after_upgrade`` leaves the schema at head and rolls
    back only its own work.
    """
    engine = None
    try:
        engine = create_postgres_engine(database_url)
        with engine.connect() as connection:
            verify_minimum_server_version(connection)
            wait = MIGRATION_LOCK_WAIT_SECONDS
            # PostgreSQL applies lock_timeout to advisory locks; 0 means forever.
            connection.execute(
                text("SELECT set_config('lock_timeout', :timeout, false)"),
                {"timeout": f"{max(1, round(wait * 1000))}ms"},
            )
            try:
                connection.execute(
                    text("SELECT pg_advisory_lock(:key)"),
                    {"key": MIGRATION_LOCK_KEY},
                )
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "55P03":
                    raise
                connection.rollback()
                raise MigrationError(
                    "database migration lock is held by another process after "
                    f"waiting {wait:g} seconds"
                ) from None
            connection.exec_driver_sql("RESET lock_timeout")
            connection.commit()
            try:
                if before_upgrade is not None:
                    before_upgrade(connection)
                    # Alembic starts each revision's transaction on a clean
                    # connection, as it did before this hook existed.
                    connection.commit()
                _refuse_unmigratable_facts(connection)
                config = _alembic_config()
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
                if after_upgrade is not None:
                    after_upgrade(connection)
                    connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": MIGRATION_LOCK_KEY},
                )
                connection.commit()
    except (DatabaseOperationError, DatabaseURLValidationError, MigrationError):
        raise
    except Exception as exc:
        raise MigrationError("could not upgrade database schema") from exc
    finally:
        if engine is not None:
            engine.dispose()


def _refuse_unmigratable_facts(connection: Connection) -> None:
    """Run revision 0018's guard before any pending revision commits.

    Alembic commits each revision itself. Without this check, a populated
    database behind 0017 would change before 0018 refuses it.
    """
    current = MigrationContext.configure(connection).get_current_revision()
    if current is None:
        return
    script = ScriptDirectory.from_config(_alembic_config())
    for pending in script.iterate_revisions("head", current):
        if pending.revision == "0018_repository_interning":
            pending.module.refuse_facts(connection)
    connection.commit()


def _alembic_config() -> Config:
    config = Config()
    script_location = Path(__file__).with_name("alembic")
    config.set_main_option("script_location", str(script_location))
    return config
