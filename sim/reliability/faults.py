# SPDX-License-Identifier: AGPL-3.0-or-later
"""Inject at observable transport, connection and admission boundaries."""

import asyncio
import errno
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sediment_cli import delivery
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from sim.capacity_capture import ORG
from sim.capacity_workload import CANARY, payloads

from .cluster import require
from .ledger import check_receipt


def intent(book, n):
    # Keep injected failures outside even the longest load population.
    n += 10000
    return book.prepare(n, 0, next(payloads(n, 1)))


def lookup(book, item, present):
    f = item[0]
    require(
        book.store.read_inference_calls(ORG, inference_call_ids={f.inference_call_id})
        == ([f] if present else []),
        "unexpected commit state",
    )


@contextmanager
def interrupt_query(engine, needle, interrupt):
    hit = threading.Event()
    completed = threading.Event()

    def after(conn, cursor, statement, *_):
        if not hit.is_set() and needle in statement.lower():
            hit.set()
            interrupt(conn)
            completed.set()

    event.listen(engine, "after_cursor_execute", after)
    try:
        yield
    finally:
        event.remove(engine, "after_cursor_execute", after)
        require(completed.is_set(), "fault missed or failed")


@contextmanager
def unavailable(r, key):
    """Observe error envelopes without returning driver messages or request data."""
    get = http.client.HTTPConnection.getresponse

    observed = []

    def inspect(conn):
        response = get(conn)
        observed.append((response.status, response.read(4097)))
        return response

    with patch.object(http.client.HTTPConnection, "getresponse", inspect):
        yield
    # The sender catches ValueError while reading responses, so assertions
    # inside getresponse could accidentally become a passing retry.
    require(len(observed) == 1, "expected one HTTP refusal")
    status, data = observed[0]
    r[key] = status
    require(
        status == 503
        and len(data) <= 4096
        and CANARY.encode() not in data
        and os.environ["SEDIMENT_GATEWAY_INGEST_TOKEN"].encode() not in data,
        "unsafe or unexpected database refusal",
    )
    require(
        json.loads(data)
        == {
            "detail": {
                "code": "database_unavailable",
                "message": "PostgreSQL fact store unavailable",
            }
        },
        "database refusal envelope",
    )


def no_partial_write(engine, item):
    f = item[0]
    with engine.connect() as c:
        require(
            not c.exec_driver_sql(
                """
        select exists(select from sessions where session_id=%s)
        or exists(select from inference_calls where inference_call_id=%s)
        or exists(select from inference_call_aliases where inference_call_id=%s)
        """,
                (f.session_id, f.inference_call_id, f.inference_call_id),
            ).scalar_one(),
            "partial transaction",
        )


def database_restart(book, engine, cluster, r, args):
    """Rollback interrupted insert, reject offline work, recover every prior receipt and drain once."""
    item = intent(book, 1001)
    with (
        unavailable(r, "interrupted_http"),
        interrupt_query(
            engine,
            "insert into inference_call_aliases",
            lambda c: cluster.stop(crash=True),
        ),
    ):
        outcome = delivery.send_once(item[1])
    r["in_flight"] = outcome.reason
    require(outcome.status == "pending", "crash receipt")
    queue = book.root / "outage"
    require(delivery.enqueue(item[1], queue).status == "queued", "outage enqueue")
    with cluster.offline():
        with unavailable(r, "offline_http"):
            r["offline"] = delivery.replay(queue)
        require(
            r["offline"]["attempted"] == r["offline"]["pending"] == 1, "offline retry"
        )
        require(delivery.replay(queue)["attempted"] == 0, "retry amplification")
        # Without local publication the same retryable response leaves no worker
        # responsible for replay. Preserve that gap separately from committed Facts.
        direct = intent(book, 1009)
        with unavailable(r, "best_effort_http"):
            attempt = delivery.deliver(direct[1])
        require(
            attempt.status == "pending" and attempt.reason == "retryable_http",
            "best effort classification",
        )
        r["unbuffered_pending"] = 1
    start = time.monotonic()
    cluster.start()
    lookup(book, direct, False)
    book.absent.add(direct[0].inference_call_id)
    lookup(book, item, False)
    require(
        book.store.read_session_inference_calls(ORG, item[0].session_id) == [],
        "partial call",
    )
    no_partial_write(engine, item)
    no_partial_write(engine, direct)
    require(
        book.store.read_inference_calls(
            ORG, inference_call_ids={book.first.inference_call_id}
        )
        == [book.first],
        "lost seed",
    )
    r["read_s"] = time.monotonic() - start
    while time.monotonic() - start < 6:
        batch = delivery.replay(queue)
        if batch["attempted"]:
            break
        time.sleep(0.05)
    require(
        batch["acknowledged"] == 1
        and delivery.status(queue)["receipts"] == {"gateway_stored": 1},
        "restart replay",
    )
    check_receipt(queue, item, True)
    book.receipts["gateway_stored"] += 1
    lookup(book, item, True)
    r["drain_s"] = time.monotonic() - start
    book.check(engine)
    cluster.stop()
    start = time.monotonic()
    cluster.start()
    lookup(book, item, True)
    r["clean_restart_read_s"] = time.monotonic() - start


