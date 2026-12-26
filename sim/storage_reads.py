# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cold APFS clones, warm repeats and v5 publication on private PostgreSQL 17."""

import argparse
import ctypes
import hashlib
import json
import platform
import random
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from itertools import islice
from pathlib import Path
from threading import Event

from sediment_core import FactStore, InferenceMessage
from sediment_core.evidence import (
    EvidencePartSource,
    EvidenceReadError,
    EvidenceReference,
    project_evidence_read,
)
from sediment_core.postgres_migrations import upgrade_database
from sediment_core.postgres_schema import inference_calls
from sediment_derive.mirror import MirrorManager
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import (
    DerivationScope,
    build_derived_bundle_context,
    canonical_json_bytes,
    open_derived_bundle,
    write_derived_bundle,
)
from sqlalchemy import Select, event, select
from sqlalchemy.sql.elements import ColumnClause, TableValuedColumn, TextClause
from sqlalchemy.sql.functions import FunctionElement

from .capacity_capture import ORG
from .capacity_storage import create_engine, FIELDS, training_fixture
from .capacity_workload import START
from .inference_storage import (
    LAYOUTS,
    configure,
    fixture,
    install_writer,
    latency,
    supports_lz4,
)
from .packing import STREAMS, drain, setup
from .report_capacity import reports
from .storage_scope import adapt, unrelated


def disk_bytes(pid):
    # Darwin sys/resource.h rusage_info_v2: UUID followed by 18 uint64s.
    usage = (ctypes.c_uint64 * 20)()
    if ctypes.CDLL(None, use_errno=True).proc_pid_rusage(pid, 2, ctypes.byref(usage)):
        raise OSError(ctypes.get_errno(), "backend disk counter unavailable")
    return usage[18]


@contextmanager
def server(root, source=None, *, keep_wal=False):
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        data = Path(tmp) / "pg"
        if source is None:
            subprocess.run(
                [
                    "initdb",
                    "-D",
                    data,
                    "--locale=C",
                    "-E",
                    "UTF8",
                    "-U",
                    "postgres",
                    "--auth-local=trust",
                    "--auth-host=reject",
                ],
                check=True,
                stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
            )
        else:
            subprocess.run(["/bin/cp", "-cR", source, data], check=True)
        ctl = ["pg_ctl", "-D", data, "-s", "-w"]
        subprocess.run(
            [
                *ctl,
                "-l",
                Path(tmp) / "log",
                "-o",
                f"-k {tmp} -c listen_addresses='' -c timezone=UTC -c autovacuum=off -c max_parallel_workers_per_gather=0"
                + (" -c wal_keep_size=256MB" if keep_wal else ""),
                "start",
            ],
            check=True,
        )
        try:
            url = f"postgresql+psycopg://postgres@localhost/postgres?host={tmp}"
            engine = create_engine(
                url, hide_parameters=True, pool_size=2, max_overflow=0, pool_timeout=2
            )
            try:
                with engine.connect() as conn:
                    if not data.samefile(
                        conn.exec_driver_sql("show data_directory").scalar_one()
                    ):
                        raise ValueError("wrong cluster")
                if source is None:
                    upgrade_database(url)
                yield engine, data
            finally:
                engine.dispose()
        finally:
            subprocess.run([*ctl, "stop"], check=True)
        if source is None:
            data.rename(root / "seed")


def artifact_hashes(dest):
    result = {}
    for path in sorted(dest.iterdir()):
        with path.open("rb") as stream:
            result[path.name] = dict(
                bytes=path.stat().st_size,
                sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
            )
    return result


def training(bundle, root):
    results = {}
    for objective in ("dpo", "sft"):
        with project_training_bundle(
            bundle, objective=objective, temporary_parent=root
        ) as projection:
            sha = hashlib.sha256()
            for row in projection.rows:
                sha.update(canonical_json_bytes([row.split, row.body]) + b"\n")
            if not len(projection.rows):
                raise ValueError("empty projection")
            results[objective] = dict(
                rows=len(projection.rows),
                sha256=sha.hexdigest(),
                skips=projection.skipped,
            )
    return results


