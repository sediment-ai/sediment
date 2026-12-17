# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cold APFS clones, warm repeats and v5 publication on private PostgreSQL 17."""

import argparse
import ctypes
import hashlib
import json
import platform
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from itertools import islice
from pathlib import Path

from sediment_core import FactStore
from sediment_core.evidence import EvidenceReadError, EvidenceReference
from sediment_core.postgres_migrations import upgrade_database
from sediment_derive.mirror import MirrorManager
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import (
    DerivationScope,
    build_derived_bundle_context,
    canonical_json_bytes,
    open_derived_bundle,
    write_derived_bundle,
)
from sqlalchemy import create_engine

from .capacity_capture import ORG
from .capacity_storage import FIELDS, training_fixture
from .capacity_workload import START
from .inference_storage import LAYOUTS, configure, fixture
from .report_capacity import reports
from .storage_scope import adapt, unrelated


def disk_bytes(pid):
    # Darwin sys/resource.h rusage_info_v2: UUID followed by 18 uint64s.
    usage = (ctypes.c_uint64 * 20)()
    if ctypes.CDLL(None, use_errno=True).proc_pid_rusage(pid, 2, ctypes.byref(usage)):
        raise OSError(ctypes.get_errno(), "backend disk counter unavailable")
    return usage[18]


@contextmanager
def server(root, source=None):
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
                f"-k {tmp} -c listen_addresses='' -c timezone=UTC -c autovacuum=off -c max_parallel_workers_per_gather=0",
                "start",
            ],
            check=True,
        )
        try:
            url = f"postgresql+psycopg://postgres@localhost/postgres?host={tmp}"
            engine = create_engine(
                url, hide_parameters=True, pool_size=1, max_overflow=0, pool_timeout=2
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


def read(store, root, target, context_sid, path):
    sid = target.session_id
    key = target.inference_call_id
    if path == "metadata":
        return store.read_training_sessions(
            ORG, since=START, until=START + timedelta(days=1), users=None
        )
    if path in ("input", "output"):
        return store.read_evidence_parts(ORG, sid, [EvidenceReference(key, path, 0, 0)])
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


def probe(engine, layout, root, target, context_sid, path, compressed):
    with engine.connect() as conn:
        pid = conn.exec_driver_sql("select pg_backend_pid()").scalar_one()
    counts = Counter()
    adapt(engine, layout, counts, compressed)
    store = FactStore(engine)
    results = {}
    for state in ("cold", "warm"):
        before = stats(engine)
        counts.clear()
        start = disk_bytes(pid)
        clock = time.perf_counter()
        response = read(store, root, target, context_sid, path)
        elapsed = time.perf_counter() - clock
        physical = disk_bytes(pid) - start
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
        results[state] = dict(
            seconds=elapsed,
            blocks=blocks,
            physical=physical,
            requested=requested,
            disk_per_requested=physical / requested if requested else None,
            decoded_per_requested=counts["decompressed"] / requested
            if requested
            else None,
            counters=dict(counts),
            sha256=hashlib.sha256(data).hexdigest(),
            result_bytes=result_size,
            disk_per_result=physical / result_size,
            decoded_per_result=counts["decompressed"] / result_size,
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


def measure(layout, large):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        with server(root) as (engine, _):
            configure(engine, layout)
            store = FactStore(engine)
            calls = list(islice(fixture("large"), 100) if large else fixture("smoke"))
            for call in calls:
                if not store.store_inference_call(call):
                    raise ValueError("duplicate fixture")
            training_fixture(store, calls[0], root, 1)
            unrelated(engine, store, layout)
            target = calls[49 if large else 9]
            sid = calls[-1].session_id
            compressed = {}
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                conn.exec_driver_sql("vacuum analyze")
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
            with server(root, root / "seed") as (engine, _):
                result[path] = probe(
                    engine, layout, root, target, sid, path, compressed
                )
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--large", action="store_true")
    args = parser.parse_args()
    if platform.system() != "Darwin":
        parser.error("requires macOS and APFS")
    results = {}
    for layout in LAYOUTS:
        results[layout] = measure(layout, args.large)
        for path, states in results[layout].items():
            if any(
                states["cold"][key] != results["pglz"][path]["cold"][key]
                for key in ("sha256", "requested")
            ):
                raise ValueError(f"{layout} {path} mismatch")
    args.output.write_text(
        json.dumps(
            dict(
                revision=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip(),
                large=args.large,
                layouts=results,
            ),
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