def disconnect(book, engine, cluster, r, args):
    """Lost connection before commit rolls back, unavailable read fails, retry succeeds."""
    item = intent(book, 1002)

    def close(c):
        c.connection.driver_connection.close()

    with (
        unavailable(r, "precommit_http"),
        interrupt_query(engine, "insert into inference_call_aliases", close),
    ):
        outcome = delivery.send_once(item[1])
    r["precommit"] = outcome.reason
    require(outcome.status == "pending", "false success")
    lookup(book, item, False)
    no_partial_write(engine, item)
    with interrupt_query(engine, "from inference_calls", close):
        try:
            lookup(book, (book.first, None), True)
        except DBAPIError:
            r["read"] = "failed visibly"
        else:
            raise ValueError("read interruption missed")
    start = time.monotonic()
    book.submit(item)
    lookup(book, item, True)
    r["recovery_s"] = time.monotonic() - start


def lost_ack(book, engine, cluster, r, args):
    """Drop committed response at sender, concurrent replay returns only retained identity."""
    item = intent(book, 1003)

    dropped = threading.Event()

    def lose(response, *a, **kw):
        require(response.status == 200, "unexpected HTTP response")
        dropped.set()
        raise ConnectionResetError

    queue = book.root / "lost"
    require(delivery.enqueue(item[1], queue).status == "queued", "lost ack enqueue")
    with patch.object(http.client.HTTPResponse, "read1", lose):
        r["unknown"] = delivery.replay(queue)
    require(
        dropped.is_set()
        and r["unknown"]["attempted"] == r["unknown"]["pending"] == 1
        and delivery.status(queue)["pending"] == 1,
        "lost response misclassified",
    )
    lookup(book, item, True)
    start = time.monotonic()
    barrier = threading.Barrier(4)

    def duplicate(_):
        barrier.wait(5)
        return book.submit(item, False).reason

    with ThreadPoolExecutor(4) as pool:
        r["replays"] = list(pool.map(duplicate, range(4)))
    r["recovery_s"] = time.monotonic() - start
    r["new_capture_same_provider"] = book.replay_natural_key(item).reason
    while time.monotonic() - start < 6:
        if delivery.replay(queue)["attempted"]:
            break
        time.sleep(0.05)
    state = delivery.status(queue)
    require(
        state["active_bytes"] == 0 and state["receipts"] == {"gateway_duplicate": 1},
        "lost ack drain",
    )
    check_receipt(queue, item, False)
    book.receipts["gateway_duplicate"] += 1
    r["drain_s"] = time.monotonic() - start


def concurrent_insert(book, engine, cluster, r, args):
    """Four requests contend on a new key before any INSERT can complete."""
    item = intent(book, 1014)
    barrier = threading.Barrier(4)
    connected = set()

    def wait(conn, cursor, statement, *_):
        if statement.lower().startswith("insert into inference_calls "):
            connected.add(conn.connection.driver_connection.info.backend_pid)
            barrier.wait(10)

    event.listen(engine, "before_cursor_execute", wait)
    try:
        with ThreadPoolExecutor(4) as pool:
            outcomes = list(
                pool.map(lambda _: book.submit(item, stored=None).stored, range(4))
            )
    finally:
        event.remove(engine, "before_cursor_execute", wait)
    require(
        len(connected) == 4
        and barrier.n_waiting == 0
        and not barrier.broken
        and sum(outcomes) == 1,
        "concurrent winners",
    )
    r.update(
        stored=sum(outcomes), duplicates=outcomes.count(False), backends=len(connected)
    )


