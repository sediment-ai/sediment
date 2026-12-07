# SPDX-License-Identifier: AGPL-3.0-or-later
"""Provision, check, and verify the fixed roles of one dedicated Sediment database."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

from .models import FactTable
from .postgres_engine import (
    DatabaseOperationError,
    DatabaseURLValidationError,
    create_postgres_engine,
    database_operation_error,
    verify_minimum_server_version,
)
from .postgres_migrations import (
    HEAD_REVISION,
    RevisionState,
    inspect_connection_revision,
    upgrade_database,
)
from .postgres_schema import metadata

if TYPE_CHECKING:
    from psycopg import sql

SESSION_UPDATE_COLUMNS = frozenset(
    {"first_observed_at", "last_observed_at", "user_id", "user_id_conflict"}
)
_PROVISION_LOCK = 7_315_324_899_385_581_413


class DatabasePrivilegeError(DatabaseOperationError):
    """A credential-free deployment permission failure."""


# TLS settings only: any other driver option could change the user or target.
URL_OPTIONS = frozenset(
    {
        "sslmode",
        "sslrootcert",
        "sslcert",
        "sslkey",
        "sslcrl",
        "sslcrldir",
        "channel_binding",
    }
)
# Lowercase, unquoted-safe, and never in PostgreSQL's reserved pg_ namespace.
_ROLE_NAME = re.compile(r"(?!pg_)[a-z_][a-z0-9_]{0,62}")
# Names that PostgreSQL reserves or that GRANT reads as a keyword.
_RESERVED_ROLES = frozenset(
    {"public", "none", "current_role", "current_user", "session_user"}
)


@dataclass(frozen=True)
class RoleNames:
    """The three operator-named deployment roles (ADR 0027)."""

    migrator: str = "sediment_migrator"
    runtime: str = "sediment_runtime"
    operator: str = "sediment_operator"

    def __post_init__(self) -> None:
        names = (self.migrator, self.runtime, self.operator)
        if not all(
            isinstance(name, str)
            and _ROLE_NAME.fullmatch(name)
            and name not in _RESERVED_ROLES
            for name in names
        ):
            raise ValueError(
                "database role names must be 1-63 lowercase letters, digits, or "
                "underscores, start with a letter or underscore, not start "
                "with pg_, and not be a reserved name such as public"
            )
        if len(set(names)) != 3:
            raise ValueError("database role names must differ")

    def __iter__(self) -> Iterator[str]:
        return iter((self.migrator, self.runtime, self.operator))

    @classmethod
    def configured(
        cls, migrator: str | None, runtime: str | None, operator: str | None
    ) -> RoleNames:
        """Configured names; an unset or empty name takes its default."""
        default = cls()
        return cls(
            migrator or default.migrator,
            runtime or default.runtime,
            operator or default.operator,
        )

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> RoleNames:
        """Read SEDIMENT_MIGRATOR_ROLE, SEDIMENT_RUNTIME_ROLE, SEDIMENT_OPERATOR_ROLE."""
        return cls.configured(
            *(
                environ.get(f"SEDIMENT_{name}_ROLE")
                for name in ("MIGRATOR", "RUNTIME", "OPERATOR")
            )
        )


DEFAULT_ROLES = RoleNames()


@dataclass(frozen=True)
class PrivilegeFailure:
    """One failed deployment check and the statement that corrects it."""

    subject: str
    problem: str
    fix: str

    def __str__(self) -> str:
        return f"{self.subject} {self.problem}; fix: {self.fix}"


def _tables() -> dict[str, tuple[str, ...]]:
    if set(metadata.tables) != {
        "sessions",
        "fact_quarantine",
        "inference_call_aliases",
        *FactTable,
    }:
        raise DatabasePrivilegeError("database permission coverage differs from schema")
    return {
        **{name: tuple(table.c.keys()) for name, table in metadata.tables.items()},
        "alembic_version": ("version_num",),
    }


def _ddl(connection: Connection, template: str, *parts: sql.Composable) -> None:
    from psycopg import sql

    # psycopg quotes identifiers and SCRAM verifiers without SQLAlchemy SQL logging.
    connection.connection.driver_connection.execute(sql.SQL(template).format(*parts))


def _sequence(connection: Connection) -> str:
    value = connection.exec_driver_sql(
        "SELECT pg_get_serial_sequence('public.fact_quarantine', 'quarantine_revision')"
    ).scalar_one()
    if value is None:
        raise DatabasePrivilegeError("quarantine identity sequence is missing")
    return value


def _reconcile_roles(connection: Connection, passwords: dict[str, str]) -> None:
    """Create or reconcile the roles, naming only attributes the caller may set.

    PostgreSQL lets only a role that holds SUPERUSER, CREATEDB, REPLICATION,
    or BYPASSRLS name that attribute. The preconditions already required each
    unnamed attribute to be false; new roles start without all four.
    """
    from psycopg import sql

    administrator = (
        connection.exec_driver_sql(
            "SELECT rolsuper, rolcreatedb, rolreplication, rolbypassrls "
            "FROM pg_roles WHERE rolname=current_user"
        )
        .mappings()
        .one()
    )
    settable = [
        name
        for column, name in _ROLE_ATTRIBUTES
        if column in administrator
        and (administrator["rolsuper"] or administrator[column])
    ]
    for role, password in passwords.items():
        identifier = sql.Identifier(role)
        exists = connection.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname=:role"), {"role": role}
        ).scalar_one_or_none()
        if exists is None:
            _ddl(connection, "CREATE ROLE {}", identifier)
        driver = connection.connection.driver_connection
        verifier = driver.pgconn.encrypt_password(
            password.encode("utf-8"), role.encode("ascii"), b"scram-sha-256"
        ).decode("ascii")
        _ddl(
            connection,
            "ALTER ROLE {} WITH LOGIN NOCREATEROLE NOINHERIT {} "
            "PASSWORD {} VALID UNTIL 'infinity'",
            identifier,
            sql.SQL(" ").join(sql.SQL(f"NO{name}") for name in settable),
            sql.Literal(verifier),
        )
        _ddl(connection, "ALTER ROLE {} RESET ALL", identifier)
        database = connection.exec_driver_sql("SELECT current_database()").scalar_one()
        _ddl(
            connection,
            "ALTER ROLE {} IN DATABASE {} RESET ALL",
            identifier,
            sql.Identifier(database),
        )
        _ddl(connection, "ALTER ROLE {} SET search_path = public", identifier)
        # RESET ALL skips settings that only a superuser may reset, silently.
        kept = (
            connection.execute(
                text(
                    "SELECT DISTINCT split_part(s.setting, '=', 1) "
                    "FROM pg_db_role_setting d "
                    "CROSS JOIN LATERAL unnest(d.setconfig) s(setting) "
                    "JOIN pg_roles r ON r.oid=d.setrole WHERE r.rolname=:role "
                    "AND d.setdatabase IN (0, (SELECT oid FROM pg_database "
                    "WHERE datname=current_database())) ORDER BY 1"
                ),
                {"role": role},
            )
            .scalars()
            .all()
        )
        if kept != ["search_path"]:
            leftover = ", ".join(name for name in kept if name != "search_path")
            raise DatabasePrivilegeError(
                f"role {_quote(role)} keeps settings that this administrator "
                f"can't reset: {leftover}; fix: ALTER ROLE {_quote(role)} RESET "
                "<setting>, run by a superuser"
            )
        memberships = connection.execute(
            text(
                "SELECT parent.rolname, grantor.rolname FROM pg_auth_members m "
                "JOIN pg_roles parent ON parent.oid=m.roleid "
                "JOIN pg_roles member ON member.oid=m.member "
                "JOIN pg_roles grantor ON grantor.oid=m.grantor "
                "WHERE member.rolname=:role"
            ),
            {"role": role},
        ).all()
        for parent, grantor in memberships:
            # Without GRANTED BY, REVOKE skips another grantor's grant silently.
            _ddl(
                connection,
                "REVOKE {} FROM {} GRANTED BY {} CASCADE",
                sql.Identifier(parent),
                identifier,
                sql.Identifier(grantor),
            )


def _verify_known_columns(connection: Connection) -> None:
    """Every known table's live columns match head exactly.

    Callers run this after ``upgrade_database()``, once migration has had a
    chance to reconcile a table that was behind head. Called too early, an
    ordinary future column-adding migration would raise here on every
    deployment that has not yet applied it.
    """
    for name, columns in _tables().items():
        actual = {
            column["name"]
            for column in inspect(connection).get_columns(name, schema="public")
        }
        if actual != set(columns):
            raise DatabasePrivilegeError("known database object has unexpected columns")


def _transfer_known_tables(
    connection: Connection, roles: RoleNames = DEFAULT_ROLES
) -> None:
    from psycopg import sql

    bootstrap = connection.exec_driver_sql("SELECT current_user").scalar_one()
    # A table with no alembic_version at all predates migration tracking, so
    # nothing will reconcile its shape — hold it to the head shape exactly.
    # A tracked table may legitimately be behind head; upgrade_database()
    # (run by the caller right after this) reconciles it, and
    # _verify_known_columns() re-checks the exact shape once it has.
    tracked = inspect(connection).has_table("alembic_version")
    for name, columns in _tables().items():
        owner = connection.execute(
            text(
                "SELECT pg_get_userbyid(c.relowner) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='public' AND c.relname=:name AND c.relkind='r'"
            ),
            {"name": name},
        ).scalar_one_or_none()
        if owner is None:
            continue
        if owner not in {bootstrap, roles.migrator}:
            raise DatabasePrivilegeError(
                "known database object has unexpected ownership"
            )
        if not tracked:
            actual = {
                column["name"]
                for column in inspect(connection).get_columns(name, schema="public")
            }
            if actual != set(columns):
                raise DatabasePrivilegeError(
                    "known database object has unexpected columns"
                )
        # ALTER TABLE also transfers its indexes and owned identity sequences.
        _ddl(
            connection,
            "ALTER TABLE {} OWNER TO {}",
            sql.Identifier("public", name),
            sql.Identifier(roles.migrator),
        )


_TABLE_PRIVILEGES = (
    "SELECT",
    "INSERT",
    "DELETE",
    "TRUNCATE",
    "TRIGGER",
    "REFERENCES",
    "SELECT WITH GRANT OPTION",
    "INSERT WITH GRANT OPTION",
)
_COLUMN_PRIVILEGES = (
    "SELECT",
    "UPDATE",
    "UPDATE WITH GRANT OPTION",
    "INSERT",
    "INSERT WITH GRANT OPTION",
    "REFERENCES",
    "SELECT WITH GRANT OPTION",
)
_SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE", "USAGE WITH GRANT OPTION")
_RUNTIME_INSERT_TABLES = frozenset({*FactTable, "sessions", "inference_call_aliases"})
_OPERATOR_INSERT_TABLES = frozenset({"fact_quarantine"})


def _role_can_insert(role: str, roles: RoleNames, table_name: str) -> bool:
    return (role == roles.runtime and table_name in _RUNTIME_INSERT_TABLES) or (
        role == roles.operator and table_name in _OPERATOR_INSERT_TABLES
    )


def _apply_grants(connection: Connection, roles: RoleNames) -> None:
    from psycopg import sql

    for name, columns in _tables().items():
        table = sql.Identifier("public", name)
        column_list = sql.SQL(", ").join(map(sql.Identifier, columns))
        for role in ("PUBLIC", roles.runtime, roles.operator):
            grantee = sql.SQL("PUBLIC") if role == "PUBLIC" else sql.Identifier(role)
            _ddl(connection, "REVOKE ALL ON TABLE {} FROM {} CASCADE", table, grantee)
            for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                _ddl(
                    connection,
                    "REVOKE {} ({}) ON {} FROM {} CASCADE",
                    sql.SQL(privilege),
                    column_list,
                    table,
                    grantee,
                )
        for role in (roles.runtime, roles.operator):
            _ddl(connection, "GRANT SELECT ON {} TO {}", table, sql.Identifier(role))
            if _role_can_insert(role, roles, name):
                _ddl(
                    connection, "GRANT INSERT ON {} TO {}", table, sql.Identifier(role)
                )
    _ddl(
        connection,
        "GRANT UPDATE ({}) ON public.sessions TO {}",
        sql.SQL(", ").join(map(sql.Identifier, sorted(SESSION_UPDATE_COLUMNS))),
        sql.Identifier(roles.runtime),
    )
    sequence = _sequence(connection)
    schema, name = connection.execute(
        text(
            "SELECT n.nspname, c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.oid=CAST(:sequence AS regclass)"
        ),
        {"sequence": sequence},
    ).one()
    identifier = sql.Identifier(schema, name)
    _ddl(
        connection,
        "REVOKE ALL ON SEQUENCE {} FROM PUBLIC, {}, {} CASCADE",
        identifier,
        sql.Identifier(roles.runtime),
        sql.Identifier(roles.operator),
    )
    _ddl(
        connection,
        "GRANT USAGE ON SEQUENCE {} TO {}",
        identifier,
        sql.Identifier(roles.operator),
    )


def _access_statements(database: str, roles: RoleNames) -> list[str]:
    """Database and ``public`` schema access; ``_database_failures`` checks it."""
    target = _quote(database)
    everyone = ", ".join(map(_quote, roles))
    return [
        f"REVOKE ALL ON DATABASE {target} FROM PUBLIC, {everyone}",
        f"GRANT CONNECT ON DATABASE {target} TO {everyone}",
        f"REVOKE ALL ON SCHEMA public FROM PUBLIC, {everyone}",
        f"GRANT USAGE ON SCHEMA public TO {everyone}",
        f"GRANT CREATE ON SCHEMA public TO {_quote(roles.migrator)}",
    ]


def administrator_sql(database: str, roles: RoleNames = DEFAULT_ROLES) -> str:
    """The SQL an administrator runs to provision roles without Sediment.

    It creates the roles with PostgreSQL's defaults, which already exclude
    every elevated attribute, then applies the same access statements that
    ``provision_database`` runs. It sets no password.
    """
    lines = [
        f"-- Sediment roles for database {_quote(database)} (ADR 0027).",
        "-- Run as a superuser, or as a CREATEROLE role that owns the database,",
        f"-- connected to database {_quote(database)}.",
        *(f"CREATE ROLE {_quote(role)} LOGIN NOINHERIT;" for role in roles),
        *(f"ALTER ROLE {_quote(role)} SET search_path = public;" for role in roles),
        *(f"{statement};" for statement in _access_statements(database, roles)),
        "-- Then set each role's password, for example with psql's",
        *(f"-- \\password {_quote(role)}" for role in roles),
    ]
    return "\n".join(lines) + "\n"


def provision_database(
    bootstrap_database_url: str,
    *,
    migrator_password: str,
    runtime_password: str,
    operator_password: str,
    roles: RoleNames = DEFAULT_ROLES,
) -> None:
    """Reconcile roles, adopt known legacy tables, then run the migrate step.

    The caller stops services before provisioning. Only this one-shot operation
    receives the bootstrap credential. Repeating it also rotates role passwords.
    Unknown objects are never transferred or granted access.
    """
    engine = create_postgres_engine(bootstrap_database_url)

    passwords = {
        roles.migrator: migrator_password,
        roles.runtime: runtime_password,
        roles.operator: operator_password,
    }
    try:
        if not engine.url.host or not engine.url.database:
            raise DatabasePrivilegeError(
                "database provisioning requires an explicit host and database"
            )
        if (
            any(not value or "\x00" in value for value in passwords.values())
            or len(set(passwords.values())) != 3
            or engine.url.password in passwords.values()
        ):
            raise DatabasePrivilegeError(
                "database roles require distinct nonempty passwords"
            )
        # Driver URL parameters must not override the target or managed identity.
        if set(engine.url.query) - URL_OPTIONS:
            raise DatabasePrivilegeError(
                "unsupported database provisioning URL options"
            )
        with engine.connect() as connection:
            if connection.exec_driver_sql("SELECT current_user").scalar_one() in (
                passwords
            ):
                raise DatabasePrivilegeError(
                    "database provisioning requires the bootstrap administrator"
                )
            if not connection.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": _PROVISION_LOCK}
            ).scalar_one():
                raise DatabasePrivilegeError("database provisioning is already running")
            connection.commit()
            try:
                # Every capability check runs before the first change.
                failures = dict.fromkeys(_provisioning_failures(connection, roles))
                if failures:
                    raise DatabasePrivilegeError("\n  ".join(map(str, failures)))
                superuser = connection.exec_driver_sql(
                    "SELECT rolsuper FROM pg_roles WHERE rolname=current_user"
                ).scalar_one()
                _reconcile_roles(connection, passwords)
                database = connection.exec_driver_sql(
                    "SELECT current_database()"
                ).scalar_one()
                for statement in _access_statements(database, roles):
                    connection.connection.driver_connection.execute(statement)
                if superuser:
                    # Adopting legacy tables needs a superuser; for any other
                    # administrator the preconditions required migrator ownership.
                    _transfer_known_tables(connection, roles)
                connection.commit()
                migration_url = engine.url.set(
                    username=roles.migrator, password=migrator_password
                ).render_as_string(hide_password=False)
                migrate_database(migration_url, roles)
            finally:
                connection.rollback()
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": _PROVISION_LOCK}
                )
                connection.commit()
    except DatabasePrivilegeError:
        raise
    except Exception:
        raise DatabasePrivilegeError("could not provision database roles") from None
    finally:
        engine.dispose()


def _quote(name: str) -> str:
    """Quote an identifier for a diagnostic's corrective statement."""
    return '"' + name.replace('"', '""') + '"'


