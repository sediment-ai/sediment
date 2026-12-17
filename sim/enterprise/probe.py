# SPDX-License-Identifier: AGPL-3.0-or-later
"""Simulation-only ASGI instrumentation in each Uvicorn child."""

import os
import signal
import threading
import time
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.pool import QueuePool

pid = os.getpid()
log = Path(f"worker-{pid}")
peak_path = Path(f"checkout-peak-{pid}")
connect = QueuePool.connect
_active = 0
_peak = 0
_lock = threading.Lock()


def measured(pool):
    """Time every pool checkout and retain the in-process concurrent peak."""
    global _active, _peak
    start = time.monotonic_ns()
    connection = connect(pool)
    elapsed = time.monotonic_ns() - start
    with log.open("a") as stream:
        print(elapsed, file=stream)
    with _lock:
        _active += 1
        if _active > _peak:
            _peak = _active
            peak_path.write_text(str(_peak))
    close = connection.close

    def release():
        global _active
        with _lock:
            _active = max(0, _active - 1)
        return close()

    connection.close = release  # type: ignore[method-assign]
    return connection


async def observed(scope, receive, send):
    from sediment_api.main import app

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

    if scope["type"] == "lifespan":
        # Uvicorn keeps this coroutine alive until all requests have drained.
        with (
            patch.dict(os.environ, PGAPPNAME=str(pid)),
            patch.object(QueuePool, "connect", measured),
        ):
            await app(scope, receive, record)
    else:
        await app(scope, receive, record)
