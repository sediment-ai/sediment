# SPDX-License-Identifier: AGPL-3.0-or-later
"""Physical experiments use private databases because they change the schema."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest
from sediment_core import FactStore
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from sim.storage_scope import adapt

from sim.inference_storage import (
    FIELDS,
    LAYOUTS,
    LIMIT,
    configure,
    decode,
    digest,
    fixture,
    join_fields,
    pack,
    unpack,
)


def test_bad_frames():
    frame = pack(b"private" * 10000)
    for bad in (
        None,
        b"",
        b"S2" + frame[2:],
        frame[:-1],
        frame + frame,
        frame[:-1] + bytes([frame[-1] ^ 1]),
    ):
        with pytest.raises(ValueError, match="^invalid storage record$"):
            unpack(bad, 70000)
    for size in (-1, 1, LIMIT + 1):
        with pytest.raises(ValueError, match="invalid storage record"):
            unpack(frame, size)


def test_boundaries():
    values = (
        b"[]",
        '["零\\u0000"]'.encode(),
        b'{"extra":[NaN,Infinity,-Infinity,-0.0]}',
    )
    lengths = list(map(len, values))
    frame = pack(join_fields(values))
    assert decode("whole", FIELDS, [*lengths, frame]) == values
    with pytest.raises(ValueError, match="invalid boundaries"):
        decode("whole", FIELDS, [lengths[1], lengths[0], lengths[2], frame])


@pytest.mark.parametrize("layout", LAYOUTS)
def test_physical_receipts(postgres_database_factory, layout):
    engine = create_engine(postgres_database_factory(), hide_parameters=True)
    try:
        configure(engine, layout)
        store = FactStore(engine)
        first = next(fixture("smoke"))
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sorted(workers.map(store.store_inference_call, [first, first])) == [
                False,
                True,
            ]
        assert not store.store_inference_call(
            first.model_copy(update={"inference_call_id": "other"})
        )
        adapt(engine, layout, Counter())
        key = (first.org_id, "inference_calls", first.inference_call_id)
        assert store.read_inference_calls("different") == []
        assert store.read_inference_calls(first.org_id) == [first]
        store.quarantine_fact(*key, reason="storage test")
        assert not store.store_inference_call(first)
        assert store.read_inference_calls(first.org_id) == []
        store.release_fact(*key, reason="storage test")
        assert store.read_inference_calls(first.org_id) == [first]
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "alter table inference_call_aliases add constraint fail_insert check (false) not valid"
            )
        with pytest.raises(IntegrityError):
            store.store_inference_call(
                first.model_copy(
                    update={
                        "inference_call_id": "rollback",
                        "model_call_id": "rollback",
                        "session_id": "rollback",
                    }
                )
            )
        with engine.begin() as conn:
            assert conn.exec_driver_sql("select count(*) from sessions").scalar() == 1
            assert (
                conn.exec_driver_sql(
                    "select count(*) from inference_call_aliases"
                ).scalar()
                > 0
            )
            assert (
                digest(conn, layout)
                == "4f1b3edf30f507363768fc7903973465a40eadda48239c1d17a98a44990126d0"
            )
            if layout == "split":
                conn.exec_driver_sql("delete from bodies")
                with pytest.raises(ValueError, match="invalid storage record"):
                    digest(conn, layout)
    finally:
        engine.dispose()