def _relation(schema: str, name: str) -> str:
    return f"{_quote(schema)}.{_quote(name)}"


_ROLE_ATTRIBUTES = (
    ("rolsuper", "SUPERUSER"),
    ("rolcreatedb", "CREATEDB"),
    ("rolcreaterole", "CREATEROLE"),
    ("rolreplication", "REPLICATION"),
    ("rolbypassrls", "BYPASSRLS"),
)
# Grants on migrator-owned objects come only from the owner's grant pass.
_REGRANT = "run `sediment db upgrade` as the migrator"
_PROVISION = "run `sediment db provision`"


def _role_failures(connection: Connection, role: str) -> Iterator[PrivilegeFailure]:
    """Elevated attributes and memberships; a missing role ends every check."""
    subject = f"role {_quote(role)}"
    attributes = (
        connection.execute(
            text(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, "
                "rolbypassrls FROM pg_roles WHERE rolname=:role"
            ),
            {"role": role},
        )
        .mappings()
        .one_or_none()
    )
    if attributes is None:
        yield PrivilegeFailure(subject, "does not exist", _PROVISION)
        return
    held = [name for column, name in _ROLE_ATTRIBUTES if attributes[column]]
    if held:
        yield PrivilegeFailure(
            subject,
            f"holds {', '.join(held)}",
            f"ALTER ROLE {_quote(role)} " + " ".join(f"NO{name}" for name in held),
        )
    if connection.execute(
        text(
            "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname<>:role "
            "AND pg_has_role(:role, oid, 'MEMBER'))"
        ),
        {"role": role},
    ).scalar_one():
        grants = connection.execute(
            text(
                "SELECT parent.rolname, grantor.rolname FROM pg_auth_members m "
                "JOIN pg_roles parent ON parent.oid=m.roleid "
                "JOIN pg_roles member ON member.oid=m.member "
                "JOIN pg_roles grantor ON grantor.oid=m.grantor "
                "WHERE member.rolname=:role ORDER BY 1, 2"
            ),
            {"role": role},
        ).all()
        for parent, grantor in grants:
            yield PrivilegeFailure(
                subject,
                f"is a member of {_quote(parent)}",
                f"REVOKE {_quote(parent)} FROM {_quote(role)} "
                f"GRANTED BY {_quote(grantor)}",
            )
        if not grants:
            yield PrivilegeFailure(
                subject, "has the privileges of other roles", "revoke its memberships"
            )


