# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bundle resource behavior through the public storage boundaries."""

from dataclasses import replace
from datetime import UTC, datetime
import errno
import json
import os
from pathlib import Path
import tracemalloc
from unittest.mock import Mock

import pytest

from sediment_core import InferenceMessage, ToolCallResponsePart
from sediment_export import derived_bundle as implementation
from sediment_export.jsonl import ExportRow, write_jsonl
from test_derived_bundle_io import _bundle, _tree_bytes
from export_factories import inference_call, message


def _large_repeated_bundle():
    bundle = _bundle()
    prompt = message("user", "x" * (256 * 1024))
    call = bundle.inference_calls[0].model_copy(update={"input_messages": [prompt]})
    rollout = replace(
        bundle.rollouts[0],
        segments=[[replace(bundle.rollouts[0].segments[0][0], new_messages=[prompt])]],
    )
    return replace(bundle, inference_calls=(call,), rollouts=(rollout,) * 48)


def test_bundle_writer_does_not_materialize_member_bytes(tmp_path):
    bundle = _large_repeated_bundle()
    tracemalloc.start()
    try:
        implementation.write_derived_bundle(bundle, tmp_path / "bundle")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


def test_jsonl_writer_consumes_rows_without_retaining_population(tmp_path):
    def rows():
        for index in range(64):
            yield ExportRow(
                "eval" if index % 2 else "train",
                {"text": str(index) + "x" * (256 * 1024)},
            )

    tracemalloc.start()
    try:
        result = write_jsonl(rows(), tmp_path / "rows.jsonl", split_enabled=True)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert sorted(result.written.values()) == [32, 32]
    assert peak < 4 * 1024 * 1024


def test_file_backed_bundle_is_validated_private_and_repeatable(tmp_path):
    bundle = _bundle()
    source = implementation.write_derived_bundle(bundle, tmp_path / "source")
    expected = _tree_bytes(source)
    with implementation.open_derived_bundle(
        source, temporary_parent=tmp_path
    ) as opened:
        assert not isinstance(opened.inference_calls, tuple)
        assert opened.inference_calls[0] == bundle.inference_calls[0]
        assert tuple(opened.rollouts) == bundle.rollouts
        # The validated view owns a snapshot, not mutable external file paths.
        (source / "rollouts.jsonl").write_text("tampered")
        implementation.write_derived_bundle(opened, tmp_path / "copy")
        assert _tree_bytes(tmp_path / "copy") == expected
        sequence = opened.inference_calls
    with pytest.raises(ValueError, match="closed"):
        sequence[0]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["copy", "source"]


def test_streaming_reader_memory_and_materialization(tmp_path):
    bundle = _large_repeated_bundle()
    source = implementation.write_derived_bundle(bundle, tmp_path / "source")
    tracemalloc.start()
    try:
        with implementation.open_derived_bundle(source) as opened:
            assert len(opened.rollouts) == 48
            assert sum(len(row.segments) for row in opened.rollouts) == 48
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024
    assert implementation.read_derived_bundle(source) == bundle


def test_record_and_staging_limits_clean_private_work(tmp_path):
    bundle = _large_repeated_bundle()
    limits = implementation.BundleLimits(max_record_bytes=1024, max_staging_bytes=2048)
    with pytest.raises(implementation.BundleCapacityError):
        implementation.write_derived_bundle(bundle, tmp_path / "refused", limits=limits)
    assert list(tmp_path.iterdir()) == []
    source = implementation.write_derived_bundle(_bundle(), tmp_path / "source")
    with pytest.raises(implementation.BundleCapacityError):
        with implementation.open_derived_bundle(
            source, limits=limits, temporary_parent=tmp_path
        ):
            pytest.fail("oversized input was exposed")
    assert list(tmp_path.iterdir()) == [source]


def _expected_jsonl_bytes(rows: tuple[object, ...]) -> bytes:
    return b"".join(implementation.encode_bundle_record(row) for row in rows)