def publish(store, root):
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp)
        with build_derived_bundle_context(
            store,
            MirrorManager(str(root / "mirrors")),
            ORG,
            scope=DerivationScope(since=START, until=START + timedelta(days=1)),
            temporary_parent=stage,
        ) as bundle:
            online = training(bundle, stage)
            dest = write_derived_bundle(bundle, stage / "published")
        files = artifact_hashes(dest)
        with open_derived_bundle(dest, temporary_parent=stage) as reopened:
            if training(reopened, stage) != online:
                raise ValueError("offline projection mismatch")
        return dict(files=files, training=online)


def scan(store, sid):
    digest = hashlib.sha256()
    parts = 0
    streamed = 0
    with (
        store.read_snapshot() as snapshot,
        snapshot.stream_context_source(ORG, sid) as (metadata, items),
    ):
        digest.update(canonical_json_bytes(metadata))
        for session, item in items:
            if session != sid:
                raise ValueError("wrong session")
            encoded = canonical_json_bytes(item) + b"\n"
            digest.update(encoded)
            streamed += len(encoded)
            parts += 1
    if not parts:
        raise ValueError("empty context")
    return dict(parts=parts, streamed=streamed, sha256=digest.hexdigest())


def read_side(store, sid, key, side):
    """Fetch one whole message column, then select its first part.

    PostgreSQL extracts a selected part from native JSON. It can't look inside
    a compressed frame, so every layout uses this path to stay comparable.
    """
    c = inference_calls.c
    reference = EvidenceReference(key, side, 0, 0)
    sources = {}
    with store.read_snapshot() as snapshot:
        visible = snapshot.read_evidence_inventory(ORG, sid).calls
        if any(call.inference_call_id == key for call in visible):
            row = (
                snapshot._connection.execute(
                    select(
                        c.inference_call_id, c.observed_at, c[f"{side}_messages"]
                    ).where(
                        c.org_id == ORG, c.session_id == sid, c.inference_call_id == key
                    )
                )
                .mappings()
                .one()
            )
            messages = row[f"{side}_messages"]
            message = InferenceMessage.model_validate(messages[0]) if messages else None
            sources[reference] = (
                EvidencePartSource(
                    row["observed_at"],
                    message.role,
                    message.finish_reason,
                    message.parts[0],
                )
                if message and message.parts
                else None
            )
        return project_evidence_read(
            sid, snapshot.quarantine_revision(ORG), [reference], sources
        )


def read(store, root, target, context_sid, path):
    sid = target.session_id
    key = target.inference_call_id
    if path == "metadata":
        return store.read_training_sessions(
            ORG, since=START, until=START + timedelta(days=1), users=None
        )
    if path in ("input", "output"):
        return read_side(store, sid, key, path)
    if path == "full":
        return store.read_inference_calls(ORG, inference_call_ids={key})
    if path == "session":
        return store.read_session_inference_calls(ORG, sid)
    if path == "context":
        return scan(store, context_sid)
    if path == "refusal":
        try:
            scan(store, sid)
        except EvidenceReadError as exc:
            if exc.detail["reason"] == "evidence_source_limit":
                return exc.detail
            raise
        raise ValueError("expected large context refusal")
    if path == "model":
        return reports(store, root)["model"]()
    if path == "publish":
        return publish(store, root)
    raise ValueError("unknown probe")


def stats(engine):
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        sql = conn.exec_driver_sql
        sql("select pg_stat_force_next_flush()")
        return dict(
            sql("""select coalesce(sum(heap_blks_read),0)::bigint heap,
            coalesce(sum(idx_blks_read),0)::bigint indexes,
            coalesce(sum(toast_blks_read+coalesce(tidx_blks_read,0)),0)::bigint toast,
            coalesce(sum(toast_blks_hit+coalesce(tidx_blks_hit,0)),0)::bigint toast_hits
            from pg_statio_user_tables where relname in ('inference_calls','bodies')""")
            .mappings()
            .one()
        )