def _database_and_schema_privilege_failures(
    connection: Connection, role: str
) -> Iterator[PrivilegeFailure]:
    params = {"role": role}
    quoted = _quote(role)
    subject = f"role {quoted}"
    database = connection.exec_driver_sql("SELECT current_database()").scalar_one()
    if connection.execute(
        text("SELECT has_database_privilege(:role, current_database(), 'CREATE,TEMP')"),
        params,
    ).scalar_one():
        yield PrivilegeFailure(
            subject,
            f"can create objects or temporary tables in database {_quote(database)}",
            f"REVOKE CREATE, TEMPORARY ON DATABASE {_quote(database)} "
            f"FROM PUBLIC, {quoted}",
        )
    schemas = connection.execute(
        text(
            "SELECT nspname, has_schema_privilege(:role, oid, 'CREATE') "
            "FROM pg_namespace WHERE nspname !~ '^pg_' "
            "AND nspname<>'information_schema' "
            "AND (has_schema_privilege(:role, oid, 'CREATE') "
            "OR pg_has_role(:role, nspowner, 'MEMBER')) ORDER BY 1"
        ),
        params,
    ).all()
    for schema, can_create in schemas:
        yield (
            PrivilegeFailure(
                subject,
                f"can create objects in schema {_quote(schema)}",
                f"REVOKE CREATE ON SCHEMA {_quote(schema)} FROM PUBLIC, {quoted}",
            )
            if can_create
            else PrivilegeFailure(
                subject,
                f"owns schema {_quote(schema)}",
                f"ALTER SCHEMA {_quote(schema)} OWNER TO pg_database_owner",
            )
        )
    functions = (
        connection.execute(
            text(
                "SELECT p.oid::regprocedure::text FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace "
                "WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' "
                "AND has_function_privilege(:role, p.oid, 'EXECUTE') ORDER BY 1"
            ),
            params,
        )
        .scalars()
        .all()
    )
    for function in functions:
        yield PrivilegeFailure(
            subject,
            f"can execute function {function}",
            f"REVOKE EXECUTE ON ROUTINE {function} FROM PUBLIC, {quoted}",
        )


