# SPDX-License-Identifier: AGPL-3.0-or-later
"""Simulation-only ASGI instrumentation in each Uvicorn child."""

import os
import signal
import time
from pathlib import Path

from sqlalchemy.pool import QueuePool
from sediment_api.main import app

pid = os.getpid()
os.environ["PGAPPNAME"] = str(pid)
log = Path(f"worker-{pid}")
connect = QueuePool.connect


def measured(pool):
    start = time.monotonic_ns()
    connection = connect(pool)
    elapsed = time.monotonic_ns() - start
    with log.open("a") as stream:
        print(elapsed, file=stream)
    return connection


QueuePool.connect = measured


async def observed(scope, receive, send):
    async def record(message):
        if message["type"] == "lifespan.startup.complete":
            Path(f"ready-{pid}").touch()
        if (
            message["type"] == "http.response.start"
            and scope["path"] == "/ingest/gateway"
            and message["status"] == 200
            and Path("measuring").exists()
        ):
            with log.open("a") as stream:
                print("ack", file=stream)
            # Destroy exactly one response after commit, before any bytes escape.
            if Path("armed").exists():
                try:
                    Path("armed").rename(f"killed-{pid}")
                except FileNotFoundError:
                    pass
                else:
                    os.kill(pid, signal.SIGKILL)
        await send(message)

    await app(scope, receive, record)
