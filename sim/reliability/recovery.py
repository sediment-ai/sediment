# SPDX-License-Identifier: AGPL-3.0-or-later
"""Single-file publication faults and logical recovery with a pinned cutoff."""

import errno
import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import timedelta
from unittest.mock import patch

from sediment_core import FactStore
from sediment_derive.mirror import MirrorManager
from sediment_export import dpo
from sediment_export._record_storage import RecordStore
from sediment_export.bounded_training import project_training_bundle
from sediment_export.derived_bundle import DerivationScope, build_derived_bundle_context
from sediment_export.jsonl import write_jsonl
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from scripts.release_rehearsal import scratch_database
from sim.capacity_capture import ORG
from sim.capacity_storage import fingerprint, native
from sim.capacity_workload import CANARY, START, proposal

from .cluster import require
from .faults import intent, interrupt_query, lookup


def publish(book):
    out = book.root / "pairs.jsonl"
    stage = book.root / "scratch"
    stage.mkdir(mode=0o700, exist_ok=True)
    with (
        build_derived_bundle_context(
            book.store,
            MirrorManager(str(book.root / "mirrors")),
            ORG,
            scope=DerivationScope(since=START, until=START + timedelta(days=1)),
            temporary_parent=stage,
        ) as bundle,
        project_training_bundle(
            bundle, objective="dpo", temporary_parent=stage
        ) as projected,
    ):
        require(len(projected.rows) == 1, "missing DPO pair")
        result = write_jsonl(projected.rows, out, split_enabled=False)
        require(result.written == {str(out): 1}, "publication count")
    raw = out.read_bytes()
    require(len(raw.splitlines()) == 1 and CANARY.encode() not in raw, "unsafe JSONL")
    row = json.loads(raw)
    require(
        row["metadata"]["org_id"] == ORG
        and row["prompt"]
        and row["tools"] == []
        and proposal(1).strip() in row["chosen"][0]["content"]
        and proposal(0).strip() in row["rejected"][0]["content"],
        "wrong DPO evidence",
    )
    return raw


def export_interrupt(book, engine, cluster, r, args):
    """Disconnect selection and inject staging, validation and publication errors. Retry identical bytes."""
    control = publish(book)
    r["sha256"] = hashlib.sha256(control).hexdigest()
    out = book.root / "pairs.jsonl"

    injected = OSError(errno.ENOSPC, "injected")

    def full(*_):
        raise injected

    original = os.replace

    def fail_replace(src, dest):
        if dest == out:
            full()
        original(src, dest)

    reserve = RecordStore._reserve

    def fail_stage(store, size):
        if store.directory.parent == book.root / "scratch" and store._bytes > 0:
            full()
        reserve(store, size)

    for name, hook in [
        (
            "selection",
            interrupt_query(
                engine,
                "from inference_calls",
                lambda c: c.connection.driver_connection.close(),
            ),
        ),
        ("staging", patch.object(RecordStore, "_reserve", fail_stage)),
        ("validation", patch.object(dpo, "validate_training_representation", full)),
        ("publication", patch.object(os, "replace", fail_replace)),
    ]:
        inode = out.stat().st_ino
        try:
            with hook:
                publish(book)
        except DBAPIError:
            require(name == "selection", "unexpected disconnect")
        except OSError as exc:
            require(name != "selection" and exc is injected, "unexpected IO")
        else:
            raise ValueError("export interruption missed")
        require(
            out.stat().st_ino == inode and out.read_bytes() == control,
            "replaced output",
        )
        require(
            not list(book.root.glob("pairs.jsonl*.tmp"))
            and not list((book.root / "scratch").iterdir()),
            "scratch leaked",
        )
        start = time.monotonic()
        require(publish(book) == control, "retry drift")
        r[name] = {"retry_s": time.monotonic() - start}


def backup_restore(book, engine, cluster, r, args):
    """Export snapshot before concurrent commit. Restore prefix exactly and ingest into clean target."""
    from sediment_api.main import app

    url = engine.url.render_as_string(hide_password=False)
    archive = book.root / "backup.dump"
    before = intent(book, 1010)
    book.submit(before)
    prefix = copy(book)
    prefix.calls = book.calls.copy()
    prefix.receipts = book.receipts.copy()
    prefix.digest = book.digest.copy()
    control = publish(book)
    digest = fingerprint(engine)
    start = time.monotonic()
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as c:
        snap = c.exec_driver_sql("select pg_export_snapshot()").scalar()
        boundary = time.monotonic()
        # Hold an unrelated table until pg_dump has acquired its snapshot
        # and is waiting for this lock. Capture does not touch CI outcomes.
        with ThreadPoolExecutor(1) as pool, engine.begin() as lock:
            lock.exec_driver_sql("lock table ci_outcomes in access exclusive mode")
            task = pool.submit(
                native,
                url,
                cluster.bin / "pg_dump",
                "--no-password",
                "--lock-wait-timeout=15000",
                "--snapshot",
                snap,
                "-Fc",
                "-f",
                archive,
            )
            while time.monotonic() - boundary < 10:
                if task.done():
                    task.result()
                    break
                lock.exec_driver_sql("select pg_stat_clear_snapshot()")
                if lock.exec_driver_sql("""select count(*) from pg_stat_activity
                    where datname=current_database() and application_name='pg_dump'
                    and wait_event_type='Lock' and pg_backend_pid()=any(pg_blocking_pids(pid))""").scalar():
                    break
                time.sleep(0.02)
            else:
                raise TimeoutError
            require(not task.done(), "missed dump overlap")
            during = intent(book, 1011)
            book.submit(during)
            r["during_ack_s"] = time.monotonic() - boundary
        task.result()
    r["dump_s"] = time.monotonic() - start
    after = intent(book, 1012)
    book.submit(after)
    r.update(rpo_s=time.monotonic() - boundary, archive_bytes=archive.stat().st_size)
    book.check(engine)
    start = time.monotonic()
    with scratch_database(cluster.url) as target:
        r["restore_s"] = native(
            target,
            cluster.bin / "pg_restore",
            "--no-password",
            "-e",
            "-d",
            make_url(target).database,
            archive,
        )
        restored = create_engine(target)
        try:
            prefix.store = FactStore(restored)
            require(fingerprint(restored) == digest, "restore fingerprint")
            r["prefix"] = prefix.check(restored)
            lookup(prefix, during, False)
            lookup(prefix, after, False)
            with restored.connect() as conn:
                recovered = set(
                    conn.exec_driver_sql(
                        "select inference_call_id from inference_calls"
                    ).scalars()
                )
            missing = set(book.calls) - book.absent - recovered
            require(
                missing == {during[0].inference_call_id, after[0].inference_call_id},
                "wrong cutoff",
            )
            r["missing_acknowledged"] = len(missing)
            require(publish(prefix) == control, "restore artifact")
            with patch.object(app.state, "fact_store", prefix.store):
                prefix.replay_natural_key(before)
                resumed = intent(prefix, 1013)
                prefix.submit(resumed)
                lookup(prefix, resumed, True)
                r["rto_s"] = time.monotonic() - start
                r["resumed"] = prefix.check(restored)
        finally:
            restored.dispose()
