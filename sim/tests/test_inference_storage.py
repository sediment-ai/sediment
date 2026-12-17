# SPDX-License-Identifier: AGPL-3.0-or-later
"""Physical experiments use private databases because they change the schema."""

import gzip
import hashlib
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import zstandard as zstd
from sediment_core import FactStore
from sediment_core.evidence import EvidenceReadError
from sediment_core.store import OperationalReportLimitExceeded
from sediment_export.derived_bundle import canonical_json_bytes
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from sim.capacity_storage import training_fixture
from sim.inference_storage import (
    FIELDS,
    LAYOUTS,
    LIMIT,
    PROFILES,
    configure,
    decode,
    digest,
    fixture,
    join_fields,
    pack,
    supports_lz4,
    unpack,
)
from sim.storage_reads import publish, read
from sim.storage_scope import adapt


def test_bad_frames():
    with pytest.raises(ValueError, match="empty storage record"):
        pack(b"")
    empty = b"S1" + zstd.ZstdCompressor(write_checksum=True).compress(b"")
    for bad in (empty, empty[:-1], empty + b"x", empty[:-1] + bytes([empty[-1] ^ 1])):
        with pytest.raises(ValueError, match="invalid storage record"):
            unpack(bad, 0)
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
        if layout == "lz4" and not supports_lz4(engine):
            pytest.skip("PostgreSQL built without LZ4")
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
        if layout == "pglz":
            with (
                engine.connect() as conn,
                pytest.raises(ValueError, match="unexpected payload projection"),
            ):
                conn.exec_driver_sql(
                    "SELECT inference_calls.output_messages AS unused FROM inference_calls"
                )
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
            if layout == "lz4" and not supports_lz4(engine):
                continue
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


ROOT = Path(__file__).parents[1]
ARCHIVES = ROOT / "inference-storage"
# Pin observations that cannot be recomputed from the returned data, including
# raw backend counters. Regenerate only after reviewing a new qualification.
OBSERVATIONS = {
    "large": "f7ea0d9421ea4b5de4d01c6022625bc2eb3c318c9c1be9c2e803ef58764356a0",
    "smoke": "2d1325fc388adfc24ed347a59a6909d396d6bf4c8416a18141862659240a70a9",
}


def test_historical_controls():
    expected = {
        "reads-large.json": "21c998263d9616b859ab5b2012d24a2a1f04d0c0ef3732d36eabee45d61e39b4",
        "reads-smoke.json": "ed2e62edad155b6d736aacead2937ecc17d66d206a9708bc752adab4ac83d480",
    }
    for name, sha in expected.items():
        data = gzip.decompress((ARCHIVES / (name + ".gz")).read_bytes())
        assert hashlib.sha256(data).hexdigest() == sha


def validate_result(result, layout, name, reference, prior):
    counts = result["counters"]
    requested = sum(counts.get(field, 0) for field in FIELDS)
    for field in (*FIELDS, "records"):
        assert counts.get(field, 0) == reference["counters"].get(field, 0)
    assert requested == result["requested"] == reference["requested"]
    assert result["sha256"] == reference["sha256"]
    size = result["result_bytes"]
    assert size == reference["result_bytes"] > 0
    trace = result["trace"]
    assert all(type(value) is int and value >= 0 for value in trace.values())
    relation = sum(
        trace.get(k, 0) for k in ("heap", "heap_index", "toast", "toast_index")
    )
    assert relation == result["relation_bytes"]
    physical = result["physical"]
    assert physical >= relation + trace.get("other", 0)
    expanded = trace.get("native_bytes", 0)
    if layout not in ("pglz", "lz4"):
        decoded = counts.get("logical", 0)
        if layout in ("whole", "split"):
            decoded += 12 * counts.get("records", 0)
        assert decoded == counts.get("decompressed", 0)
        expanded += decoded
    assert expanded == result["expanded"]
    assert result["disk_per_result"] == physical / size
    assert result["decoded_per_result"] == expanded / size
    for key, value in (
        ("disk", physical),
        ("decoded", expanded),
        ("relation", relation),
    ):
        assert result[key + "_per_requested"] == (
            value / requested if requested else None
        )
    if name in ("metadata", "refusal"):
        assert requested == counts.get("records", 0) == 0
        assert result["blocks"]["toast"] == result["blocks"]["toast_hits"] == 0
        assert trace.get("toast", 0) == trace.get("toast_index", 0) == 0
    else:
        assert requested > 0
    if name in ("publish", "context", "refusal"):
        detail = result["detail"]
        assert (
            hashlib.sha256(canonical_json_bytes(detail)).hexdigest() == result["sha256"]
        )
        assert detail == reference["detail"]
        if name == "context":
            assert detail["streamed"] == size
        if name == "publish":
            files = detail["files"]
            assert files["manifest.json"]["sha256"] == prior["manifest_sha256"]
            assert {k: v["bytes"] for k, v in files.items()} == prior["published"]
            assert sum(prior["published"].values()) == size
            assert detail["training"] == {
                "dpo": {"sha256": prior["offline_sha256"], "rows": 1, "skips": {}},
                "sft": {
                    "sha256": "c88d6025d558e5b4bd6c3d5210ea6c3f4447065ece96d03d80364b3746b363dc",
                    "rows": 1,
                    "skips": {"explicit_reject": 1},
                },
            }