def _sequence_privilege_failures(
    connection: Connection,
    role: str,
    roles: RoleNames,
    oid: int,
    target: str,
    *,
    known_sequence: bool,
) -> Iterator[PrivilegeFailure]:
    rows = connection.execute(
        text(
            "SELECT perm, has_sequence_privilege(:role, :oid, perm) "
            "FROM unnest(CAST(:perms AS text[])) WITH ORDINALITY AS t(perm, ord) "
            "ORDER BY ord"
        ),
        {"role": role, "oid": oid, "perms": list(_SEQUENCE_PRIVILEGES)},
    ).all()
    drift = [
        f"{'holds' if actual else 'lacks'} {perm}"
        for perm, actual in rows
        if actual != (role == roles.operator and known_sequence and perm == "USAGE")
    ]
    if drift:
        yield PrivilegeFailure(
            f"role {_quote(role)}",
            f"{', '.join(drift)} on sequence {target}",
            _REGRANT
            if known_sequence
            else f"REVOKE ALL ON SEQUENCE {target} FROM PUBLIC, {_quote(role)}",
        )


def _table_privilege_failures(
    connection: Connection,
    role: str,
    roles: RoleNames,
    relation: Mapping[str, object],
    expected_columns: tuple[str, ...] | None,
    table_perms: tuple[str, ...],
) -> Iterator[PrivilegeFailure]:
    oid = int(relation["oid"])
    name = str(relation["relname"])
    target = _relation(str(relation["nspname"]), name)
    quoted = _quote(role)
    subject = f"role {quoted}"
    known = expected_columns is not None
    columns = tuple(
        connection.execute(
            text(
                "SELECT attname FROM pg_attribute "
                "WHERE attrelid=:oid AND attnum > 0 AND NOT attisdropped "
                "ORDER BY attnum"
            ),
            {"oid": oid},
        )
        .scalars()
        .all()
    )
    if known:
        if relation["owner"] != roles.migrator:
            yield PrivilegeFailure(
                f"table {target}",
                f"is owned by {_quote(str(relation['owner']))}, "
                f"not {_quote(roles.migrator)}",
                f"ALTER TABLE {target} OWNER TO {_quote(roles.migrator)}",
            )
        if set(columns) != set(expected_columns):
            yield PrivilegeFailure(
                f"table {target}",
                "has columns that differ from the supported schema",
                "run `sediment db upgrade`; if the columns still differ, "
                "restore the table from a backup",
            )
    insert = known and _role_can_insert(role, roles, name)
    table_rows = connection.execute(
        text(
            "SELECT perm, has_table_privilege(:role, :oid, perm) "
            "FROM unnest(CAST(:perms AS text[])) WITH ORDINALITY AS t(perm, ord) "
            "ORDER BY ord"
        ),
        {"role": role, "oid": oid, "perms": list(table_perms)},
    ).all()
    drift = [
        f"{'holds' if actual else 'lacks'} {perm}"
        for perm, actual in table_rows
        if actual != ((known and perm == "SELECT") or (insert and perm == "INSERT"))
    ]
    if drift:
        yield PrivilegeFailure(
            subject,
            f"{', '.join(drift)} on {target}",
            _REGRANT
            if known
            else f"REVOKE ALL ON TABLE {target} FROM PUBLIC, {quoted}",
        )
    col_rows = connection.execute(
        text(
            "SELECT a.attname, p.perm, has_column_privilege(:role, :oid, a.attname, p.perm) "
            "FROM pg_attribute a "
            "CROSS JOIN unnest(CAST(:perms AS text[])) WITH ORDINALITY AS p(perm, ord) "
            "WHERE a.attrelid=:oid AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attnum, p.ord"
        ),
        {"role": role, "oid": oid, "perms": list(_COLUMN_PRIVILEGES)},
    ).all()
    column_drift: dict[str, list[str]] = {}
    for column, perm, actual in col_rows:
        allowed = (
            (known and perm == "SELECT")
            or (insert and perm == "INSERT")
            or (
                known
                and role == roles.runtime
                and name == "sessions"
                and column in SESSION_UPDATE_COLUMNS
                and perm == "UPDATE"
            )
        )
        if actual != allowed:
            key = f"{'holds' if actual else 'lacks'} {perm}"
            column_drift.setdefault(key, []).append(column)
    for drift_kind, drifted in column_drift.items():
        listed = ", ".join(map(_quote, drifted))
        yield PrivilegeFailure(
            subject,
            f"{drift_kind} on columns ({listed}) of {target}",
            _REGRANT
            if known
            else f"REVOKE ALL ({listed}) ON TABLE {target} FROM PUBLIC, {quoted}",
        )