def test_failed_append_releases_staging_budget(tmp_path):
    call = inference_call(
        "c1",
        org_id="acme",
        session_id="s1",
        user_id="a",
        model_call_id="m1",
        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    with implementation.BundleRecordStore(
        temporary_parent=tmp_path, private=True
    ) as probe:
        probe_rows = probe.records("inference_calls")
        probe_rows.append(call)
        size = probe_rows.encoded_bytes
    limits = implementation.BundleLimits(
        max_record_bytes=10_000_000,
        max_staging_bytes=size * 2,
        max_materialized_bytes=10_000_000,
    )
    with implementation.BundleRecordStore(
        limits=limits, temporary_parent=tmp_path, private=True
    ) as store:
        rows = store.records("inference_calls")
        rows.append(call)
        os.chmod(rows.path, 0)
        with pytest.raises(PermissionError):
            rows.append(call)
        os.chmod(rows.path, 0o600)
        assert rows.path.stat().st_size == size
        rows.append(call)
        rows.seal()
        assert len(rows) == 2
        assert rows.encoded_bytes == size * 2


def test_tool_result_rejects_non_protocol_values():
    call = _bundle().inference_calls[0]
    for result in (("a", "b"), datetime(2026, 1, 1, tzinfo=UTC)):
        bad = call.model_copy(
            update={
                "output_messages": [
                    InferenceMessage(
                        role="tool",
                        parts=[ToolCallResponsePart(id="t1", result=result)],
                    )
                ]
            }
        )
        with pytest.raises(
            implementation.BundleValidationError,
            match="unsupported canonical value type",
        ):
            implementation.encode_bundle_record(bad)
    good = call.model_copy(
        update={
            "output_messages": [
                InferenceMessage(
                    role="tool",
                    parts=[ToolCallResponsePart(id="t1", result=["a", "b"])],
                )
            ]
        }
    )
    encoded = implementation.encode_bundle_record(good)
    assert b"tool_call_response" in encoded


def test_record_store_lifetime_and_exact_encoding(tmp_path):
    bundle = _bundle()
    with implementation.BundleRecordStore(temporary_parent=tmp_path) as store:
        rows = store.records("inference_calls")
        rows.append(bundle.inference_calls[0])
        rows.seal()
        assert tuple(rows) == bundle.inference_calls
        assert rows[0] == bundle.inference_calls[0]
        with pytest.raises(ValueError, match="sealed"):
            rows.append(bundle.inference_calls[0])
        assert rows.path.read_bytes() == _expected_jsonl_bytes(bundle.inference_calls)
    assert list(tmp_path.iterdir()) == []


def test_streamed_bytes_match_lossless_reference_for_exceptional_values(tmp_path):
    bundle = _bundle()
    values = [
        float("nan"),
        float("inf"),
        -float("inf"),
        "\ud800\x00é😀",
        -0.0,
        10**100,
        {"z": ["x", 1], "a": None},
    ]
    with implementation.BundleRecordStore(temporary_parent=tmp_path) as store:
        records = store.records("inference_calls")
        for value in values:
            call = bundle.inference_calls[0].model_copy(
                update={"raw": {"value": value}}
            )
            records.append(call)
        records.seal()
        assert records.path.read_bytes() == _expected_jsonl_bytes(
            tuple(
                bundle.inference_calls[0].model_copy(update={"raw": {"value": value}})
                for value in values
            )
        )


def test_materialization_refuses_before_building_complete_tuples(tmp_path, monkeypatch):
    source = implementation.write_derived_bundle(
        _large_repeated_bundle(), tmp_path / "source"
    )
    limits = implementation.BundleLimits(max_materialized_bytes=1024)
    with pytest.raises(implementation.BundleCapacityError, match="materialization"):
        implementation.read_derived_bundle(source, limits=limits)
    with implementation.open_derived_bundle(source, limits=limits) as bundle:
        assert len(bundle.rollouts) == 48


def test_invalid_empty_segments_container_is_not_silently_repaired(tmp_path):
    bundle = _bundle()
    for segments in ({}, "", None):
        rollout = replace(bundle.rollouts[0], segments=segments)
        with pytest.raises(implementation.BundleValidationError):
            implementation.write_derived_bundle(
                replace(bundle, rollouts=(rollout,)), tmp_path / "invalid"
            )


def test_streaming_semantic_failure_never_exposes_unchecked_records(tmp_path):
    import hashlib
    import json

    source = implementation.write_derived_bundle(_bundle(), tmp_path / "source")
    member = source / "rollouts.jsonl"
    data = member.read_bytes().replace(b"write fibonacci", b"changed content")
    member.write_bytes(data)
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["files"]["rollouts"].update(
        bytes=len(data), sha256=hashlib.sha256(data).hexdigest()
    )
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(implementation.BundleValidationError, match="projection"):
        with implementation.open_derived_bundle(source, temporary_parent=tmp_path):
            pytest.fail("unchecked records escaped the reader")
    assert list(tmp_path.iterdir()) == [source]


def test_validation_keeps_compact_decision_and_outcome_indices(tmp_path):
    from test_derived_bundle_io import _decision, _outcome
    from sediment_derive.inference_call import inference_call_identity
    from sediment_derive.repository_identity import repository_identity_evidence_of

    base = replace(_bundle(), rollouts=())
    # Rows for one call share its decisions, so each distinct decision needs a call.
    calls = tuple(
        base.inference_calls[0].model_copy(
            update={
                "inference_call_id": f"inference-{index}",
                "model_call_id": f"call-{index}",
            }
        )
        for index in range(32)
    )
    bundle = replace(
        base,
        inference_calls=calls,
        inference_call_identities=tuple(inference_call_identity(c) for c in calls),
        repository_identities=(
            *base.repository_identities,
            *(
                repository_identity_evidence_of(
                    _outcome(outcome_id=f"outcome-{index}", run_id=f"run-{index}")
                )
                for index in range(32)
            ),
        ),
    )
    with implementation.BundleRecordStore(temporary_parent=tmp_path) as stage:
        rows = stage.records("attributed_completions")
        for index in range(32):
            rows.append(
                replace(
                    bundle.attributed_completions[0],
                    inference_call_id=calls[index].inference_call_id,
                    file_path=f"file-{index}.py",
                    commit_sha=f"{index + 1:040x}",
                    decisions=[
                        _decision(
                            decision_id=f"decision-{index}",
                            call_ref_id=calls[index].model_call_id,
                            raw={"value": "d" * (256 * 1024)},
                        )
                    ],
                    ci_outcomes=[
                        _outcome(
                            outcome_id=f"outcome-{index}",
                            run_id=f"run-{index}",
                            commit_sha=f"{index + 1:040x}",
                            raw={"value": "c" * (256 * 1024)},
                        )
                    ],
                )
            )
        rows.seal()
        source = implementation.write_derived_bundle(
            replace(bundle, attributed_completions=rows), tmp_path / "source"
        )
    tracemalloc.start()
    try:
        with implementation.open_derived_bundle(source):
            pass
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


def test_private_fact_storage_preserves_surrogate_pair_codepoints(tmp_path):
    bundle = _bundle()
    prompt = message("user", "\ud83d\ude00")
    call = bundle.inference_calls[0].model_copy(update={"input_messages": [prompt]})
    with implementation.BundleRecordStore(
        temporary_parent=tmp_path, private=True
    ) as store:
        records = store.records("inference_calls")
        records.append(call)
        records.seal()
        assert records[0].input_messages[0].parts[0].content == "\ud83d\ude00"
        assert len(records[0].input_messages[0].parts[0].content) == 2


def _session_capacity_bundle(*, prompt_bytes=0, raw_bytes=0):
    bundle = _bundle()
    calls = tuple(
        bundle.inference_calls[0].model_copy(
            update={
                "inference_call_id": f"inference-{index:02}",
                "model_call_id": f"call-{index:02}",
                "input_messages": [message("user", "p" * prompt_bytes)],
                "raw": {"payload": "r" * raw_bytes},
            }
        )
        for index in range(8)
    )
    segments, _, _ = implementation.project_session_turns(calls, [])
    identities = tuple(
        replace(
            bundle.inference_call_identities[0],
            inference_call_id=call.inference_call_id,
            model_call_id=call.model_call_id,
        )
        for call in calls
    )
    return replace(
        bundle,
        attributed_completions=(),
        inference_calls=calls,
        inference_call_identities=identities,
        rollouts=(replace(bundle.rollouts[0], segments=segments),),
    )


def test_offline_session_limit_precedes_complete_history_hydration(
    tmp_path, monkeypatch
):
    bundle = _session_capacity_bundle(prompt_bytes=256 * 1024)
    source = implementation.write_derived_bundle(bundle, tmp_path / "source")
    monkeypatch.setattr(implementation, "INFERENCE_SESSION_BYTES_LIMIT", 1024 * 1024)
    monkeypatch.setattr(
        implementation,
        "project_session_turns",
        lambda *args, **kwargs: pytest.fail("oversized Session reached hydration"),
    )
    with pytest.raises(implementation.BundleCapacityError, match="Session"):
        with implementation.open_derived_bundle(source, temporary_parent=tmp_path):
            pytest.fail("oversized Session was exposed")
    assert list(tmp_path.iterdir()) == [source]


def test_session_validation_limit_counts_content_without_raw(tmp_path, monkeypatch):
    bundle = _session_capacity_bundle(prompt_bytes=128, raw_bytes=256 * 1024)
    source = implementation.write_derived_bundle(bundle, tmp_path / "source")
    monkeypatch.setattr(implementation, "INFERENCE_SESSION_BYTES_LIMIT", 8 * 1024)
    with implementation.open_derived_bundle(
        source, temporary_parent=tmp_path
    ) as result:
        assert len(result.inference_calls) == 8
        assert len(result.rollouts[0].segments) == 8
    assert list(tmp_path.iterdir()) == [source]


def test_training_revalidates_session_limit_before_publication(tmp_path, monkeypatch):
    from sediment_export.bounded_training import project_training_bundle

    bundle = _session_capacity_bundle(prompt_bytes=256 * 1024)
    monkeypatch.setattr(implementation, "INFERENCE_SESSION_BYTES_LIMIT", 1024 * 1024)
    with pytest.raises(implementation.BundleCapacityError, match="Session"):
        with project_training_bundle(
            bundle, objective="sft", temporary_parent=tmp_path
        ):
            pytest.fail("training accepted a bundle above the Session budget")
    assert list(tmp_path.iterdir()) == []


def test_canonical_encoding_does_not_copy_protocol_containers():
    raw = {
        "nested": [{"key": i, "ref": "example", "flag": False} for i in range(25_000)]
    }
    call = _bundle().inference_calls[0].model_copy(update={"raw": raw})
    tracemalloc.start()
    try:
        encoded = implementation.canonical_json_bytes(call)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * len(encoded)


def test_complete_snapshot_and_publication_fit_small_work_budget(tmp_path):
    bundle = _session_capacity_bundle(prompt_bytes=32768, raw_bytes=65536)
    limits = implementation.BundleLimits(max_staging_bytes=32768)
    source = implementation.write_derived_bundle(
        bundle, tmp_path / "source", limits=limits
    )
    assert (
        source / "inference_calls.jsonl"
    ).stat().st_size > 20 * limits.max_staging_bytes
    with implementation.open_derived_bundle(
        source, limits=limits, temporary_parent=tmp_path
    ) as opened:
        assert tuple(opened.inference_calls) == bundle.inference_calls
        assert tuple(opened.rollouts) == bundle.rollouts
        assert opened.inference_calls.path.stat().st_size < limits.max_staging_bytes
        implementation.write_derived_bundle(opened, tmp_path / "copy", limits=limits)
    assert _tree_bytes(source) == _tree_bytes(tmp_path / "copy")
    # Materialization counts original bytes even for a highly compressible snapshot.
    with pytest.raises(implementation.BundleCapacityError, match="materialization"):
        implementation.read_derived_bundle(
            source, limits=replace(limits, max_materialized_bytes=32768)
        )


@pytest.mark.parametrize("damage", ["offset", "truncate", "flip", "missing"])
def test_private_record_damage_fails_closed(tmp_path, damage):
    bundle = _session_capacity_bundle(raw_bytes=32768)
    with implementation.BundleRecordStore(
        private=True, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.extend(bundle.inference_calls)
        records.seal()
        assert records.record_bytes(0) > records.path.stat().st_size
        if damage == "offset":
            records._spans[0] = records._spans[0]._replace(
                offset=records._spans[1].offset
            )
        elif damage == "truncate":
            records.path.write_bytes(b"")
        elif damage == "flip":
            with records.path.open("r+b") as handle:
                handle.write(b"!")
        else:
            records.path.unlink()
        for read in (lambda: records[0], lambda: next(iter(records))):
            with pytest.raises(
                (implementation.BundleValidationError, FileNotFoundError)
            ):
                read()
    assert not list(tmp_path.iterdir())


def test_writer_preflights_reader_quota_including_manifest(tmp_path):
    bundle = _bundle()
    limits = implementation.BundleLimits(max_staging_bytes=1)
    with pytest.raises(
        implementation.BundleCapacityError, match="offline bundle staging"
    ):
        implementation.write_derived_bundle(bundle, tmp_path / "refused", limits=limits)
    assert list(tmp_path.iterdir()) == []
    source = implementation.write_derived_bundle(bundle, tmp_path / "source")
    with implementation.open_derived_bundle(
        source, temporary_parent=tmp_path
    ) as opened:
        exact = opened.inference_calls._owner._bytes
    with pytest.raises(
        implementation.BundleCapacityError, match="offline bundle staging"
    ):
        implementation.write_derived_bundle(
            bundle,
            tmp_path / "refused",
            limits=replace(limits, max_staging_bytes=exact - 1),
        )
    assert list(tmp_path.iterdir()) == [source]


def _fail_append(
    monkeypatch,
    records,
    row,
    *,
    rollback=None,
    close_error=False,
    write="partial",
    failure=None,
):
    original = Path.open
    if failure is None:
        failure = OSError(errno.ENOSPC, "write failed")

    def fail(path, mode, *args, **kwargs):
        if path != records.path:
            return original(path, mode, *args, **kwargs)
        if mode == "r+b" and rollback == "reopen":
            raise OSError(errno.EIO, "reopen failed")
        if mode == "ab" and write == "refuse":
            raise failure
        handle = original(path, mode, *args, **kwargs)
        if mode == "ab":
            real_write = handle.write
            if write == "partial":

                def partial(chunk):
                    real_write(chunk[: len(chunk) // 2])
                    raise failure

                handle.write = partial
            elif write == "interrupt":

                def interrupt(chunk):
                    real_write(chunk[:1])
                    raise failure

                handle.write = interrupt
            elif write != "full":
                raise AssertionError(f"unknown write mode {write!r}")
            if close_error:
                close = handle.close

                def fail_close():
                    close()
                    if write == "full":
                        raise failure
                    raise OSError(errno.EIO, "close failed")

                handle.close = fail_close
        elif mode == "r+b" and rollback == "truncate":
            handle.truncate = Mock(side_effect=OSError(errno.EIO, "truncate failed"))
        elif mode == "r+b" and rollback == "close":
            close = handle.close

            def fail_close():
                close()
                raise OSError(errno.EIO, "rollback close failed")

            handle.close = fail_close
        return handle

    expected = KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else OSError
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", fail)
        with pytest.raises(expected) as error:
            records.append(row)
    assert error.value is failure
    return failure


@pytest.mark.parametrize("private", [False, True])
def test_compressed_append_recovers_after_partial_disk_write(
    tmp_path, monkeypatch, private
):
    call = _session_capacity_bundle(raw_bytes=32768).inference_calls[0]
    with implementation.BundleRecordStore(
        private=private, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.append(call)
        before = records.path.read_bytes()
        size = len(before)
        _fail_append(monkeypatch, records, call)
        assert records.path.read_bytes() == before
        assert records.path.stat().st_size == stage._bytes == size
        records.append(call)
        assert stage._bytes == 2 * size
        assert tuple(records.seal()) == (call, call)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("compress", [False, True])
@pytest.mark.parametrize("rollback", ["truncate", "reopen"])
def test_failed_rollback_disables_shared_stage(
    tmp_path, monkeypatch, compress, rollback
):
    from sediment_export._record_storage import RecordStore, packed_record

    def store():
        return RecordStore(
            limits=implementation.BundleLimits(),
            capacity_error=implementation.BundleCapacityError,
            validation_error=implementation.BundleValidationError,
            temporary_parent=tmp_path,
            compress=compress,
        )

    def rows(stage, name):
        return stage.records(
            name,
            encode=lambda row: row.body["text"].encode(),
            decode=lambda data, _: ExportRow("train", {"text": data.decode()}),
        )

    previous = ExportRow("train", {"text": "previous"})
    data = b"x" * 65536
    pending = ExportRow("train", {"text": data.decode()})
    frame = packed_record(data) if compress else data
    assert (len(frame) < len(data)) == compress
    destination = tmp_path / "rows.jsonl"
    write_jsonl([previous], destination, split_enabled=False)
    published = destination.read_bytes()
    with store() as stage:
        records = rows(stage, "records")
        records.append(previous)
        sibling = rows(stage, "sibling")
        sibling.extend([previous, pending])
        sibling.seal()
        started = iter(sibling)
        assert next(started) == previous
        initial = stage._bytes
        assert initial == 2 * len(b"previous") + len(frame)
        assert sibling.encoded_bytes == len(b"previous") + len(data)
        committed = records._spans.copy()
        finished = iter(sibling)
        assert next(finished) == previous
        assert next(finished) == pending
        failure = _fail_append(
            monkeypatch,
            records,
            pending,
            rollback=rollback,
            close_error=rollback == "reopen",
        )
        assert records.path.stat().st_size == len(b"previous") + len(frame) // 2
        assert records._spans == committed
        assert records._stored == records._bytes == len(b"previous")
        assert stage._bytes == initial + len(frame)
        notes = getattr(failure, "__notes__", [])
        assert any("Discard the stage" in note for note in notes)
        assert all(
            "previous" not in note
            and pending.body["text"] not in note
            and str(records.path) not in note
            for note in notes
        )
        for operation in (
            lambda: records.append(previous),
            records.seal,
            lambda: rows(stage, "new"),
            lambda: sibling[0],
            lambda: next(started),
            lambda: next(finished),
            lambda: records.capture_jsonl(destination, None),
            lambda: write_jsonl(sibling, destination, split_enabled=False),
        ):
            with pytest.raises(ValueError, match="unusable"):
                operation()
        assert destination.read_bytes() == published
    assert stage.closed and stage._bytes == 0
    assert list(tmp_path.iterdir()) == [destination]
    with store() as fresh:
        retry = rows(fresh, "records")
        retry.extend([previous, pending])
        assert tuple(retry.seal()) == (previous, pending)
        write_jsonl(retry, destination, split_enabled=False)
    assert [json.loads(line) for line in destination.read_bytes().splitlines()] == [
        previous.body,
        pending.body,
    ]


def test_rollback_close_failure_after_truncate_allows_retry(tmp_path, monkeypatch):
    call = _session_capacity_bundle(raw_bytes=32768).inference_calls[0]
    with implementation.BundleRecordStore(
        private=True, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.append(call)
        before = records.path.read_bytes()
        size = len(before)
        failure = _fail_append(monkeypatch, records, call, rollback="close")
        notes = getattr(failure, "__notes__", [])
        assert any("rollback handle" in note for note in notes)
        assert all(str(records.path) not in note for note in notes)
        assert not stage._failed
        assert records.path.read_bytes() == before
        assert stage._bytes == size
        records.append(call)
        assert stage._bytes == 2 * size
        assert tuple(records.seal()) == (call, call)
    assert list(tmp_path.iterdir()) == []


def test_append_open_refusal_does_not_reserve(tmp_path, monkeypatch):
    call = _session_capacity_bundle(raw_bytes=4096).inference_calls[0]
    with implementation.BundleRecordStore(
        private=True, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.append(call)
        before = stage._bytes
        _fail_append(
            monkeypatch,
            records,
            call,
            write="refuse",
            failure=OSError(errno.EACCES, "denied"),
        )
        assert stage._bytes == before
        assert not stage._failed
        records.append(call)
        assert stage._bytes == 2 * before
        assert tuple(records.seal()) == (call, call)


def test_close_only_error_after_full_write_rolls_back(tmp_path, monkeypatch):
    call = _session_capacity_bundle(raw_bytes=4096).inference_calls[0]
    close_error = OSError(errno.EIO, "close failed")
    with implementation.BundleRecordStore(
        private=True, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.append(call)
        before = records.path.read_bytes()
        size = len(before)
        failure = _fail_append(
            monkeypatch,
            records,
            call,
            write="full",
            close_error=True,
            failure=close_error,
        )
        assert failure is close_error
        assert getattr(failure, "__notes__", []) == []
        assert records.path.read_bytes() == before
        assert stage._bytes == size
        assert not stage._failed
        records.append(call)
        assert tuple(records.seal()) == (call, call)


def test_keyboard_interrupt_during_write_rolls_back(tmp_path, monkeypatch):
    call = _session_capacity_bundle(raw_bytes=4096).inference_calls[0]
    with implementation.BundleRecordStore(
        private=True, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.append(call)
        before = records.path.read_bytes()
        size = len(before)
        _fail_append(
            monkeypatch,
            records,
            call,
            write="interrupt",
            failure=KeyboardInterrupt(),
        )
        assert records.path.read_bytes() == before
        assert stage._bytes == size
        assert not stage._failed
        records.append(call)
        assert tuple(records.seal()) == (call, call)


def test_silent_short_write_rolls_back_and_retries(tmp_path, monkeypatch):
    call = _session_capacity_bundle(raw_bytes=4096).inference_calls[0]
    with implementation.BundleRecordStore(
        private=True, temporary_parent=tmp_path
    ) as stage:
        records = stage.records("inference_calls")
        records.append(call)
        before = records.path.read_bytes()
        size = len(before)
        with monkeypatch.context() as scoped:
            original = Path.open

            def short(path, mode, *args, **kwargs):
                handle = original(path, mode, *args, **kwargs)
                if path == records.path and mode == "ab":
                    write = handle.write
                    handle.write = lambda chunk: write(chunk[: max(1, len(chunk) // 2)])
                return handle

            scoped.setattr(Path, "open", short)
            with pytest.raises(OSError, match="incomplete private record write"):
                records.append(call)
        assert records.path.read_bytes() == before
        assert stage._bytes == size
        assert not stage._failed
        records.append(call)
        assert tuple(records.seal()) == (call, call)


def test_close_clears_bytes_when_cleanup_raises(tmp_path, monkeypatch):
    from sediment_export._record_storage import RecordStore

    stage = RecordStore(
        limits=implementation.BundleLimits(),
        capacity_error=implementation.BundleCapacityError,
        validation_error=implementation.BundleValidationError,
        temporary_parent=tmp_path,
    )
    records = stage.records(
        "rows",
        encode=lambda row: row,
        decode=lambda data, _: data,
    )
    records.append(b"kept")
    assert stage._bytes > 0
    assert stage._lock is not None
    monkeypatch.setattr(
        stage._temporary,
        "cleanup",
        Mock(side_effect=OSError(errno.EIO, "cleanup failed")),
    )
    with pytest.raises(OSError, match="cleanup failed"):
        stage.close()
    assert stage.closed
    assert stage._bytes == 0
    assert stage._lock is None
