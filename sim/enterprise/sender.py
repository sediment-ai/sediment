# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run open-loop arrivals in a separate interpreter from the reader."""

import multiprocessing
import os
from contextlib import contextmanager

import psutil
from sediment_cli import delivery

from sim.reliability.cluster import require
from . import distribution, schedule


def deliver(a, env, body, key, index, outage=None):
    request = delivery.prepare_request("gateway", env["SEDIMENT_INGEST_URL"], body)
    if a.mode == "driver":
        return "prepared"
    res = delivery.send_once(request, env=env)
    if a.mode == "transport":
        require(
            res.status == "acknowledged" and res.fact_id == "stub" and res.stored,
            "stub receipt",
        )
        return "transported"
    if res.reason in ("gateway_stored", "gateway_duplicate"):
        require(res.status == "acknowledged", "invalid receipt")
    if res.status == "acknowledged":
        require(
            res.fact_id == key and res.stored == (res.reason == "gateway_stored"),
            "incorrect receipt",
        )
    if (a.interrupt or getattr(a, "kill_worker", False)) and res.reason in (
        "retryable_http",
        "transport_failure",
    ):
        outage.enqueue(index, key, request)
    return res.reason


def worker(channel, a, path, records, destination):
    env = dict(os.environ, SEDIMENT_INGEST_URL=destination)
    if hasattr(a, "cohort"):
        from .day import COHORTS, Stream
        from sim.reliability.ledger import Ledger
        from contextlib import closing

        root = path.parent
        stream = Stream(root, Ledger(None, root), COHORTS[a.cohort])
        with channel, closing(stream.db):

            def send_item(item):
                return deliver(a, env, item[2], item[1], item[0])

            channel.send("ready")
            _, peak, depth = schedule(a, send_item, channel.recv(), stream=stream)
            stream.db.commit()
            channel.send((stream.digest.hexdigest(), peak, depth))
            channel.recv()
        return
    with channel, path.open("rb") as spool:

        def send(i):
            offset, length, key, *_ = records[i]
            return deliver(a, env, os.pread(spool.fileno(), length, offset), key, i)

        channel.send("ready")
        lag = []
        result = schedule(a, send, channel.recv(), wake_ms=lag)
        channel.send((result, distribution(lag)))
        # Stay available for the last process samples.
        channel.recv()


@contextmanager
def isolated_sender(a, path, records, destination):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=worker, args=(child, a, path, records, destination))
    with parent, child:
        process.start()
        child.close()
        try:
            require(parent.poll(30) and parent.recv() == "ready", "sender startup")
            yield parent, psutil.Process(process.pid)
            parent.send("stop")
            process.join(5)
            require(process.exitcode == 0, "sender shutdown")
        finally:
            if process.is_alive():
                process.kill()
            process.join()
            process.close()