def _quarantine_sequence_oid(connection: Connection, *, coverage: bool) -> int | None:
    if coverage:
        return connection.execute(
            text("SELECT CAST(CAST(:name AS regclass) AS oid)"),
            {"name": _sequence(connection)},
        ).scalar_one()
    return connection.exec_driver_sql(
        "SELECT d.objid FROM pg_depend d "
        "JOIN pg_class s ON s.oid=d.objid AND s.relkind='S' "
        "JOIN pg_class t ON t.oid=d.refobjid "
        "JOIN pg_namespace n ON n.oid=t.relnamespace "
        "WHERE d.classid='pg_class'::regclass "
        "AND d.refclassid='pg_class'::regclass AND d.deptype='i' "
        "AND n.nspname='public' AND t.relname='fact_quarantine'"
    ).scalar()


def _privilege_failures(
    connection: Connection,
    role: str,
    roles: RoleNames,
    *,
    coverage: bool = True,
    relations: bool = True,
) -> Iterator[PrivilegeFailure]:
    """Yield each departure from the runtime or operator policy, in check order."""
    expected = _tables()
    missing = False
    for failure in _role_failures(connection, role):
        missing = failure.problem == "does not exist"
        yield failure
    if missing:
        return
    yield from _database_and_schema_privilege_failures(connection, role)
    if not relations:
        return
    relations_found = (
        connection.execute(
            text(
                "SELECT c.oid, n.nspname, c.relname, c.relkind, "
                "pg_get_userbyid(c.relowner) AS owner, "
                "pg_has_role(:role, c.relowner, 'MEMBER') AS owns "
                "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' "
                "AND c.relkind IN ('r','p','v','m','f','S') "
                "ORDER BY n.nspname, c.relname"
            ),
            {"role": role},
        )
        .mappings()
        .all()
    )
    found: set[str] = set()
    table_perms = _TABLE_PRIVILEGES + (
        ("MAINTAIN",) if connection.dialect.server_version_info >= (17,) else ()
    )
    sequence = _quarantine_sequence_oid(connection, coverage=coverage)
    for relation in relations_found:
        if not coverage and (
            relation["oid"] == sequence
            or (relation["nspname"] == "public" and relation["relname"] in expected)
        ):
            continue
        target = _relation(relation["nspname"], relation["relname"])
        if relation["owns"]:
            yield PrivilegeFailure(
                f"role {_quote(role)}",
                f"owns relation {target}",
                f"ALTER TABLE {target} OWNER TO {_quote(roles.migrator)}",
            )
            continue
        if relation["relkind"] == "S":
            yield from _sequence_privilege_failures(
                connection,
                role,
                roles,
                int(relation["oid"]),
                target,
                known_sequence=relation["oid"] == sequence,
            )
            continue
        name = str(relation["relname"])
        known_cols = (
            expected[name]
            if relation["nspname"] == "public"
            and name in expected
            and relation["relkind"] == "r"
            else None
        )
        if known_cols is not None:
            found.add(name)
        yield from _table_privilege_failures(
            connection, role, roles, relation, known_cols, table_perms
        )
    if coverage and found != set(expected):
        yield PrivilegeFailure(
            "database schema",
            "lacks tables " + ", ".join(sorted(set(expected) - found)),
            _REGRANT,
        )


