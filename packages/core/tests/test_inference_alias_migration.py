# SPDX-License-Identifier: AGPL-3.0-or-later
"""Physical alias upgrades preserve canonical evidence and reject stale writers."""

import json

from alembic import command
import pytest
from sqlalchemy import Engine, MetaData, Table, create_engine, event, inspect, text
from sediment_core.postgres_schema import inference_calls
from sqlalchemy.exc import IntegrityError

from sediment_core import (
    TextPart,
    ToolCallPart,
)
from sediment_core.postgres_migrations import (
    _alembic_config,
    inspect_revision,
)
from test_inference_call_witnesses import call


def legacy_engine(postgres_database_factory):
    url = postgres_database_factory(migrated=False)
    engine = create_engine(url)
    with engine.connect() as connection:
        config = _alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "0010_repository_identity")
    return url, engine


def finish_upgrade(engine):
    """Upgrade past the alias revision; 0018 refuses a populated database."""
    with engine.connect() as connection:
        config = _alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "0017_session_commit_lookup")


def insert_legacy(connection, fact):
    table = Table("inference_calls", MetaData(), autoload_with=connection)
    values = {
        name: value
        for name, value in fact.model_dump(mode="python").items()
        if name in table.c
    }
    for name in ("input_messages", "output_messages", "raw"):
        values[name] = json.dumps(values[name], ensure_ascii=True)
    connection.execute(table.insert().values(**values))


def test_alias_migration_backfills_all_canonical_identifiers_and_repeats(
    postgres_database_factory,
):
    url, engine = legacy_engine(postgres_database_factory)
    exceptional = call("exceptional", ["shared", "shared", "provider-exceptional"])
    exceptional.output_messages[0].parts += [
        TextPart(content="\x00\ud800"),
        ToolCallPart(
            id="long-" + "x" * 12_800,
            name="Edit",
            arguments={"nan": float("nan"), "inf": float("inf"), "text": "\udfff\x00"},
        ),
    ]
    facts = [
        exceptional,
        call("empty", [], model_call_id=None),
        call("quarantined", ["hidden"]),
    ]
    try:
        with engine.begin() as connection:
            for fact in facts:
                insert_legacy(connection, fact)
            before = connection.execute(
                text(
                    "SELECT inference_call_id, input_messages, output_messages, raw FROM inference_calls ORDER BY inference_call_id"
                )
            ).all()

        finish_upgrade(engine)
        finish_upgrade(engine)
        with engine.connect() as connection:
            after = connection.execute(
                text(
                    "SELECT inference_call_id, input_messages, output_messages, raw FROM inference_calls ORDER BY inference_call_id"
                )
            ).all()
            assert after == before
            assert connection.execute(
                text(
                    "SELECT inference_call_id, call_alias_count FROM inference_calls ORDER BY inference_call_id"
                )
            ).all() == [("empty", 0), ("exceptional", 3), ("quarantined", 2)]
        # The store reads only the head schema, so check the copied rows directly.
        with engine.connect() as connection:
            owners = connection.execute(
                text(
                    "SELECT inference_call_id FROM inference_call_aliases "
                    "WHERE call_id = ANY(:ids) ORDER BY 1"
                ),
                {"ids": ["hidden", "long-" + "x" * 12_800]},
            ).scalars()
            assert list(owners) == ["exceptional", "quarantined"]
    finally:
        engine.dispose()


def test_failed_alias_migration_rolls_back_and_can_retry(postgres_database_factory):
    url, engine = legacy_engine(postgres_database_factory)
    with engine.begin() as connection:
        insert_legacy(connection, call("retained", ["tool"]))

    def fail(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("CREATE INDEX ix_inference_call_aliases_lookup"):
            raise RuntimeError("injected index creation failure")

    event.listen(Engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="injected index"):
            finish_upgrade(engine)
    finally:
        event.remove(Engine, "before_cursor_execute", fail)
    try:
        assert inspect_revision(url).database_revision == "0010_repository_identity"
        with engine.connect() as connection:
            assert "inference_call_aliases" not in inspect(connection).get_table_names()
            assert "call_alias_count" not in {
                column["name"]
                for column in inspect(connection).get_columns("inference_calls")
            }
            assert (
                connection.execute(
                    text("SELECT count(*) FROM inference_calls")
                ).scalar_one()
                == 1
            )
        finish_upgrade(engine)
        with engine.connect() as connection:
            assert "retained" in connection.scalars(
                text(
                    "SELECT inference_call_id FROM inference_call_aliases "
                    "WHERE call_id = 'tool'"
                )
            )
    finally:
        engine.dispose()


def test_insert_without_alias_count_fails_atomically(postgres_engine):
    values = call("stale", ["tool"]).model_dump(exclude={"schema_version"})
    with pytest.raises(IntegrityError):
        with postgres_engine.begin() as connection:
            connection.execute(inference_calls.insert().values(**values))
    with postgres_engine.connect() as connection:
        for table in ("inference_calls", "inference_call_aliases"):
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 0
