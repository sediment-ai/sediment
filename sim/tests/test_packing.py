# SPDX-License-Identifier: AGPL-3.0-or-later
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

import pytest
from sediment_core import FactStore
from sqlalchemy import create_engine

from sim.inference_storage import fixture, pack, unpack
from sim.packing import HEADER, batch, decode, drain, encode, setup
from sim.storage_scope import adapt


def test_frame():
    owner = ("org", "session")
    rows = [("a", [b"\x00hello", b"[]", b"{}"]), ("b", [b"abc", b"[]", b"{}"])]
    size, frame = encode(owner, "ior", rows)
    data = unpack(frame, size)
    assert [v for _, v in decode(owner, "ior", size, frame)] == [v for _, v in rows]
    for bad in [
        frame[:-1],
        frame + b"x",
        b"S2" + frame[2:],
        pack(b"B2" + data[2:]),
        pack(data[: HEADER.size] + bytes(len(data) - HEADER.size)),
        frame[:-1] + bytes([frame[-1] ^ 1]),
    ]:
        with pytest.raises(ValueError):
            decode(owner, "ior", size, bad)
    for args in [
        (("other", "session"), "ior", size),
        (("org", "other"), "ior", size),
        (owner, "ir", size),
        (owner, "ior", size + 1),
    ]:
        with pytest.raises(ValueError):
            decode(*args, frame)


@pytest.mark.parametrize("layout", "FGH")
def test_publication(postgres_database_factory, layout):
    engine = create_engine(postgres_database_factory(), hide_parameters=True)
    try:
        setup(engine)
        store = FactStore(engine)
        a, b, c = list(islice(fixture("smoke"), 3))
        for fact in (c, a):
            assert store.store_inference_call(fact)
        for step in ("locked", "verified", "located"):

            def interrupt(stage):
                if stage == step:
                    raise RuntimeError

            with pytest.raises(RuntimeError), engine.begin() as conn:
                batch(conn, layout, hook=interrupt)
        counts = Counter()
        adapt(engine, layout, counts)
        with store.read_snapshot() as old:
            assert old.read_inference_calls(a.org_id) == [a, c]
            with engine.begin() as conn, ThreadPoolExecutor(1) as pool:

                def overlap(stage):
                    if stage == "located":
                        assert pool.submit(drain, engine, layout).result() == 0
                        assert store.read_inference_calls(a.org_id) == [a, c]
                        assert store.store_inference_call(b)

                assert batch(conn, layout, hook=overlap) == 2
            assert old.read_inference_calls(a.org_id) == [a, c]
        assert drain(engine, layout, 1) == 1
        assert drain(engine, layout) == 0
        assert not store.store_inference_call(a)
        assert store.read_inference_calls("other") == []
        key = (c.org_id, "inference_calls", c.inference_call_id)
        with store.read_snapshot() as snapshot:
            assert snapshot.read_inference_calls(a.org_id) == [a, b, c]
            store.quarantine_fact(*key, reason="test")
            assert snapshot.read_inference_calls(a.org_id) == [a, b, c]
            assert store.read_inference_calls(a.org_id) == [a, b]
        store.release_fact(*key, reason="test")
        assert store.read_inference_calls(a.org_id) == [a, b, c]
        for change in ("slot=1", "slot=-1", "slot=99", "input_messages_bytes=1"):
            with pytest.raises(ValueError), engine.begin() as conn:
                conn.exec_driver_sql(
                    f"update inference_calls set {change} where inference_call_id=%s",
                    (a.inference_call_id,),
                )
                from sim.packing import Reader, expression

                item = conn.exec_driver_sql(
                    "select "
                    + expression(layout, "input_messages")
                    + " from inference_calls where inference_call_id=%s",
                    (a.inference_call_id,),
                ).scalar()
                Reader(conn.connection.driver_connection, layout, counts).field(
                    "input_messages", item
                )
        with engine.begin() as conn:
            conn.exec_driver_sql("update bodies set body=set_byte(body,0,0)")
        with pytest.raises(ValueError):
            store.read_inference_calls(a.org_id)
    finally:
        engine.dispose()