def _validate_privileges(connection: Connection, role: str, roles: RoleNames) -> None:
    failure = next(_privilege_failures(connection, role, roles), None)
    if failure is not None:
        raise DatabasePrivilegeError(str(failure))


def _sediment_roles(connection: Connection, roles: RoleNames) -> set[str]:
    return set(
        connection.execute(
            text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:roles)"),
            {"roles": list(roles)},
        )
        .scalars()
        .all()
    )


def _database_failures(
    connection: Connection, roles: RoleNames
) -> Iterator[PrivilegeFailure]:
    """The dedicated database and ``public`` schema grant only the required access."""
    existing = _sediment_roles(connection, roles)
    database, owner = connection.exec_driver_sql(
        "SELECT datname, pg_get_userbyid(datdba) FROM pg_database "
        "WHERE datname=current_database()"
    ).one()
    subject = f"database {_quote(database)}"
    if owner in roles:
        yield PrivilegeFailure(
            subject,
            f"is owned by Sediment role {_quote(owner)}",
            f"ALTER DATABASE {_quote(database)} OWNER TO <administrator>",
        )
    grants = connection.exec_driver_sql(
        "SELECT CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) "
        "END, a.privilege_type FROM pg_database d CROSS JOIN LATERAL "
        "aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a "
        "WHERE d.datname=current_database() ORDER BY 1, 2"
    ).all()
    public = [privilege for grantee, privilege in grants if grantee == "PUBLIC"]
    if public:
        yield PrivilegeFailure(
            subject,
            f"grants PUBLIC {', '.join(public)}",
            f"REVOKE ALL ON DATABASE {_quote(database)} FROM PUBLIC",
        )
    for role in roles:
        held = {privilege for grantee, privilege in grants if grantee == role}
        if role not in existing:
            continue
        if "CONNECT" not in held:
            yield PrivilegeFailure(
                subject,
                f"doesn't grant {_quote(role)} CONNECT",
                f"GRANT CONNECT ON DATABASE {_quote(database)} TO {_quote(role)}",
            )
        if role == roles.migrator and held - {"CONNECT"}:
            yield PrivilegeFailure(
                subject,
                f"grants {_quote(role)} {', '.join(sorted(held - {'CONNECT'}))}",
                f"REVOKE CREATE, TEMPORARY ON DATABASE {_quote(database)} "
                f"FROM {_quote(role)}",
            )
    grants = connection.exec_driver_sql(
        "SELECT CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) "
        "END, a.privilege_type FROM pg_namespace n CROSS JOIN LATERAL "
        "aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a "
        "WHERE n.nspname='public' ORDER BY 1, 2"
    ).all()
    subject = "schema public"
    if not connection.exec_driver_sql(
        "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='public')"
    ).scalar_one():
        yield PrivilegeFailure(subject, "does not exist", "CREATE SCHEMA public")
        return
    public = [privilege for grantee, privilege in grants if grantee == "PUBLIC"]
    if public:
        yield PrivilegeFailure(
            subject,
            f"grants PUBLIC {', '.join(public)}",
            "REVOKE ALL ON SCHEMA public FROM PUBLIC",
        )
    for role in roles:
        held = {privilege for grantee, privilege in grants if grantee == role}
        if role not in existing:
            continue
        needed = ["USAGE", "CREATE"] if role == roles.migrator else ["USAGE"]
        for privilege in needed:
            if privilege not in held:
                yield PrivilegeFailure(
                    subject,
                    f"doesn't grant {_quote(role)} {privilege}",
                    f"GRANT {privilege} ON SCHEMA public TO {_quote(role)}",
                )


