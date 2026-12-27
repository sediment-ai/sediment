# SPDX-License-Identifier: AGPL-3.0-or-later
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import psutil
from sediment_cli import delivery
from sediment_core import EditObservation

from sim.capacity import operations
from sim.capacity_capture import ORG
from sim.capacity_metrics import DeliveryClock, Latency
from sim.capacity_storage import decisions, sizes
from sim.capacity_workload import payloads

from .cluster import require
from .ledger import check_receipt


def sample(engine, lsn):
    with engine.connect() as c:
        sql = c.exec_driver_sql
        rows = sql("""select s.relname,n_live_tup,n_dead_tup,autovacuum_count,vacuum_count,age(relfrozenxid)
        from pg_stat_user_tables s join pg_class on oid=relid
        where s.relname in ('sessions','inference_calls','inference_call_aliases','developer_decisions','edit_observations')""")
        tables = {
            r[0]: dict(
                zip(
                    ("live", "dead", "autovacuum", "vacuum", "frozen_xid_age"),
                    r[1:],
                    strict=True,
                )
            )
            for r in rows
        }
        active, blocked, age, xmin = (
            sql("""select count(*), count(*) filter(where cardinality(pg_blocking_pids(pid))>0),
        max(extract(epoch from now()-xact_start)) filter(where backend_xmin is not null),max(age(backend_xmin))
        from pg_stat_activity where datname=current_database()""").one()
        )
        wal, db = sql(
            "select pg_wal_lsn_diff(pg_current_wal_insert_lsn(),%s),pg_database_size(current_database())",
            (lsn,),
        ).one()
    return dict(
        tables=tables,
        connections=active,
        blocked=blocked,
        snapshot_s=float(age or 0),
        xmin_age=xmin,
        wal=int(wal),
        database=db,
        rss=psutil.Process().memory_info().rss,
        **sizes(engine),
    )


def developer(book, f, s):
    d = next(decisions(f, 1)).model_copy(
        update=dict(
            decision_id=f"d{s}",
            call_ref_kind="model_call",
            call_ref_id=f.model_call_id,
            captured_at=f.observed_at,
            occurred_at=f.observed_at,
        )
    )
    e = EditObservation(
        org_id=ORG,
        session_id=f.session_id,
        user_id=f.user_id,
        agent_harness=d.agent_harness,
        file_path=d.file_path,
        observation_id=f"e{s}",
        call_ref_kind="model_call",
        call_ref_id=f.model_call_id,
        operation="replace",
        applied_text="x",
        observed_file_text="x",
        captured_at=f.observed_at,
        occurred_at=f.observed_at,
    )
    book.choices.append(d)
    book.edits.append(e)
    require(
        book.store.store_decisions([d]) == [True]
        and book.store.store_edit_observation(e),
        "developer write",
    )


def sustained(book, engine, cluster, r, args):
    """All four probes overlap delivery, one DPO pair, no backlog or evidence gaps."""
    with engine.connect() as c:
        lsn = c.exec_driver_sql("select pg_current_wal_insert_lsn()").scalar()
    samples = r["samples"] = {"before": sample(engine, lsn)}
    times = defaultdict(Latency)
    overlap = Counter()
    clock = DeliveryClock()
    queue = book.root / "bursts"
    period = args.period
    count = 0
    start = time.perf_counter()
    r.update(
        period_s=period,
        refused=0,
        peak_pending=0,
        initial_calls=48,
        calls_per_cycle=args.calls,
        duplicate_burst=4,
        tool_bytes=512,
    )
    with (
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as held,
        ThreadPoolExecutor(2) as pool,
    ):
        baseline = held.exec_driver_sql("select count(*) from inference_calls").scalar()
        while count * period < args.duration:
            if args.profile != "smoke" and time.perf_counter() - start >= args.duration:
                break
            s = 4 + count
            batch = [
                book.prepare(s, t, p)
                for t, p in enumerate(
                    payloads(s, 48 if not count else args.calls, size=512)
                )
            ]
            barrier = threading.Barrier(5)
            probe = pool.submit(
                operations, book.store, book.first, 10, book.root, barrier, clock
            )
            barrier.wait(30)
            for i, item in enumerate(batch):
                tick = time.perf_counter()
                with clock.delivery():
                    book.submit(item)
                times["accepted"].add(time.perf_counter() - tick)
                if not i:
                    developer(book, item[0], s)
            probes = probe.result()
            require(
                set(probes) == {"single", "session", "report", "export"},
                "missing probe",
            )
            for name, metrics in probes.items():
                if metrics["status"] != "ok":
                    r["refused"] += 1
                    raise ValueError("probe refused")
                if name == "export":
                    require(
                        metrics.get("training_rows") == 1
                        and metrics.get("calls") == 10,
                        "DPO mismatch",
                    )
                times[name].add(metrics["seconds"])
                overlap[name] += metrics["overlap_s"]
            if not count:
                session = book.store.read_session_inference_calls(
                    ORG, batch[0][0].session_id
                )
                require(
                    session == [f.model_copy(update={"raw": {}}) for f, _ in batch],
                    "large Session mismatch",
                )
            for _, req in batch[:4]:
                require(
                    delivery.enqueue(req, queue).status == "queued", "burst refused"
                )
            r["peak_pending"] = max(
                r["peak_pending"], delivery.status(queue)["pending"]
            )
            tick = time.perf_counter()
            summary = delivery.replay(queue)
            require(
                summary["acknowledged"] == summary["attempted"] == 4, "burst receipts"
            )
            state = delivery.status(queue)
            require(
                state["active_bytes"] == 0
                and state["receipts"].get("gateway_duplicate")
                == min(delivery.MAX_RECEIPTS, 4 * (count + 1)),
                "burst recovery",
            )
            book.receipts["gateway_duplicate"] += 4
            times["drain"].add(time.perf_counter() - tick)
            for item in batch[:4]:
                check_receipt(queue, item, False)
            count += 1
            if count % 30 == 0:
                samples[str(count)] = sample(engine, lsn)
            time.sleep(
                max(
                    0,
                    min(args.duration, count * period) - (time.perf_counter() - start),
                )
            )
        require(
            held.exec_driver_sql("select count(*) from inference_calls").scalar()
            == baseline,
            "snapshot drift",
        )
        samples["held"] = sample(engine, lsn)
    elapsed = time.perf_counter() - start
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.exec_driver_sql(
            "vacuum analyze sessions, inference_calls, inference_call_aliases, developer_decisions, edit_observations"
        )
    samples["released"] = sample(engine, lsn)
    n = times["accepted"].summary()["count"]
    r.update(
        elapsed_s=elapsed,
        cycles=count,
        offered=n + 4 * count,
        successful=n,
        duplicates=4 * count,
        offered_per_s=(n + 4 * count) / elapsed,
        stored_per_s=n / elapsed,
        overlap_s=overlap,
        latency_s={k: v.summary() for k, v in times.items()},
        pending=state["pending"],
    )
    require(len(overlap) == 4 and min(overlap.values()) > 0, "missing overlap")
