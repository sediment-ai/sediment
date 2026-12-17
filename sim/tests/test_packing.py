# SPDX-License-Identifier: AGPL-3.0-or-later
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

import pytest
from sediment_core import FactStore
from sediment_core.store import OperationalReportLimitExceeded
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from sim.capacity_storage import history, training_fixture
from sim.storage_reads import publish
from sim.inference_storage import fixture, pack, unpack
from sim.packing import CUTOFF, HEADER, batch, decode, drain, encode, setup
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


@pytest.mark.parametrize("recent", [False, True])
def test_scoped_reader(postgres_database_factory, monkeypatch, recent):
    monkeypatch.setenv("SEDIMENT_ORG_ID", "testorg")
    monkeypatch.setenv("SEDIMENT_DEV_MODE", "true")
    monkeypatch.setenv("SEDIMENT_DATABASE_URL", "postgresql://localhost/unused")

    from fastapi import HTTPException
    from sediment_core.evidence import EvidenceReference
    from sediment_api.routers import query

    engine = create_engine(postgres_database_factory(), hide_parameters=True)
    try:
        setup(engine, recent=recent)
        store = FactStore(engine)
        a, b, *_, other = list(fixture("smoke"))
        foreign = a.model_copy(
            update={"org_id": "foreign", "inference_call_id": "foreign-id"}
        )
        for fact in (a, b, other, foreign):
            assert store.store_inference_call(fact)
        assert drain(engine, "G", recent=recent, minimum=CUTOFF) == 4
        counts = Counter()
        adapt(engine, "G", counts, recent=recent, batched=True)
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


def archive(name):
    import gzip
    from pathlib import Path

    path = Path(__file__).parents[1] / "inference-storage" / f"{name}.json.gz"
    return json.loads(gzip.decompress(path.read_bytes()))


def test_qualification_archive():
    data = archive("packing")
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


def test_split_receipt_and_cutoff(postgres_database_factory):
    engine = create_engine(postgres_database_factory(), hide_parameters=True)
    try:
        setup(engine, recent=True)
        store = FactStore(engine)
        # [] plus {"x":""} is ten serialized bytes.
        small, eligible = [
            f.model_copy(update={"raw": {"x": "a" * (size - 10)}})
            for f, size in zip(history(2), (CUTOFF - 1, CUTOFF), strict=True)
        ]
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "alter table recent add constraint refuse check(false)"
            )
        with pytest.raises(IntegrityError):
            store.store_inference_call(eligible)
        with engine.begin() as conn:
            for table in ("inference_calls", "sessions", "inference_call_aliases"):
                assert (
                    conn.exec_driver_sql(f"select count(*) from {table}").scalar() == 0
                )
            conn.exec_driver_sql("alter table recent drop constraint refuse")
        assert store.store_inference_call(small)
        with ThreadPoolExecutor(2) as pool:
            assert sorted(
                pool.map(store.store_inference_call, [eligible, eligible])
            ) == [False, True]
        with engine.connect() as conn:
            assert (
                conn.exec_driver_sql(
                    "select inference_call_id from recent"
                ).scalar_one()
                == eligible.inference_call_id
            )
        adapt(engine, "G", Counter(), recent=True, batched=True)
        with store.read_snapshot() as old:
            expected = [small, eligible]
            assert old.read_inference_calls(small.org_id) == expected
            assert drain(engine, "G", recent=True, minimum=CUTOFF) == 1
            assert old.read_inference_calls(small.org_id) == expected
            assert store.read_inference_calls(small.org_id) == expected
        assert not store.store_inference_call(eligible)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("select count(*) from recent").scalar() == 0
        assert drain(engine, "G", recent=True, minimum=CUTOFF) == 0
    finally:
        engine.dispose()