def relation_files(conn):
    return dict(
        conn.exec_driver_sql("""
        with heaps as (select oid, reltoastrelid from pg_class
            where oid in ('inference_calls'::regclass,to_regclass('bodies'))),
        files as (select oid,'heap' kind from heaps union all
            select reltoastrelid,'toast' from heaps)
        select pg_relation_filenode(oid),kind from files
        union all select pg_relation_filenode(indexrelid),kind||'_index'
        from pg_index join files on indrelid=files.oid
    """).all()
    )


def measured_io(log, offset, pid, files):
    counters = Counter()
    with log.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            if not line.startswith(f"sed524 {pid} ".encode()):
                continue
            _, _, kind, *values = line.split()
            if kind == b"decode":
                counters["native_bytes"] += int(values[0])
                counters["native_calls"] += 1
            elif kind == b"io":
                number, size = map(int, values)
                counters[files.get(number, "other")] += size
            else:
                raise ValueError("unknown measurement")
    return dict(counters)


def check_metadata_projection(conn, cursor, sql, params, context, many):
    """Allow only inspectable metadata queries and direct length preflights."""
    if sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY":
        return
    stmt = context.compiled.statement if context.compiled else None
    error = "unexpected payload projection"
    if not isinstance(stmt, Select):
        raise ValueError(error)
    # libpq cannot identify the origin of computed columns. Inspect the
    # compiled tree too, including scalar subqueries, aliases and WHERE.
    pending = [stmt]
    while pending:
        node = pending.pop()
        if isinstance(node, FunctionElement):
            args = list(node.clauses)
            if (
                node.name == "count"
                and len(args) == 1
                and isinstance(args[0], ColumnClause)
                and args[0].is_literal
                and args[0].name == "*"
            ):
                continue
            if (
                node.name == "octet_length"
                and len(args) == 1
                and any(args[0] is inference_calls.c[f] for f in FIELDS)
            ):
                continue
        if isinstance(node, (TextClause, TableValuedColumn)):
            raise ValueError(error)
        if isinstance(node, ColumnClause):
            if node.is_literal and node.name == "1":
                continue
            if (
                node.table is None
                or node.name in (*FIELDS, "body")
                or any(node.shares_lineage(inference_calls.c[f]) for f in FIELDS)
            ):
                raise ValueError(error)
        pending.extend(node.get_children())


def check_native_trace(layout, path, state, counts, trace):
    """Reconcile full-field fetches plus the pinned PG 17.12 startup control."""
    expected_calls = expected_bytes = 0
    if layout in ("pglz", "lz4"):
        expected_calls = counts.get("compressed_fields", 0)
        expected_bytes = counts.get("decompressed", 0)
        if path in ("input", "full", "session", "publish") and not (
            expected_calls and expected_bytes
        ):
            raise ValueError("missing compressed control")
    # Calibrated on the three layouts without native payload compression.
    # Requalify the control on a server or query change. Never infer it
    # from the trace under test, which could have dropped events.
    if state == "cold":
        startup = (4, 8754) if path in ("model", "publish") else (2, 4896)
        expected_calls += startup[0]
        expected_bytes += startup[1]
    calls = trace.get("native_calls", 0)
    size = trace.get("native_bytes", 0)
    if (
        type(calls) is not int
        or type(size) is not int
        or (calls, size) != (expected_calls, expected_bytes)
    ):
        raise ValueError("native decoder mismatch")