def _ownership_failures(
    connection: Connection, roles: RoleNames
) -> Iterator[PrivilegeFailure]:
    """Every existing Sediment table belongs to the migrator."""
    owners = connection.execute(
        text(
            "SELECT c.relname, pg_get_userbyid(c.relowner) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' "
            "AND c.relkind='r' AND c.relname = ANY(:tables) ORDER BY 1"
        ),
        {"tables": list(_tables())},
    ).all()
    for name, owner in owners:
        if owner != roles.migrator:
            target = _relation("public", name)
            yield PrivilegeFailure(
                f"table {target}",
                f"is owned by {_quote(owner)}, not {_quote(roles.migrator)}",
                f"ALTER TABLE {target} OWNER TO {_quote(roles.migrator)}",
            )


def _migrator_failures(
    connection: Connection, roles: RoleNames
) -> Iterator[PrivilegeFailure]:
    """The migrator logs in, holds nothing elevated, and owns Sediment's tables."""
    missing = False
    for failure in _role_failures(connection, roles.migrator):
        missing = failure.problem == "does not exist"
        yield failure
    if missing:
        return
    if not connection.execute(
        text("SELECT rolcanlogin FROM pg_roles WHERE rolname=:role"),
        {"role": roles.migrator},
    ).scalar_one():
        yield PrivilegeFailure(
            f"role {_quote(roles.migrator)}",
            "can't log in",
            f"ALTER ROLE {_quote(roles.migrator)} LOGIN",
        )
    yield from _ownership_failures(connection, roles)


