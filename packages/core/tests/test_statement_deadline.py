# SPDX-License-Identifier: AGPL-3.0-or-later
"""FactStore statement_deadline must bound every statement in a snapshot."""

from __future__ import annotations

import time

import psycopg
import pytest
from sediment_core.store import FactStore
from sqlalchemy import select, values
from sqlalchemy.exc import OperationalError


def test_expired_statement_deadline_aborts_before_opening_snapshot(postgres_engine):
    store = FactStore(postgres_engine, statement_deadline=time.monotonic() - 1.0)
    with pytest.raises(OperationalError) as error:
        with store.read_snapshot():
            pytest.fail("expired deadline opened a snapshot")
    assert isinstance(error.value.orig, psycopg.errors.QueryCanceled)
    assert error.value.orig.sqlstate == "57014"


def test_multi_statement_snapshot_refreshes_remaining_deadline(postgres_engine):
    deadline = time.monotonic() + 0.45
    store = FactStore(postgres_engine, statement_deadline=deadline)
    with pytest.raises(OperationalError) as error:
        with store.read_snapshot() as snapshot:
            snapshot._connection.exec_driver_sql("SELECT pg_sleep(0.25)")
            snapshot._connection.exec_driver_sql("SELECT pg_sleep(0.25)")
    assert isinstance(error.value.orig, psycopg.errors.QueryCanceled)
    assert error.value.orig.sqlstate == "57014"
    assert time.monotonic() < deadline + 0.35


def test_deadline_reached_between_statements_aborts_immediately(postgres_engine):
    deadline = time.monotonic() + 0.2
    store = FactStore(postgres_engine, statement_deadline=deadline)
    with pytest.raises(OperationalError) as error:
        with store.read_snapshot() as snapshot:
            snapshot._connection.exec_driver_sql("SELECT 1")
            time.sleep(0.25)
            snapshot._connection.exec_driver_sql("SELECT 1")
    assert isinstance(error.value.orig, psycopg.errors.QueryCanceled)
    assert "statement deadline exceeded" in str(error.value)


def test_deadline_refresh_preserves_yield_per_server_cursor(postgres_engine):
    from sqlalchemy import Integer, column

    store = FactStore(postgres_engine, statement_deadline=time.monotonic() + 30.0)
    rows = values(column("n", Integer), name="stream_rows").data([(1,), (2,), (3,)])
    statement = select(rows.c.n).execution_options(yield_per=1)
    with store.read_snapshot() as snapshot:
        with snapshot._connection.execute(statement) as result:
            assert [row[0] for row in result] == [1, 2, 3]
