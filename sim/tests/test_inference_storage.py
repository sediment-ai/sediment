# SPDX-License-Identifier: AGPL-3.0-or-later
"""Physical experiments use private databases because they change the schema."""

import gzip
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sediment_core import FactStore
from sediment_core.evidence import EvidenceReadError
from sediment_core.store import OperationalReportLimitExceeded
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from sim.capacity_storage import training_fixture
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
from sim.storage_reads import publish, read
from sim.storage_scope import adapt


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
def test_physical_receipts(postgres_database_factory, layout, monkeypatch):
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
        counts = Counter()
        adapt(engine, layout, counts)
        key = (first.org_id, "inference_calls", first.inference_call_id)
        assert store.read_inference_calls("different") == []
        assert store.read_inference_calls(first.org_id) == [first]
        with store.read_snapshot() as snapshot:
            assert snapshot.read_inference_calls(first.org_id) == [first]
            store.quarantine_fact(*key, reason="storage test")
            assert snapshot.read_inference_calls(first.org_id) == [first]
        assert not store.store_inference_call(first)
        assert store.read_inference_calls(first.org_id) == []
        store.release_fact(*key, reason="storage test")
        assert store.read_inference_calls(first.org_id) == [first]
        counts.clear()
        with monkeypatch.context() as patch:
            patch.setattr("sediment_core.store.INFERENCE_CALL_ROW_BYTES_LIMIT", 1)
            with pytest.raises(
                OperationalReportLimitExceeded, match="encoded content bytes"
            ):
                list(
                    store.iter_inference_calls_by_ids(
                        first.org_id, {first.inference_call_id}
                    )
                )
            assert counts["records"] == 0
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


def test_scoped_evidence_and_published_files(postgres_database_factory, tmp_path):

    calls = list(fixture("smoke"))[:10]
    reference = None
    for layout in LAYOUTS:
        root = tmp_path / layout
        root.mkdir()
        engine = create_engine(postgres_database_factory(), hide_parameters=True)
        try:
            configure(engine, layout)
            store = FactStore(engine)
            for call in calls:
                assert store.store_inference_call(call)
            training_fixture(store, calls[0], root, 1)
            counts = Counter()
            adapt(engine, layout, counts)
            target = calls[-1]
            sid = target.session_id
            assert len(read(store, root, target, sid, "metadata")) == 10
            assert not counts["records"]
            result = {}
            for path in ("output", "input", "context"):
                counts.clear()
                result[path] = read(store, root, target, sid, path)
                assert not counts["raw"]
                if path == "context":
                    assert counts["records"] == 10
                else:
                    assert counts["records"] == 1
                    assert result[path].items[0].reference.side == path
                    assert (
                        counts[path + "_messages"]
                        == counts["input_messages"] + counts["output_messages"]
                    )
            result["bundle"] = publish(store, root)
            if reference is None:
                reference = result
            assert result == reference
            store.quarantine_fact(
                target.org_id,
                "inference_calls",
                target.inference_call_id,
                reason="test",
            )
            counts.clear()
            with pytest.raises(EvidenceReadError, match="evidence_unavailable"):
                read(store, root, target, sid, "output")
            assert not counts["records"]
            assert (
                read(store, root, target, sid, "context")["parts"]
                < result["context"]["parts"]
            )
            assert counts["records"] == 9
        finally:
            engine.dispose()


@pytest.mark.parametrize("profile", ["smoke", "large"])
def test_recorded_read_trials(profile):
    root = Path(__file__).parents[1]
    prior = json.loads((root / "export-staging.json").read_bytes())["capacity"][
        profile
    ]["final"]["export"]["replay"]
    archive = root / "inference-storage" / f"reads-{profile}.json.gz"
    trials = json.loads(gzip.decompress(archive.read_bytes()))
    assert len(trials) == 3
    control = trials[0]["layouts"]["pglz"]
    for trial in trials:
        assert set(trial["layouts"]) == set(LAYOUTS)
        for paths in trial["layouts"].values():
            assert paths.keys() == control.keys()
            for name, pair in paths.items():
                assert pair["cold"]["physical"] > 0
                for state in ("cold", "warm"):
                    result = pair[state]
                    assert result["sha256"] == control[name]["cold"]["sha256"]
                    assert result["requested"] == control[name]["cold"]["requested"]
                    if name in ("metadata", "refusal"):
                        assert (
                            result["blocks"]["toast"]
                            == result["blocks"]["toast_hits"]
                            == 0
                        )
                        assert result["counters"].get("records", 0) == 0
                    if name == "publish":
                        files = result["detail"]["files"]
                        assert files == control["publish"]["cold"]["detail"]["files"]
                        assert (
                            files["manifest.json"]["sha256"] == prior["manifest_sha256"]
                        )
                        assert {k: v["bytes"] for k, v in files.items()} == prior[
                            "published"
                        ]
                        assert (
                            result["detail"]["training"]["dpo"]["sha256"]
                            == prior["offline_sha256"]
                        )
