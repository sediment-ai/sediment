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
from sediment_core.postgres_schema import inference_calls
from sediment_core.store import OperationalReportLimitExceeded
from sediment_export.derived_bundle import canonical_json_bytes
from sqlalchemy import Select, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import visitors

from sim.capacity_storage import create_engine, training_fixture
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
from sim.storage_reads import check_native_trace, probe, publish, read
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
                == "9b60a2d23f00ce178250872a2e7d10fc1363d9f1cab56dc732ae5405302cf537"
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


@pytest.mark.parametrize("path", ["metadata", "refusal"])
@pytest.mark.parametrize("expression", ["normal", "coalesce", "scalar", "row", "json"])
def test_metadata_probe(postgres_engine, tmp_path, monkeypatch, path, expression):
    # Exercise the real cohort and refusal SQL. Only OS-level counters need
    # stand-ins on stock PostgreSQL and non-Darwin CI hosts.
    calls = list(fixture("smoke"))[:10]
    store = FactStore(postgres_engine)
    for call in calls:
        assert store.store_inference_call(call)
    monkeypatch.setattr("sediment_core.evidence.CONTEXT_SCAN_SOURCE_BYTES_LIMIT", 1)
    disk = iter([0, 8192, 8192, 16384])
    monkeypatch.setattr("sim.storage_reads.disk_bytes", lambda pid: next(disk))
    traces = iter(
        [{"heap": 8192, "native_calls": 2, "native_bytes": 4896}, {"heap": 8192}]
    )
    monkeypatch.setattr("sim.storage_reads.measured_io", lambda *args: next(traces))
    log = tmp_path / "log"
    log.touch()
    injected = 0
    if expression != "normal":
        c = inference_calls.c
        extra = {
            "coalesce": func.coalesce(c.output_messages, ""),
            "scalar": select(c.output_messages)
            .correlate(inference_calls)
            .scalar_subquery(),
            "row": inference_calls.table_valued(),
            "json": func.to_json(inference_calls.table_valued()),
        }[expression]

        def add_extra(element):
            nonlocal injected
            if (
                isinstance(element, Select)
                and inference_calls in element.get_final_froms()
            ):
                injected += 1
                return element.add_columns(extra.label("unused"))
            return None

        @event.listens_for(postgres_engine, "before_execute", retval=True)
        def inject(conn, stmt, multi, params, opts):
            if isinstance(stmt, Select):
                stmt = visitors.replacement_traverse(stmt, {}, add_extra)
            return stmt, multi, params

    args = (
        postgres_engine,
        "pglz",
        tmp_path,
        calls[-1],
        calls[-1].session_id,
        path,
        {},
        log,
        {},
    )
    if expression != "normal":
        with pytest.raises(ValueError, match="unexpected payload projection"):
            probe(*args)
        assert injected > 0
        return
    for result in probe(*args).values():
        assert result["counters"] == {"queries": 3 if path == "metadata" else 2}


@pytest.mark.parametrize("calls", [None, 1, 3, 4])
def test_probe_decoder_events(postgres_engine, tmp_path, monkeypatch, calls):
    target = list(fixture("smoke"))[9]
    assert FactStore(postgres_engine).store_inference_call(target)
    with postgres_engine.connect() as conn:
        codec, size = conn.exec_driver_sql(
            "select pg_column_compression(input_messages), octet_length(input_messages::text) from inference_calls"
        ).one()
    assert codec in ("pglz", "lz4")
    flags = {target.inference_call_id: {"input_messages": codec}}
    disk = iter([0, 8192, 8192, 8192])
    monkeypatch.setattr("sim.storage_reads.disk_bytes", lambda pid: next(disk))
    cold = {"heap": 8192}
    if calls is not None:
        cold.update(native_bytes=size + 4896, native_calls=calls)
    traces = iter([cold, {"native_bytes": size, "native_calls": 1}])
    monkeypatch.setattr("sim.storage_reads.measured_io", lambda *args: next(traces))
    log = tmp_path / "log"
    log.touch()
    args = (postgres_engine, codec, tmp_path, target, None, "input", flags, log, {})
    if calls == 3:
        for result in probe(*args).values():
            assert result["counters"]["compressed_fields"] == 1
    else:
        with pytest.raises(ValueError, match="native decoder mismatch"):
            probe(*args)


@pytest.mark.parametrize("layout", ["pglz", "lz4"])
def test_native_controls(layout):
    counts = {"decompressed": 123, "compressed_fields": 2}
    for state, calls, size in (("cold", 4, 5019), ("warm", 2, 123)):
        trace = {"native_bytes": size, "native_calls": calls}
        check_native_trace(layout, "full", state, counts, trace)
        for wrong in (0, 1, calls - 1, calls + 1, float(calls)):
            with pytest.raises(ValueError, match="native decoder mismatch"):
                check_native_trace(
                    layout, "full", state, counts, dict(trace, native_calls=wrong)
                )
        for wrong in (size - 1, size + 1):
            with pytest.raises(ValueError, match="native decoder mismatch"):
                check_native_trace(
                    layout, "full", state, counts, dict(trace, native_bytes=wrong)
                )
    with pytest.raises(ValueError, match="missing compressed control"):
        check_native_trace(layout, "input", "warm", {}, {})