def test_split_batch_and_publication(postgres_database_factory, tmp_path):
    engine = create_engine(postgres_database_factory(), hide_parameters=True)
    try:
        setup(engine, recent=True)
        store = FactStore(engine)
        calls = list(islice(fixture("smoke"), 10))
        for f in calls:
            assert store.store_inference_call(f)
        first = calls[0]
        training_fixture(store, first, tmp_path, 1)
        counts = Counter()
        adapt(engine, "G", counts, recent=True, batched=True)
        expected = publish(store, tmp_path)

        def pack_one():
            with engine.begin() as conn:
                assert (
                    batch(
                        conn,
                        "G",
                        1,
                        recent=True,
                        minimum=CUTOFF,
                        session=first.session_id,
                    )
                    == 1
                )

        for _ in range(8):
            pack_one()
        counts.clear()
        assert store.read_session_inference_calls(first.org_id, first.session_id) == [
            f.model_copy(update={"raw": {}}) for f in calls
        ]
        assert counts["blocks"] == counts["frames_fetched"] == 8
        assert counts["queries"] == 4
        assert publish(store, tmp_path) == expected
        # A missing recent row must not turn into an empty field.
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "delete from recent where inference_call_id=%s",
                (calls[-1].inference_call_id,),
            )
        with pytest.raises(ValueError, match="invalid payload block"):
            store.read_session_inference_calls(first.org_id, first.session_id)
    finally:
        engine.dispose()


def test_review_archive():
    review = archive("packing-review")
    assert review["small2048/result.json"]["packed"] == 0
    assert review["large2048/result.json"]["packed"] == 300
    for run in range(1, 4):
        reference = review[f"probe-{run}-A.json"]
        for mode, queries in (("G", 44), ("B", 4)):
            trial = review[f"probe-{run}-{mode}.json"]
            assert trial["sha"] == reference["sha"]
            assert trial["random"]["sha"] == reference["random"]["sha"]
            assert trial["body_statements"] == queries
            assert trial["counts"]["blocks"] == 44
            assert trial["fetches"] == reference["fetches"] == 51
    old, new = (review["v5.json"][k] for k in ("0", "16"))
    assert old["data"] == new["data"]
    assert old["counts"]["queries"] == 123
    assert new["counts"]["queries"] == 43


def test_sustained_archive():
    data = archive("packing-checkpoints")
    recovery = data["recovery"]
    assert recovery["sha256"] == archive("packing")["screen"]["smoke"]["sha256"]
    assert recovery["mixed_restore"] == recovery["restarted"] == 60
    assert recovery["resumed"] == 40 and recovery["disk"] == "53400"
    for stage in ("locked", "verified", "located"):
        assert recovery[stage] == "57P01"
    for period in ("8", "12"):
        trials = data[period]
        for mode in ("text", "inline", "separate", "early"):
            trial = trials[mode]
            assert trial["mode"] == mode
            assert (
                trial["sha256"]
                == "597c11995d6f59e4a964722aa98d6507e4a2709a8dcf499583d06892314116d9"
            )
            cycles = trial["cycles"]
            packed = mode != "text"
            assert len(cycles) == 8
            assert ("recent" in trial["inventory"]) == (mode in ("separate", "early"))
            assert all(c["pending"] == (50 if packed else None) for c in cycles)
            assert trial["final"]["pending"] == (0 if packed else None)
            for c in [*cycles, trial["final"]]:
                assert 0 <= c["images"] <= c["wal"]
            for c in cycles[1:]:
                assert c["checkpoint_s"] > 0
                read = c["read"]
                assert read["records"] == 50 and read["logical"] == 72492655
                assert read["queries"] == (7 if packed else 3)
                if packed:
                    assert c["pack_commits"] > 0
                    assert read["frames_fetched"] == read["blocks"] == 44
                    assert read["decompressed"] == 145209158
                    assert read["peak_page"] <= 8 * 1024**2
            if period == "12":
                assert trial["period"] == 12
                for path in ("metadata", "output"):
                    assert not trial["idle"][path]["counts"].get("blocks")
                assert trial["idle"]["full"]["counts"]["records"] == 100