def sender_restart(book, engine, cluster, r, args):
    """Fresh installed helper replays another process's durable enqueue."""
    item = intent(book, 1004)
    queue = book.root / "restart"

    cli = Path(sys.executable).with_name("sediment")

    def helper(cmd, data=None):
        result = subprocess.run(
            [
                cli,
                "delivery",
                cmd,
                "--directory",
                queue,
            ],
            cwd=book.root,
            input=data,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(result.stdout)

    require(
        helper("enqueue", json.dumps(item[1].as_dict()).encode())["status"] == "queued",
        "sender exit",
    )
    lookup(book, item, False)
    r["pending"] = delivery.status(queue)["pending"]
    start = time.monotonic()
    r["restart"] = helper("replay")
    require(
        r["pending"] == r["restart"]["acknowledged"] == 1
        and delivery.status(queue)["active_bytes"] == 0,
        "helper replay",
    )
    lookup(book, item, True)
    check_receipt(queue, item, True)
    book.receipts["gateway_stored"] += 1
    r["drain_s"] = time.monotonic() - start

    # Hold the server response after COMMIT while the installed worker owns
    # the directory lock. A crash must leave the prepared row replayable.
    second = intent(book, 1015)
    require(delivery.enqueue(second[1], queue).status == "queued", "crash enqueue")
    committed = threading.Event()
    release = threading.Event()
    write = book.store.store_inference_call_receipt

    def pause(call):
        receipt = write(call)
        require(
            receipt.stored and receipt.fact_id == second[0].inference_call_id,
            "commit identity",
        )
        committed.set()
        require(release.wait(15), "sender gate")
        return receipt

    with patch.object(book.store, "store_inference_call_receipt", pause):
        with subprocess.Popen(
            [cli, "delivery", "replay", "--directory", queue],
            cwd=book.root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as child:
            try:
                require(
                    committed.wait(10) and delivery.status(queue)["worker_running"],
                    "sender missed commit",
                )
                lookup(book, second, True)
                require(child.poll() is None, "sender exited early")
                child.kill()
                require(child.wait(timeout=5) == -signal.SIGKILL, "sender survived")
            finally:
                release.set()
                if child.poll() is None:
                    child.terminate()
    require(delivery.status(queue)["pending"] == 1, "lost pending crash row")
    start = time.monotonic()
    require(
        helper("replay")["acknowledged"] == 1
        and delivery.status(queue)["active_bytes"] == 0,
        "crash replay",
    )
    check_receipt(queue, second, False)
    book.receipts["gateway_duplicate"] += 1
    r["crash_drain_s"] = time.monotonic() - start


def buffer_exhaustion(book, engine, cluster, r, args):
    """Reduced sender quotas decline without HTTP, unsafe storage permits explicit fallback."""
    queue = book.root / "quota"
    first = intent(book, 1005)
    other = intent(book, 1006)
    env = dict(os.environ, SEDIMENT_DELIVERY_DIR=str(queue))
    require(delivery.enqueue(first[1], queue).status == "queued", "quota seed")
    for key, value in [
        ("MAX_ACTIVE_ENTRIES", 1),
        ("MAX_ACTIVE_BYTES", len(first[1].body)),
    ]:
        with patch.object(delivery, key, value):
            result = delivery.deliver(
                replace(other[1], delivery_id=str(uuid4())), env=env
            )
            require(
                result.reason == "buffer_full" and not result.fallback_reason,
                "quota bypass",
            )
            r[key] = result.reason
        lookup(book, other, False)
    try:
        delivery.prepare_request(
            "gateway", env["SEDIMENT_INGEST_URL"], bytes(delivery.MAX_ENTRY_BYTES + 1)
        )
    except delivery.DeliveryError as exc:
        require(exc.reason == "entry_too_large", "oversize reason")
        r["oversize"] = exc.reason
    else:
        raise ValueError("oversize accepted")
    # Raise after the insert but before SQLite commit. Only the explicit
    # fallback below is allowed to reach HTTP.
    insert = delivery._insert_entry

    def full(*args):
        insert(*args)
        raise OSError(errno.ENOSPC, "injected")

    with patch.object(delivery, "_insert_entry", full):
        r["injected_enospc"] = delivery.enqueue(other[1], queue).reason
    require(
        r["injected_enospc"] == "storage_unavailable"
        and delivery.status(queue)["pending"] == 1,
        "partial enqueue",
    )
    lookup(book, other, False)
    queue.chmod(0o755)
    try:
        strict = delivery.enqueue(other[1], queue)
        require(strict.reason == "unsafe_storage", "unsafe enqueue")
        lookup(book, other, False)
        fallback = delivery.deliver(other[1], env=env)
        require(
            fallback.fallback_reason == strict.reason
            and fallback.fact_id == other[0].inference_call_id
            and fallback.stored,
            "fallback",
        )
        book.receipts[fallback.reason] += 1
        r.update(strict=strict.reason, best_effort=fallback.reason)
    finally:
        queue.chmod(0o700)
    r["blocked"] = delivery.replay(
        queue, env=dict(env, SEDIMENT_GATEWAY_INGEST_TOKEN="invalid")
    )
    require(
        r["blocked"]["blocked"] == 1 and delivery.replay(queue)["attempted"] == 0,
        "blocked retry",
    )
    start = time.monotonic()
    require(
        delivery.replay(queue, retry_blocked=True)["acknowledged"] == 1
        and delivery.status(queue)["active_bytes"] == 0,
        "quota drain",
    )
    check_receipt(queue, first, True)
    book.receipts["gateway_stored"] += 1
    r["drain_s"] = time.monotonic() - start


def expired(book, engine, cluster, r, args):
    """A shortened replay deadline removes payload and records terminal expiry without HTTP."""
    queue = book.root / "expired"
    item = intent(book, 1008)
    require(delivery.enqueue(item[1], queue).status == "queued", "expiry enqueue")
    with patch.object(delivery, "REPLAY_WINDOW_SECONDS", 0):
        require(delivery.replay(queue)["attempted"] == 0, "expired attempted")
    state = delivery.status(queue)
    require(
        state["active_bytes"] == 0 and state["receipts"] == {"expired": 1},
        "expired retained",
    )
    lookup(book, item, False)
    book.absent.add(item[0].inference_call_id)
    book.receipts["expired"] += 1
    r["expired_unacknowledged"] = 1


async def workers(r, first):
    from sediment_api.workers import QUERY_SLOTS, Response, WorkerSupervisor

    supervisor = WorkerSupervisor()
    gate = threading.Event()
    ready = threading.Barrier(QUERY_SLOTS + 1)

    def query(store):
        require(
            store.read_inference_calls(
                ORG, inference_call_ids={first.inference_call_id}
            )
            == [first],
            "worker read",
        )
        return Response()

    def work(store):
        ready.wait(5)
        require(gate.wait(5), "worker timeout")
        return query(store)

    try:
        jobs = [
            asyncio.create_task(supervisor.run("query", work))
            for _ in range(QUERY_SLOTS)
        ]
        await asyncio.to_thread(ready.wait, 5)
        refused = await supervisor.run("query", query)
        gate.set()
        r.update(
            worker_http=refused.status_code,
            retry_after=refused.headers.get("retry-after"),
        )
        require(
            refused.status_code == 503
            and all(x.status_code == 200 for x in await asyncio.gather(*jobs)),
            "worker refusal",
        )
        require(
            (await supervisor.run("query", query)).status_code == 200,
            "worker recovery",
        )
    finally:
        gate.set()
        await supervisor.close()


def saturation(book, engine, cluster, r, args):
    """Exhaust pool and query slots, verify explicit refusal then read and write recovery."""
    item = intent(book, 1007)
    with ExitStack() as stack:
        for _ in range(engine.pool.size()):
            stack.enter_context(engine.connect())
        with unavailable(r, "pool_http"):
            result = delivery.send_once(item[1])
        r["pool"] = result.reason
        require(result.status == "pending", "pool disposition")
    lookup(book, item, False)
    start = time.monotonic()
    book.submit(item)
    lookup(book, item, True)
    r["recovery_s"] = time.monotonic() - start
    asyncio.run(workers(r, book.first))