def test_decoder_startup_control():
    trace = {"native_calls": 4, "native_bytes": 8754}
    check_native_trace("whole", "publish", "cold", {"decompressed": 999}, trace)
    with pytest.raises(ValueError, match="native decoder mismatch"):
        check_native_trace("whole", "publish", "cold", {}, dict(trace, native_calls=1))
    with pytest.raises(ValueError, match="native decoder mismatch"):
        check_native_trace("whole", "publish", "warm", {}, trace)


ROOT = Path(__file__).parents[1]
ARCHIVES = ROOT / "inference-storage"
# Pin observations that cannot be recomputed from the returned data, including
# raw backend counters. Regenerate only after reviewing a new qualification.
OBSERVATIONS = {
    "large": "d58b3d6767e66677a7d6283036245e43042630833257c32af9b02e759c723489",
    "smoke": "e6b7b20d510611bba4e34ca6a41abc4453226a9c78c1b36dd3776a9349a93c77",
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
    for field in (*FIELDS, "records", "queries"):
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


def validate_decoders(profile, layout, name, state, result, control):
    # Pin field multiplicities separately from both current observations.
    # Publication fetches each compressed input twice and each raw once.
    fields = size = 0
    if layout in ("pglz", "lz4"):
        inputs = 48 if profile == "large" else 8
        fields = {
            "input": 1,
            "full": 2,
            "session": inputs,
            "publish": 2 * inputs + (50 if profile == "large" else 10),
            "context": 49 if profile == "large" else (8 if layout == "lz4" else 0),
        }.get(name, 0)
        size = control["counters"].get("decompressed", 0)
        assert result["counters"].get("decompressed", 0) == size
    assert result["counters"].get("compressed_fields", 0) == fields
    if state == "cold":
        long_startup = name in ("model", "publish")
        fields += 4 if long_startup else 2
        size += 8754 if long_startup else 4896
    assert result["trace"].get("native_calls", 0) == fields
    assert result["trace"].get("native_bytes", 0) == size


def validate_trials(profile, trials):
    prior = json.loads((ROOT / "export-staging.json").read_bytes())["capacity"][
        profile
    ]["final"]["export"]["replay"]
    # Independent pre-audit semantic control. Ignore its old timing and I/O model.
    control = json.loads(
        gzip.decompress((ARCHIVES / f"reads-{profile}.json.gz").read_bytes())
    )[0]["layouts"]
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
                for state, result in pair.items():
                    validate_result(
                        result, layout, name, control["pglz"][name]["cold"], prior
                    )
                    validate_decoders(
                        profile,
                        layout,
                        name,
                        state,
                        result,
                        control[layout][name][state],
                    )


@pytest.mark.parametrize("profile", ["smoke", "large"])
def test_recorded_read_trials(profile):
    data = gzip.decompress((ARCHIVES / f"audit-reads-{profile}.json.gz").read_bytes())
    validate_trials(profile, json.loads(data))
    assert hashlib.sha256(data).hexdigest() == OBSERVATIONS[profile]


@pytest.mark.parametrize(
    "mutation", ["path", "physical", "ratio", "sft", "queries", "decoder"]
)
def test_reject_modified_observations(mutation):
    trials = json.loads(
        gzip.decompress((ARCHIVES / "audit-reads-smoke.json.gz").read_bytes())
    )
    validate_trials("smoke", trials)
    for trial in trials:
        for layout, paths in trial["layouts"].items():
            if mutation == "path":
                del paths["context"]
            elif mutation == "physical":
                paths["output"]["cold"]["physical"] = 1
            elif mutation == "queries":
                for result in paths["metadata"].values():
                    result["counters"]["queries"] += 3
            elif mutation == "decoder":
                if layout not in ("pglz", "lz4"):
                    continue
                for pair in paths.values():
                    for result in pair.values():
                        result["trace"].pop("native_calls", None)
                        result["trace"].pop("native_bytes", None)
                        result["expanded"] = 0
                        result["decoded_per_requested"] = (
                            0 if result["requested"] else None
                        )
                        result["decoded_per_result"] = 0
            elif mutation == "ratio":
                paths["output"]["cold"]["disk_per_requested"] = 1
            else:
                paths["publish"]["cold"]["detail"]["training"]["sft"]["sha256"] = (
                    "0" * 64
                )
    with pytest.raises(AssertionError):
        validate_trials("smoke", trials)


@pytest.mark.parametrize("profile", ["smoke", "large"])
def test_reject_collapsed_decoder_counts(profile):
    trials = json.loads(
        gzip.decompress((ARCHIVES / f"audit-reads-{profile}.json.gz").read_bytes())
    )
    validate_trials(profile, trials)
    changed = 0
    for trial in trials:
        for layout in ("pglz", "lz4"):
            for pair in trial["layouts"][layout].values():
                for result in pair.values():
                    trace = result["trace"]
                    if trace.get("native_calls", 0) > 1:
                        trace["native_calls"] = 1
                        changed += 1
    assert changed == (115 if profile == "smoke" else 130)
    with pytest.raises(AssertionError):
        validate_trials(profile, trials)


def test_reject_matching_but_wrong_field_and_decoder_counts():
    trials = json.loads(
        gzip.decompress((ARCHIVES / "audit-reads-large.json.gz").read_bytes())
    )
    validate_trials("large", trials)
    for result in trials[0]["layouts"]["lz4"]["publish"].values():
        result["counters"]["compressed_fields"] -= 1
        result["trace"]["native_calls"] -= 1
    with pytest.raises(AssertionError):
        validate_trials("large", trials)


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
