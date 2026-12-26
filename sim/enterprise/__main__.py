# SPDX-License-Identifier: AGPL-3.0-or-later
import argparse
import json
import os
import random
import shutil
import subprocess
import time
from collections import defaultdict
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from threading import Event
from unittest.mock import patch

import psutil
from sediment_core import FactStore, ToolCallPart
from sqlalchemy import create_engine

from sim.capacity_metrics import plan as capacity_plan
from sim.capacity_capture import ORG, expected
from sim.capacity_workload import payloads
from sim.reliability.cluster import private_cluster, require, workspace
from sim.reliability.ledger import Ledger, reconcile
from . import backlog, arrivals, distribution, schedule, summarize, validate
from .outage import Outage
from .runtime import server, snapshot, transport, worker_stats
from .sender import deliver, isolated_sender

GIB = 1024**3


def plan(a):
    n = a.rate * a.duration
    historical = a.weeks * a.weekly * a.turns
    unit = max(a.bytes_per_call, 16384 + a.size * a.turns)
    retained = (
        capacity_plan(
            SimpleNamespace(
                history=0,
                ci_history=0,
                developers=a.weekly,
                sessions=a.weeks,
                calls=a.turns,
                size=a.size,
                workers=1,
            )
        )
        if historical
        else {}
    )
    # Size the entire selected week independently of the retained DB.
    # Allow one uncompressed destination and a second copy for working files.
    weekly_bytes = (
        (a.weekly * a.turns if historical else 10) * unit * 2
        if a.mode == "mixed"
        else 0
    )
    attempts = sum(1 for _ in arrivals(a))
    return dict(
        version=2,
        planned_attempts=attempts,
        weekly_copy_bytes=weekly_bytes,
        history_plan=retained,
        manifest=vars(a),
        calls=n,
        scheduled=attempts,
        disk_bytes=512 * 1024**2
        + n * unit * (6 if a.recovery else 4)
        + 2 * weekly_bytes
        + max(historical * unit * 4, retained.get("disk_bytes", 0))
        + a.metadata * 8192,
        memory_bytes=GIB
        + (getattr(a, "workers", 1) - 1) * 160 * 1024**2
        + retained.get("memory_bytes", 0)
        + historical * 500
        + attempts * 3000
        + (
            0
            if a.mode not in ("reads", "mixed")
            else (1 + a.duration * 1000 // a.read_ms) * 2048
        )
        + min(a.sessions, n) * unit * 2
        + min(a.writers, a.inflight) * unit * 8,
        reserve=2 * GIB,
    )


def preflight(a, r, free, available):
    require(
        r["disk_bytes"] <= a.disk_gib * GIB <= free - r["reserve"], "disk preflight"
    )
    require(
        r["memory_bytes"] <= a.memory_gib * GIB <= available - GIB, "memory preflight"
    )


def prepare(a, book, file, r):
    rng = random.Random(a.seed)
    streams = {}
    sizes = defaultdict(list)
    records = []
    users = set()
    for i in range(r["calls"]):
        lane = int(a.sessions * rng.random() ** 1.6)
        if lane not in streams:
            s = i + 10
            length = rng.randint(max(1, a.turns // 2), a.turns)
            streams[lane] = (
                s,
                enumerate(
                    payloads(
                        s,
                        length,
                        a.seed,
                        developers=a.engineers,
                        size=a.size,
                        per_developer=a.daily,
                    )
                ),
                length,
            )
        s, stream, length = streams[lane]
        t, p = next(stream)
        if t + 1 == length:
            del streams[lane]
        fact, request = book.prepare(s, t, p)
        users.add(fact.user_id)
        key = fact.inference_call_id
        book.calls.pop(key)
        records.append((file.tell(), len(request.body), key, s, t))
        file.write(request.body)
        sizes["http"].append(len(request.body))
        for field in ("input_messages", "output_messages", "raw"):
            sizes[field].append(
                len(fact.model_dump_json(include={field}).encode()) - len(field) - 5
            )
    file.flush()
    r["bytes"] = {k: distribution(v) for k, v in sizes.items()}
    r["owners_generated"] = len(users)
    r["sessions_used"] = len({e[3] for e in records})
    r["sha256"] = book.digest.hexdigest()
    return records


def verify(book, engine, events, records, body, a, replayed=()):
    saved = {i for _, i, _, _, _, reason in events if reason == "gateway_stored"}
    require(
        all(i in saved for _, i, _, _, _, v in events if v == "gateway_duplicate"),
        "orphan duplicate",
    )
    saved.update(replayed)
    owners = set()
    for start in range(0, len(records), 32):
        wanted = {}
        for i in range(start, min(start + 32, len(records))):
            if i in saved:
                _, _, key, s, t = records[i]
                f = expected(json.loads(body(i))["payload"], s, t)
                wanted[key] = f
                owners.add((f.session_id, f.user_id))
        if wanted:
            reconcile(
                wanted,
                book.store.read_inference_calls(ORG, inference_call_ids=set(wanted)),
            )
            aliases = []
            for key, fact in wanted.items():
                keys = {
                    ("tool_call", part.id)
                    for m in fact.output_messages
                    for part in m.parts
                    if isinstance(part, ToolCallPart)
                }
                if fact.model_call_id:
                    keys.add(("model_call", fact.model_call_id))
                aliases.extend((key, j, *ref) for j, ref in enumerate(sorted(keys)))
            with engine.connect() as conn:
                actual = conn.exec_driver_sql(
                    "select inference_call_id,ordinal,alias_kind,call_ref_id from inference_call_aliases where org_id=%s and inference_call_id=any(%s)",
                    (ORG, list(wanted)),
                )
                require(sorted(actual) == sorted(aliases), "alias mismatch")
    require(
        not book.store.read_inference_calls(ORG, inference_call_ids={book.hidden}),
        "hidden Fact exposed",
    )
    with engine.connect() as c:
        require(
            c.exec_driver_sql("select count(*) from inference_calls").scalar()
            == len(saved)
            + len(book.calls)
            + a.metadata
            + max(0, a.weeks * a.weekly * a.turns - 10),
            "unknown storage",
        )
        require(
            owners.issubset(
                set(c.exec_driver_sql("select session_id,user_id from sessions"))
            ),
            "owner",
        )
    return len(saved)


def check_spool(root, size, r):
    used = 0
    for p in root.rglob("*"):
        try:
            if not p.is_symlink() and p.is_file():
                used += p.stat().st_size
        except FileNotFoundError:
            continue
    copies = 5 if r["manifest"]["recovery"] else 3
    remaining = copies * size + 2 * r["weekly_copy_bytes"]
    require(
        used + remaining <= r["limits"]["tree_bytes"]
        and remaining <= shutil.disk_usage(root).free - r["reserve"],
        "spool preflight",
    )


def run(a, r, remote=False):
    with ExitStack() as stack:
        root = stack.enter_context(workspace())
        r.update(
            free=shutil.disk_usage(root).free,
            available=psutil.virtual_memory().available,
        )
        preflight(a, r, r["free"], r["available"])
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(
                ("PG", "SEDIMENT_", "GIT_", "UVICORN_", "PYTHONPATH")
            )
        }
        stack.enter_context(
            patch.dict(
                os.environ,
                dict(env, HOME=str(root), TZ="UTC", GIT_CONFIG_NOSYSTEM="1"),
                clear=True,
            )
        )
        if remote:
            from .remote import connect, observe, telemetry

            cluster = api = None
            url, monitor_url = connect(a, r)
        else:
            cluster = stack.enter_context(
                private_cluster(
                    root,
                    a.duration + a.setup,
                    r,
                    tree_bytes=a.disk_gib * GIB,
                    rss_bytes=a.memory_gib * GIB,
                )
            )
            api = stack.enter_context(server(root, cluster.url, a))
            url = monitor_url = cluster.url
        engine = create_engine(
            url,
            **({"pool_size": 5, "max_overflow": 0} if remote else {}),
            pool_pre_ping=a.interrupt,
            connect_args={"application_name": "controls"},
        )
        observer = create_engine(
            monitor_url,
            **({"pool_size": 2, "max_overflow": 0} if remote else {}),
            pool_pre_ping=a.interrupt,
            connect_args={"application_name": "monitor"},
        )
        stack.callback(observer.dispose)
        stack.callback(engine.dispose)
        book = Ledger(FactStore(engine), root)
        book.seed()
        r["seed_check"] = book.check(engine)
        from .reads import controls

        read = controls(a, book, r)
        stream = None
        records = None
        if hasattr(a, "cohort"):
            require(a.isolated, "cohort requires isolated sender")
        else:
            file = stack.enter_context((root / "requests").open("w+b"))
            records = prepare(a, book, file, r)
            check_spool(root, file.tell(), r)

            def body(i):
                offset, length, *_ = records[i]
                return os.pread(file.fileno(), length, offset)

        destination = (
            stack.enter_context(transport())
            if a.mode == "transport"
            else os.environ["SEDIMENT_INGEST_URL"]
        )

        sender_env = dict(os.environ, SEDIMENT_INGEST_URL=destination)

        outage = Outage(book, cluster)

        def send(i):
            return deliver(a, sender_env, body(i), records[i][2], i, outage)

        driver = None
        if a.isolated:
            channel, driver = stack.enter_context(
                isolated_sender(a, root / "requests", records, destination)
            )

        with engine.connect() as c:
            lsn = c.exec_driver_sql("select pg_current_wal_insert_lsn()").scalar()
            r["settings"] = dict(
                c.exec_driver_sql("""select name,setting from pg_settings where name in
            ('max_connections','fsync','synchronous_commit','autovacuum','default_toast_compression',
             'shared_buffers','max_wal_size','checkpoint_timeout','temp_file_limit','statement_timeout')""").all()
            )
            r["postgres"] = c.exec_driver_sql("show server_version").scalar()
            r["schema"] = c.exec_driver_sql(
                "select version_num from alembic_version"
            ).scalar()
        pg = None if remote else psutil.Process(cluster.process.pid)

        def snap():
            with outage.lock:
                current = psutil.Process(cluster.process.pid) if a.interrupt else pg
                sample = snapshot(observer, lsn, api, current, driver)
                if remote:
                    observe(root, r, sample)
                    if hasattr(a, "cohort"):
                        require(
                            sample["database"] + sample["wal"] <= 384 * GIB,
                            "database envelope",
                        )
                return sample

        r["idle"] = snap()
        time.sleep(1)
        held = stack.enter_context(
            engine.connect().execution_options(isolation_level="REPEATABLE READ")
        )
        if a.held:
            held.exec_driver_sql("select count(*) from sessions")
        r["before"] = snap()
        stop = Event()
        intervals = []
        if remote:
            baseline = telemetry()
            require(len(baseline["processes"]) == a.workers, "missing API workers")
        (root / "measuring").touch()
        epoch = time.monotonic() + 0.05

        def monitor():
            # Use absolute sample deadlines and keep a distinct boundary
            # snapshot even if an in-progress export outlives the arrivals.
            for j in range(1, 21):
                deadline = epoch + j * a.duration / 20
                if stop.wait(max(0, deadline - time.monotonic())):
                    return
                if a.kill_worker and j == 6:
                    (root / "armed").touch()
                sample = snap()
                at = time.monotonic() - epoch
                if j == 20:
                    r["window_end"] = sample
                    r["window_end_s"] = at
                else:
                    r.setdefault("samples", []).append((at, sample))

        # Keep expensive reads on the main thread so the watchdog can
        # interrupt an in-progress export. Cancel queued sends on unwind.
        with ThreadPoolExecutor(3) as pool:
            if a.interrupt:
                held.close()
                fault = pool.submit(outage.interrupt, epoch, a.duration / 3)
            watcher = pool.submit(monitor)
            if a.isolated:
                channel.send(epoch)
                load = pool.submit(channel.recv)
            else:
                load = pool.submit(schedule, a, send, epoch, stop)

            def cancel_failed(future):
                if future.exception() is not None:
                    stop.set()
                    if future is watcher and a.isolated and not load.done():
                        driver.kill()

            watcher.add_done_callback(cancel_failed)
            load.add_done_callback(cancel_failed)
            try:
                read(stop, intervals, epoch)
                if watcher.done():
                    watcher.result()
                if hasattr(a, "cohort"):
                    from .day import Stream, COHORTS

                    digest, peak, depth = load.result()
                    stream = Stream(root, book, COHORTS[a.cohort], completed=digest)
                    stack.callback(stream.db.close)
                    events = stream
                elif a.isolated:
                    (events, peak, depth), r["scheduler_lag_ms"] = load.result()
                else:
                    events, peak, depth = load.result()
                watcher.result()
            finally:
                stop.set()
                if a.isolated and not load.done() and driver.is_running():
                    driver.kill()
            if a.interrupt:
                r["outage"] = fault.result()
            if a.kill_worker:
                r["outage"] = {}
            if a.interrupt or a.kill_worker:
                r["outage"].update(outage.drain(events, epoch))
        (root / "measuring").unlink()
        r["measurement_s"] = time.monotonic() - epoch
        time.sleep(1.1)
        r["after"] = snap()
        held.close()
        verification_start = time.monotonic()
        if stream:
            r.update(stream.summarize())
        else:
            r["backlog"] = list(backlog(events, a.duration))
            r.update(summarize(events, a.duration))
        r.update(peak_active=peak, peak_queue=depth)
        overlap_distribution = stream.distribution if stream else distribution
        for label in sorted({e[0] for e in intervals}):
            spans = [(s, t) for k, s, t in intervals if k == label]
            ends = [end for _, end in spans]

            def overlaps(start, end, ends=ends, spans=spans):
                # One serial reader. Find the first span ending after start.
                i = bisect_right(ends, start)
                return i < len(spans) and spans[i][0] < end

            r[label] = dict(
                ms=distribution((t - s) * 1000 for s, t in spans),
                overlapping_ack_ms=overlap_distribution(
                    (t - d) * 1000
                    for d, _, _, s, t, v in events
                    if s is not None
                    and v == "gateway_stored"
                    and overlaps(s, min(t, a.duration))
                    and s < a.duration
                ),
            )
        rows = None
        if remote:
            final = telemetry(offsets=baseline["offsets"])
            rows = final["workers"]
            require(
                rows.keys()
                == baseline["processes"].keys()
                == final["processes"].keys(),
                "worker changed",
            )
        else:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
                c.exec_driver_sql("vacuum analyze sessions")
        r["vacuum"] = snap()
        worker_stats(root, r, rows)
        r["dispatched"] = sum(e[3] is not None for e in events)
        r["transport_failures"] = r["outcomes"].get("transport_failure", 0)
        r["refused"] = sum(
            v
            for k, v in r["outcomes"].items()
            if k
            not in {
                "gateway_stored",
                "gateway_duplicate",
                "transport_failure",
                "drop",
                "prepared",
                "transported",
            }
        )
        previous = None
        r["overlapping_retries"] = 0
        for _, index, retry, start, end, _ in events:
            if start is None:
                continue
            if not retry:
                previous = (index, start, end)
            elif previous and previous[0] == index:
                _, left, right = previous
                r["overlapping_retries"] += int(start < right and left < end)
        r["verified"] = (
            stream.verify()
            if stream
            else verify(book, engine, events, records, body, a, outage.pending)
        )
        r["verification_s"] = time.monotonic() - verification_start
        if remote:
            snap()
        if a.interrupt:
            r["outage"]["post_read_stored"] = sum(
                s is not None and s > r["outage"]["read_s"] and v == "gateway_stored"
                for _, _, _, s, _, v in events
            )
            require(r["outage"]["post_read_stored"] > 0, "no restored traffic")
        if a.recovery:
            from sim.capacity_storage import backup

            engine.dispose()
            start = time.monotonic()
            cluster.stop(crash=True)
            cluster.start()
            require(
                book.store.read_inference_calls(
                    ORG, inference_call_ids={book.first.inference_call_id}
                )
                == [book.first],
                "restart read",
            )
            r["restart_read_s"] = time.monotonic() - start
            idx = next(i for _, i, _, _, _, v in events if v == "gateway_stored")
            require(send(idx) == "gateway_duplicate", "restart duplicate")
            r["restart_duplicate_s"] = time.monotonic() - start
            r["reverified"] = verify(book, engine, events, records, body, a)
            r["backup"] = backup(cluster.url, cluster.url, engine, root)
        r.pop("status", None)
        r["status"] = (
            "INCONCLUSIVE"
            if a.mode in ("driver", "transport")
            else "PASS"
            if validate(r)
            else "FAIL"
        )


def parser():
    p = argparse.ArgumentParser()
    for name, value in dict(
        workers=1,
        pool_size=5,
        overflow=5,
        rate=5,
        duration=3,
        writers=4,
        inflight=16,
        queue=64,
        seed=539,
        sessions=6,
        turns=50,
        size=2048,
        engineers=5000,
        daily=10,
        weeks=0,
        weekly=100,
        metadata=0,
        read_ms=500,
        export_ms=5000,
        disk_gib=2,
        memory_gib=2,
        bytes_per_call=100000,
        setup=120,
    ).items():
        p.add_argument("--" + name.replace("_", "-"), type=int, default=value)
    p.add_argument(
        "--mode",
        choices=["transport", "capture", "driver", "reads", "mixed"],
        default="capture",
    )
    p.add_argument("--kill-worker", action="store_true")
    p.add_argument("--isolated", action="store_true")
    p.add_argument("--interrupt", action="store_true")
    p.add_argument("--recovery", action="store_true")
    p.add_argument("--held", action="store_true")
    p.add_argument("--retry", type=float, default=0.0)
    p.add_argument("--execute", action="store_true")
    p.add_argument("--output")
    p.add_argument("--private-generator", action="store_true")
    return p


def main():
    p = parser()
    a = p.parse_args()
    remote = vars(a).pop("private_generator")
    path = vars(a).pop("output")
    execute = vars(a).pop("execute")
    if path and (Path(path).exists() or Path(path).is_symlink()):
        p.error("choose a new output file")
    if any(
        v < int(k not in ("weeks", "metadata", "overflow"))
        for k, v in vars(a).items()
        if type(v) is int
    ) or not (
        1 <= a.workers <= 8
        and 2 * a.workers * (a.pool_size + a.overflow) <= 80
        and (
            not a.kill_worker
            or (
                a.workers >= 2
                and not a.interrupt
                and not a.isolated
                and not a.recovery
                and not a.retry
                and a.mode in ("capture", "mixed")
                and 6 <= a.duration <= 60
            )
        )
        and 0 <= a.retry <= 1
        and a.rate * a.duration <= 500000
        and (
            not a.interrupt
            or (
                a.mode == "capture"
                and not a.held
                and not a.recovery
                and not a.retry
                and 5 <= a.duration <= 60
                and a.rate <= 100
            )
        )
        and not (a.isolated and a.interrupt)
        and a.writers <= 64
        and a.inflight <= 128
        and a.queue <= 4096
        and a.turns <= 100
        and a.size <= 20480
        and (not a.weeks or a.turns >= 10)
        and not (a.recovery and a.mode in ("driver", "transport"))
    ):
        p.error("invalid workload")
    r = plan(a)
    if remote:
        r["environment"] = "private-rds"
    r["status"] = "UNTESTED"
    execute_run(a, r, remote, path, execute)


def execute_run(a, r, remote, path, execute):
    if execute:
        from .aws.revision import revision

        r["revision"] = (
            revision()
            if remote
            else subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip()
        )
        try:
            run(a, r, remote)
        except (Exception, KeyboardInterrupt) as exc:
            r.update(
                status="INCONCLUSIVE"
                if r.get("limit_exceeded")
                or r.get("monitor_failed")
                or "preflight" in str(exc)
                else "FAIL",
                error=type(exc).__name__,
            )
            if path:
                with Path(path).open("x") as file:
                    print(json.dumps(r, sort_keys=True), file=file)
            raise
    data = json.dumps(r, sort_keys=True)
    if path:
        with Path(path).open("x") as file:
            print(data, file=file)
    else:
        print(data)


if __name__ == "__main__":
    main()