def _provisioning_failures(
    connection: Connection, roles: RoleNames
) -> Iterator[PrivilegeFailure]:
    """What the connected administrator needs before provisioning changes anything.

    ADR 0027: a superuser, or ``CREATEROLE`` with the database owner's
    privileges; ``ADMIN`` on each existing Sediment role; the ability to clear
    each existing role's attributes and memberships.
    """
    administrator = (
        connection.execute(
            text(
                "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, "
                "rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
        )
        .mappings()
        .one()
    )
    name = administrator["rolname"]
    subject = f"administrator {_quote(name)}"
    database = connection.exec_driver_sql("SELECT current_database()").scalar_one()
    if administrator["rolsuper"]:
        return
    if not administrator["rolcreaterole"]:
        yield PrivilegeFailure(
            subject,
            "lacks CREATEROLE",
            f"ALTER ROLE {_quote(name)} CREATEROLE",
        )
    if not connection.exec_driver_sql(
        "SELECT pg_has_role(current_user, datdba, 'USAGE') FROM pg_database "
        "WHERE datname=current_database()"
    ).scalar_one():
        yield PrivilegeFailure(
            subject,
            f"lacks the privileges of the owner of database {_quote(database)}",
            f"ALTER DATABASE {_quote(database)} OWNER TO {_quote(name)}",
        )
    if connection.exec_driver_sql(
        "SELECT NOT pg_has_role(current_user, nspowner, 'USAGE') FROM pg_namespace "
        "WHERE nspname='public'"
    ).scalar():
        yield PrivilegeFailure(
            subject,
            "lacks the privileges of the owner of schema public",
            "ALTER SCHEMA public OWNER TO pg_database_owner",
        )
    for role in sorted(_sediment_roles(connection, roles)):
        quoted = _quote(role)
        if not connection.execute(
            text("SELECT pg_has_role(current_user, :role, 'MEMBER WITH ADMIN OPTION')"),
            {"role": role},
        ).scalar_one():
            yield PrivilegeFailure(
                f"role {quoted}",
                f"doesn't grant {subject} the ADMIN option",
                f"GRANT {quoted} TO {_quote(name)} WITH ADMIN OPTION, run by a role "
                f"that holds ADMIN on {quoted}; or switch to administrator-"
                f"provisioned roles with the credentials of {quoted}",
            )
        attributes = (
            connection.execute(
                text(
                    "SELECT rolsuper, rolcreatedb, rolreplication, rolbypassrls "
                    "FROM pg_roles WHERE rolname=:role"
                ),
                {"role": role},
            )
            .mappings()
            .one()
        )
        for column, attribute in _ROLE_ATTRIBUTES:
            if (
                column in attributes
                and attributes[column]
                and not administrator[column]
            ):
                yield PrivilegeFailure(
                    f"role {quoted}",
                    f"holds {attribute}, which only a role with {attribute} can remove",
                    f"ALTER ROLE {quoted} NO{attribute}, run by a superuser",
                )
        grants = connection.execute(
            text(
                "SELECT parent.rolname, grantor.rolname, "
                "pg_has_role(current_user, m.roleid, 'MEMBER WITH ADMIN OPTION') "
                "AND pg_has_role(current_user, m.grantor, 'USAGE') "
                "FROM pg_auth_members m "
                "JOIN pg_roles parent ON parent.oid=m.roleid "
                "JOIN pg_roles member ON member.oid=m.member "
                "JOIN pg_roles grantor ON grantor.oid=m.grantor "
                "WHERE member.rolname=:role ORDER BY 1, 2"
            ),
            {"role": role},
        ).all()
        for parent, grantor, revocable in grants:
            if not revocable:
                yield PrivilegeFailure(
                    f"role {quoted}",
                    f"is a member of {_quote(parent)} through a grant by "
                    f"{_quote(grantor)} that {subject} can't revoke",
                    f"REVOKE {_quote(parent)} FROM {quoted} GRANTED BY "
                    f"{_quote(grantor)}, run by a superuser",
                )
    yield from _ownership_failures(connection, roles)


def _readable_revision(connection: Connection) -> RevisionState | None:
    """The schema revision, or None when this identity can't read it.

    The catalogs answer whether ``public.alembic_version`` exists without
    the search path or ``USAGE`` on ``public``, which an administrator can
    lack; only the migrator, runtime, and operator roles may read the table.
    """
    readable = connection.exec_driver_sql(
        "SELECT has_schema_privilege(n.oid, 'USAGE') "
        "AND has_table_privilege(c.oid, 'SELECT') FROM pg_class c "
        "JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='alembic_version'"
    ).scalar()
    if readable is None:
        return RevisionState.ABSENT
    return inspect_connection_revision(connection).state if readable else None


def _grant_and_validate(connection: Connection, roles: RoleNames) -> None:
    """The migrator's post-migration pass: columns, the owner's grants, validation."""
    _verify_known_columns(connection)
    _apply_grants(connection, roles)
    failures = dict.fromkeys(
        [
            *_database_failures(connection, roles),
            *_migrator_failures(connection, roles),
            *_privilege_failures(connection, roles.runtime, roles),
            *_privilege_failures(connection, roles.operator, roles),
        ]
    )
    if failures:
        raise DatabasePrivilegeError("\n  ".join(map(str, failures)))


def migrate_database(database_url: str, roles: RoleNames = DEFAULT_ROLES) -> bool:
    """Run the migrate step; return whether it granted and validated the roles.

    As the migrator, Alembic, column verification, the owner's grants, and
    validation of all three roles share one migration lock. Any other identity
    upgrades a single-owner database, one that grants no Sediment role any
    access, with Alembic alone; the API refuses that layout in production. On
    a database provisioned for Sediment's roles, another identity would create
    objects that the migrator doesn't own, so it's refused before Alembic.
    """
    migrator = False

    def gate(connection: Connection) -> None:
        nonlocal migrator
        identity = connection.exec_driver_sql("SELECT current_user").scalar_one()
        migrator = identity == roles.migrator
        if migrator:
            # Name a missing role state before Alembic turns it into a bare
            # permission error; relations wait for the migration.
            failures = dict.fromkeys(
                [
                    *_database_failures(connection, roles),
                    *_migrator_failures(connection, roles),
                    *_privilege_failures(
                        connection, roles.runtime, roles, relations=False
                    ),
                    *_privilege_failures(
                        connection, roles.operator, roles, relations=False
                    ),
                ]
            )
            if failures:
                raise DatabasePrivilegeError("\n  ".join(map(str, failures)))
            return
        if connection.execute(
            text(
                "SELECT EXISTS(SELECT 1 FROM pg_database d CROSS JOIN LATERAL "
                "aclexplode(d.datacl) a JOIN pg_roles r ON r.oid=a.grantee "
                "WHERE d.datname=current_database() AND r.rolname = ANY(:roles))"
            ),
            {"roles": list(roles)},
        ).scalar_one():
            raise DatabasePrivilegeError(
                f"database grants Sediment roles, so {_quote(identity)} can't "
                f"migrate it; fix: run `sediment db upgrade` as "
                f"{_quote(roles.migrator)}, which owns every Sediment object"
            )

    def grant(connection: Connection) -> None:
        if migrator:
            _grant_and_validate(connection, roles)

    upgrade_database(database_url, before_upgrade=gate, after_upgrade=grant)
    return migrator


@dataclass(frozen=True)
class DatabaseCheck:
    """One read-only check of a dedicated database, as the connected identity.

    ``revision`` is None when the identity can't read the schema revision;
    the check then skips Sediment's table coverage, which the migrator's
    check covers.
    """

    identity: str
    revision: RevisionState | None
    failures: tuple[PrivilegeFailure, ...]


def check_database(
    database_url: str, roles: RoleNames = DEFAULT_ROLES
) -> DatabaseCheck:
    """Report every failed deployment check without changing the database.

    An identity other than a Sediment role is checked as the administrator
    that would provision this database. An absent schema is the expected
    state before the first migration, so table coverage waits for it.
    """
    engine = create_postgres_engine(database_url)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            verify_minimum_server_version(connection)
            identity = connection.exec_driver_sql("SELECT current_user").scalar_one()
            failures: list[PrivilegeFailure] = []
            if identity not in roles:
                failures += _provisioning_failures(connection, roles)
            failures += _database_failures(connection, roles)
            failures += _migrator_failures(connection, roles)
            revision = _readable_revision(connection)
            if revision in {RevisionState.BEHIND, RevisionState.AHEAD}:
                failures.append(
                    PrivilegeFailure(
                        "database schema",
                        f"revision is {revision.value}; the supported head is "
                        f"{HEAD_REVISION}",
                        "run `sediment db upgrade` with the release that "
                        "supports this schema",
                    )
                )
            for role in (roles.runtime, roles.operator):
                failures += _privilege_failures(
                    connection,
                    role,
                    roles,
                    coverage=revision is RevisionState.AT_HEAD,
                )
            connection.rollback()
    except (DatabasePrivilegeError, DatabaseOperationError, DatabaseURLValidationError):
        raise
    except Exception:
        raise database_operation_error("check database", database_url) from None
    finally:
        engine.dispose()
    return DatabaseCheck(identity, revision, tuple(dict.fromkeys(failures)))


def validate_runtime_privileges(
    engine: Engine, roles: RoleNames = DEFAULT_ROLES
) -> None:
    """Read-only startup gate; callers explicitly bypass it in development only."""
    try:
        with engine.connect() as connection:
            current, session = connection.exec_driver_sql(
                "SELECT current_user, session_user"
            ).one()
            if current != roles.runtime or session != roles.runtime:
                raise DatabasePrivilegeError(
                    f"API requires the {roles.runtime} database role"
                )
            _validate_privileges(connection, roles.runtime, roles)
    except DatabasePrivilegeError:
        raise
    except Exception:
        raise DatabasePrivilegeError(
            "could not validate database runtime privileges"
        ) from None