def probe(engine, layout, root, target, context_sid, path, compressed, log, files):
    with engine.connect() as conn:
        pid = conn.exec_driver_sql("select pg_backend_pid()").scalar_one()
    observed = Counter()
    adapt(engine, layout, observed, compressed)
    store = FactStore(engine)
    results = {}
    for state in ("cold", "warm"):
        before = stats(engine)
        observed.clear()
        guard = path in ("metadata", "refusal")
        if guard:
            event.listen(engine, "before_cursor_execute", check_metadata_projection)
        offset = log.stat().st_size
        start = disk_bytes(pid)
        clock = time.perf_counter()
        try:
            response = read(store, root, target, context_sid, path)
            elapsed = time.perf_counter() - clock
            physical = disk_bytes(pid) - start
        finally:
            if guard:
                event.remove(engine, "before_cursor_execute", check_metadata_projection)
        counts = observed.copy()
        trace = measured_io(log, offset, pid, files)
        check_native_trace(layout, path, state, counts, trace)
        relation = sum(
            trace.get(k, 0) for k in ("heap", "heap_index", "toast", "toast_index")
        )
        if state == "cold" and not relation:
            raise ValueError("missing relation counters: use instrumented PostgreSQL")
        if relation + trace.get("other", 0) > physical:
            raise ValueError("inconsistent disk counters")
        after = stats(engine)
        blocks = {k: after[k] - v for k, v in before.items()}
        requested = sum(counts[f] for f in FIELDS)
        if state == "cold" and physical <= 0:
            raise ValueError("no cold disk reads observed")
        if path == "metadata" and len(response) not in (10, 50):
            raise ValueError("unexpected summary population")
        if path in ("metadata", "refusal"):
            if counts["records"] or blocks["toast"] or blocks["toast_hits"]:
                raise ValueError("unexpected payload hydration")
        elif not requested:
            raise ValueError("unobserved content")
        with engine.connect() as conn:
            if pid != conn.exec_driver_sql("select pg_backend_pid()").scalar_one():
                raise ValueError("backend changed")
        data = canonical_json_bytes(response)
        result_size = len(data)
        if path == "context":
            result_size = response["streamed"]
        if path == "publish":
            result_size = sum(f["bytes"] for f in response["files"].values())
        expanded = trace.get("native_bytes", 0) + (
            counts["decompressed"] if layout not in ("pglz", "lz4") else 0
        )
        results[state] = dict(
            trace=trace,
            relation_bytes=relation,
            relation_per_requested=relation / requested if requested else None,
            expanded=expanded,
            seconds=elapsed,
            blocks=blocks,
            physical=physical,
            requested=requested,
            disk_per_requested=physical / requested if requested else None,
            decoded_per_requested=expanded / requested if requested else None,
            counters=dict(counts),
            sha256=hashlib.sha256(data).hexdigest(),
            result_bytes=result_size,
            disk_per_result=physical / result_size,
            decoded_per_result=expanded / result_size,
        )
        if path in ("context", "publish", "refusal"):
            results[state]["detail"] = response
        del response, data
    if (
        results["warm"]["sha256"] != results["cold"]["sha256"]
        or results["warm"]["counters"] != results["cold"]["counters"]
    ):
        raise ValueError("warm read mismatch")
    return results