def validate_trials(profile, trials):
    prior = json.loads((ROOT / "export-staging.json").read_bytes())["capacity"][
        profile
    ]["final"]["export"]["replay"]
    # Independent pre-audit semantic control. Ignore its old timing and I/O model.
    control = json.loads(
        gzip.decompress((ARCHIVES / f"reads-{profile}.json.gz").read_bytes())
    )[0]["layouts"]["pglz"]
    paths = {
        "metadata",
        "input",
        "output",
        "full",
        "session",
        "context",
        "model",
        "publish",
    }
    if profile == "large":
        paths.add("refusal")
    assert len(trials) == len(LAYOUTS)
    for i, trial in enumerate(trials):
        assert trial["large"] is (profile == "large")
        assert trial["order"] == list(LAYOUTS[i:] + LAYOUTS[:i])
        assert set(trial["layouts"]) == set(trial["contention"]) == set(LAYOUTS)
        for layout, results in trial["layouts"].items():
            stress = trial["contention"][layout]
            assert stress["sha256"] == trials[0]["contention"]["pglz"]["sha256"]
            assert stress["seconds"] >= 10 and stress["writes"] >= 2
            assert stress["reads"] >= 256 and stress["reads"] % 128 == 0
            assert results.keys() == paths
            for name, pair in results.items():
                assert pair.keys() == {"cold", "warm"}
                assert pair["cold"]["relation_bytes"] > 0
                assert pair["warm"]["counters"] == pair["cold"]["counters"]
                for result in pair.values():
                    validate_result(result, layout, name, control[name]["cold"], prior)


@pytest.mark.parametrize("profile", ["smoke", "large"])
def test_recorded_read_trials(profile):
    data = gzip.decompress((ARCHIVES / f"audit-reads-{profile}.json.gz").read_bytes())
    validate_trials(profile, json.loads(data))
    assert hashlib.sha256(data).hexdigest() == OBSERVATIONS[profile]


@pytest.mark.parametrize("mutation", ["path", "physical", "ratio", "sft"])
def test_reject_modified_observations(mutation):
    trials = json.loads(
        gzip.decompress((ARCHIVES / "audit-reads-smoke.json.gz").read_bytes())
    )
    for trial in trials:
        for paths in trial["layouts"].values():
            if mutation == "path":
                del paths["context"]
            elif mutation == "physical":
                paths["output"]["cold"]["physical"] = 1
            elif mutation == "ratio":
                paths["output"]["cold"]["disk_per_requested"] = 1
            else:
                paths["publish"]["cold"]["detail"]["training"]["sft"]["sha256"] = (
                    "0" * 64
                )
    with pytest.raises(AssertionError):
        validate_trials("smoke", trials)


def test_physical_audit():
    data = gzip.decompress((ARCHIVES / "physical-audit.json.gz").read_bytes())
    profiles = json.loads(data)
    assert profiles.keys() == PROFILES.keys()
    for name, run in profiles.items():
        previous = json.loads(
            gzip.decompress((ARCHIVES / f"{name}.json.gz").read_bytes())
        )
        assert set(run["layouts"]) == set(LAYOUTS)
        for layout, row in run["layouts"].items():
            control = previous["layouts"][layout]
            assert row["payload_sha256"] == control["payload_sha256"]
            assert row["calls"] == control["calls"]
            assert row["reads"].keys() == control["reads"].keys()
            for path in row["reads"].keys() - {"plan"}:
                for key in (
                    "requested",
                    "logical_processed",
                    "returned_content",
                    "rows",
                ):
                    assert row["reads"][path][key] == control["reads"][path][key]
    assert (
        hashlib.sha256(data).hexdigest()
        == "eda18e442e01cd5e6ead5a9bbda21c87471c8b9e29e62d0c77afb9be33fbc8c2"
    )
