# SPDX-License-Identifier: AGPL-3.0-or-later
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

import pytest
from sediment_core import FactStore
from sediment_core.store import OperationalReportLimitExceeded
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
def test_publication(postgres_database_factory, layout, monkeypatch):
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
        counts.clear()
        with monkeypatch.context() as patch:
            patch.setattr("sediment_core.store.INFERENCE_CALL_ROW_BYTES_LIMIT", 1)
            with pytest.raises(
                OperationalReportLimitExceeded, match="encoded content bytes"
            ):
                list(store.iter_inference_calls_by_ids(a.org_id, {a.inference_call_id}))
        assert not counts["records"] and not counts["blocks"]
        for change in (
            "bid=null",
            "slot=null",
            "slot=1",
            "slot=-1",
            "slot=99",
            "input_messages_bytes=1",
        ):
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


def test_scoped_reader(postgres_database_factory, monkeypatch):
    monkeypatch.setenv("SEDIMENT_ORG_ID", "testorg")
    monkeypatch.setenv("SEDIMENT_DEV_MODE", "true")
    monkeypatch.setenv("SEDIMENT_DATABASE_URL", "postgresql://localhost/unused")

    from fastapi import HTTPException
    from sediment_core.evidence import EvidenceReference
    from sediment_api.routers import query

    engine = create_engine(postgres_database_factory(), hide_parameters=True)
    try:
        setup(engine)
        store = FactStore(engine)
        a, b, *_, other = list(fixture("smoke"))
        foreign = a.model_copy(
            update={"org_id": "foreign", "inference_call_id": "foreign-id"}
        )
        for fact in (a, b, other, foreign):
            assert store.store_inference_call(fact)
        assert drain(engine, "G") == 4
        counts = Counter()
        adapt(engine, "G", counts)
        monkeypatch.setattr(query.settings, "org_id", a.org_id)
        monkeypatch.setattr(query.settings, "retrieval_session_ids", [a.session_id])
        monkeypatch.setattr(query.settings, "retrieval_session_id", None)

        def request(fact):
            return query._run_evidence(
                store,
                "read",
                fact.session_id,
                references=[EvidenceReference(fact.inference_call_id, "input", 0, 0)],
                scoped=True,
            )

        with pytest.raises(HTTPException) as denied:
            request(other)
        assert denied.value.status_code == 403 and not counts
        before = request(a).body
        assert counts["neighbors"] == 1 and counts["blocks"] == 1
        store.quarantine_fact(
            a.org_id, "inference_calls", b.inference_call_id, reason="test"
        )
        assert json.loads(request(a).body)["items"] == json.loads(before)["items"]
        with pytest.raises(HTTPException) as hidden:
            request(b)
        assert hidden.value.status_code == 409
        assert store.read_inference_calls("foreign") == [foreign]
        assert (
            store.read_inference_calls(a.org_id, inference_call_ids={"foreign-id"})
            == []
        )
    finally:
        engine.dispose()


def validate_probe(trial, layout, path, expected):
    from sim.storage_reads import check_native_trace

    for state in ("cold", "warm"):
        item = trial["layouts"][layout][path][state]
        reference = trial["layouts"]["pglz"][path][state]
        counts = item["counters"]
        assert item["sha256"] == reference["sha256"]
        assert item["requested"] == reference["requested"]
        assert counts.get("blocks", 0) == expected
        assert counts["queries"] == reference["counters"]["queries"] + expected
        check_native_trace(layout, path, state, counts, item["trace"])
        assert item["expanded"] == item["trace"].get("native_bytes", 0) + counts.get(
            "decompressed", 0
        )
        assert item["relation_bytes"] == sum(
            item["trace"].get(k, 0)
            for k in ("heap", "heap_index", "toast", "toast_index")
        )


def test_qualification_archive():
    import gzip
    from pathlib import Path

    data = json.loads(
        gzip.decompress(
            (
                Path(__file__).parents[1] / "inference-storage/packing.json.gz"
            ).read_bytes()
        )
    )
    paced = data["paced"]
    assert paced["calls"] == 1260 and len(paced["backlog"]) == 120
    assert paced["suffix"] == 0
    recovery = data["recovery"]
    assert recovery["sha256"] == data["screen"]["smoke"]["sha256"]
    assert recovery["mixed_restore"] == recovery["restarted"] == 60
    assert recovery["resumed"] == 40
    assert recovery["disk"] == "53400"
    for stage in ("locked", "verified", "located"):
        assert recovery[stage] == "57P01"
    for row in data["physical"].values():
        assert row["sha256"] == data["screen"][row["profile"]]["sha256"]
        for path, sample in row.get("busy", {}).items():
            assert sample["writes"] > 0
            if row["profile"] == "large":
                assert (
                    sample["sha256"]
                    == data["physical"]["control-pglz"]["busy"][path]["sha256"]
                )
    # The selected Session forms 44 groups. The context Session forms 17.
    for name in ("cold", "cold2"):
        trial = data[name]
        for layout in "FGH":
            for path, n in dict(
                metadata=0,
                refusal=0,
                input=1,
                output=int(layout == "F"),
                full=2 if layout == "H" else 1,
                session=44,
                context=17,
                model=88 if layout == "F" else 0,
                publish=88 if layout == "G" else 132,
            ).items():
                validate_probe(trial, layout, path, n)
        item = trial["layouts"]["G"]["session"]["warm"]
        for target, key in [
            (item, "sha256"),
            (item, "requested"),
            (item, "expanded"),
            (item["counters"], "blocks"),
        ]:
            before = target[key]
            target[key] = 0
            with pytest.raises(AssertionError):
                validate_probe(trial, "G", "session", 44)
            target[key] = before