def contention(engine, layout, calls, root):
    """Replay a fixed random sequence alone and during committed tool calls."""
    first = calls[0]
    targets = random.Random(535).choices(
        [c for c in calls if c.session_id == first.session_id and c.output_messages],
        k=128,
    )
    store = FactStore(engine)
    if layout not in STREAMS:
        install_writer(engine, layout)
    adapt(engine, layout, Counter())
    stop = Event()
    ready = Event()
    commits = []

    def write():
        i = 0
        while not stop.is_set():
            fact = first.model_copy(
                update={
                    "inference_call_id": f"write-{i}",
                    "model_call_id": f"write-{i}",
                    "session_id": f"writer-{i // 50}",
                }
            )
            if not store.store_inference_call(fact):
                raise ValueError("lost insert")
            commits.append(time.perf_counter())
            ready.set()
            i += 1
        return i

    def batch():
        samples = []
        digest = hashlib.sha256()
        for target in targets:
            start = time.perf_counter()
            item = read(store, root, target, None, "output")
            samples.append(time.perf_counter() - start)
            digest.update(canonical_json_bytes(item))
        return samples, digest.hexdigest()

    idle, expected = batch()
    samples = []
    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(write)
        try:
            writer.add_done_callback(lambda _: ready.set())
            if not ready.wait(timeout=10):
                raise ValueError("writer failed to start")
            if writer.done():
                writer.result()
            start = time.perf_counter()
            while len(samples) < 256 or time.perf_counter() - start < 10:
                times, actual = batch()
                if actual != expected or writer.done():
                    raise ValueError("overlap read mismatch")
                samples.extend(times)
            end = time.perf_counter()
        finally:
            stop.set()
        writer.result()
        writes = sum(start <= t <= end for t in commits)
        elapsed = end - start
    if writes < 2:
        raise ValueError("no concurrent commits")
    return dict(
        idle=latency(idle),
        busy=latency(samples),
        reads=len(samples),
        writes=writes,
        seconds=elapsed,
        sha256=expected,
    )


def measure(layout, large):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        with server(root) as (engine, _):
            if layout == "lz4" and not supports_lz4(engine):
                return None
            if layout in STREAMS:
                setup(engine)
            else:
                configure(engine, layout)
            store = FactStore(engine)
            calls = list(islice(fixture("large"), 100) if large else fixture("smoke"))
            for call in calls:
                if not store.store_inference_call(call):
                    raise ValueError("duplicate fixture")
            training_fixture(store, calls[0], root, 1)
            if layout in STREAMS:
                drain(engine, layout)
            unrelated(engine, store, layout)
            target = calls[49 if large else 9]
            sid = calls[-1].session_id
            compressed = {}
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                conn.exec_driver_sql("vacuum analyze")
                files = relation_files(conn)
                if layout in ("pglz", "lz4"):
                    fields = ",".join(f"pg_column_compression({f})" for f in FIELDS)
                    for key, *flags in conn.exec_driver_sql(
                        f"select inference_call_id,{fields} from inference_calls where model_call_id is not null"
                    ):
                        compressed[key] = dict(zip(FIELDS, flags, strict=True))
        result = {}
        paths = [
            "metadata",
            "output",
            "input",
            "full",
            "session",
            "context",
            "model",
            "publish",
        ]
        if large:
            paths.append("refusal")
        for path in paths:
            with server(root, root / "seed") as (engine, data):
                result[path] = probe(
                    engine,
                    layout,
                    root,
                    target,
                    sid,
                    path,
                    compressed,
                    data.parent / "log",
                    files,
                )
        with server(root, root / "seed") as (engine, _):
            overlap = contention(engine, layout, calls, root)
        return result, overlap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--large", action="store_true")
    parser.add_argument("--rotation", type=int, choices=range(len(LAYOUTS)), default=0)
    parser.add_argument("--packing", action="store_true")
    args = parser.parse_args()
    if platform.system() != "Darwin":
        parser.error("requires macOS and APFS")
    results = {}
    stress = {}
    layouts = ("G", "F", "H", "pglz") if args.packing else LAYOUTS
    order = layouts[args.rotation :] + layouts[: args.rotation]
    for layout in order:
        run = measure(layout, args.large)
        if run is None:
            continue
        results[layout], stress[layout] = run
        print(layout, flush=True)
    for layout, paths in results.items():
        for path, states in paths.items():
            if any(
                states["cold"][key] != results["pglz"][path]["cold"][key]
                for key in ("sha256", "requested")
            ):
                raise ValueError(f"{layout} {path} mismatch")
        if stress[layout]["sha256"] != stress["pglz"]["sha256"]:
            raise ValueError("contention mismatch")
    args.output.write_text(
        json.dumps(
            dict(
                revision=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip(),
                large=args.large,
                layouts=results,
                order=list(results),
                contention=stress,
            ),
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
