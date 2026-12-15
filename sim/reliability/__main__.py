# SPDX-License-Identifier: AGPL-3.0-or-later
import argparse
import json
import logging
import os
import platform
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import psycopg
from pydantic_settings import DotEnvSettingsSource
from sediment_core import FactStore
from sediment_core.postgres_migrations import upgrade_database
from sqlalchemy import create_engine

from sim.capacity import instrument
from sim.capacity_capture import gateway

from .cluster import InvariantError, private_cluster, require, workspace
from .faults import (
    buffer_exhaustion,
    concurrent_insert,
    database_restart,
    disconnect,
    expired,
    lost_ack,
    saturation,
    sender_restart,
)
from .ledger import Ledger
from .load import sustained
from .recovery import backup_restore, export_interrupt

PROFILES = dict(smoke=3, integration=900, soak=3600, extended=10800)


def run(args, report):
    with (
        workspace() as root,
        patch.dict(os.environ),
        patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}),
    ):
        for key in list(os.environ):
            if key.upper().startswith(("PG", "SEDIMENT_", "GIT_", "UVICORN_")):
                del os.environ[key]
        os.environ.update(HOME=str(root), TZ="UTC", GIT_CONFIG_NOSYSTEM="1")
        with private_cluster(root, args.duration, report) as cluster:
            # The entire cluster is disposable. A DROP after an outage could
            # reconnect to a recycled port and mask the original exception.
            with psycopg.connect(
                cluster.url.replace("+psycopg", ""), autocommit=True
            ) as admin:
                admin.execute("CREATE DATABASE qualification")
            url = cluster.url.rsplit("/", 1)[0] + "/qualification"
            upgrade_database(url)
            engine = create_engine(
                url, pool_size=8, max_overflow=0, pool_timeout=1, pool_pre_ping=True
            )
            instrument(engine, report)
            try:
                with engine.connect() as c:
                    report["postgres"] = c.exec_driver_sql(
                        "show server_version"
                    ).scalar()
                book = Ledger(FactStore(engine), root)
                with gateway(book.store, url):
                    book.seed()
                    report["seed_check"] = book.check(engine)
                    for name, fn in scenarios.items():
                        if args.scenario and args.scenario != name:
                            continue
                        result = report["scenarios"][name]
                        result.update(status="fail", expected=fn.__doc__)
                        start = time.monotonic()
                        try:
                            fn(book, engine, cluster, result, args)
                            result["verified"] = book.check(engine)
                            result["status"] = "pass"
                        finally:
                            result["seconds"] = time.monotonic() - start
            finally:
                engine.dispose()


scenarios = {
    "load": sustained,
    "disconnect": disconnect,
    "database-restart": database_restart,
    "lost-ack": lost_ack,
    "concurrent-insert": concurrent_insert,
    "sender-restart": sender_restart,
    "buffer-exhaustion": buffer_exhaustion,
    "expiry": expired,
    "saturation": saturation,
    "export-interruption": export_interrupt,
    "backup-restore": backup_restore,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--scenario", choices=scenarios)
    parser.add_argument("--duration", type=int)
    parser.add_argument("--period", type=int, help="Seconds per burst cycle")
    parser.add_argument("--calls", type=int, default=12, choices=range(4, 25))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output and (args.output.is_symlink() or args.output.exists()):
        parser.error("choose a new result file")
    if args.duration is None:
        args.duration = PROFILES[args.profile]
    if (
        not 1
        <= args.duration
        <= dict(smoke=30, integration=1800, soak=7200, extended=21600)[args.profile]
    ):
        parser.error("duration outside profile")
    if args.period is None:
        args.period = max(4, args.duration / 600) if args.profile != "smoke" else 1
    if args.period < 1 or args.duration * args.calls > 7200 * args.period:
        parser.error("choose a positive period with at most 7200 scheduled calls")
    logging.disable(logging.CRITICAL)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    report = dict(
        revision=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        system=platform.system(),
        arch=platform.machine(),
        python=platform.python_version(),
        cpu=os.cpu_count(),
        seed=520,
        duration=args.duration,
        profile=args.profile,
        scenarios={
            k: dict(status="untested") for k in [*scenarios, "database-disk-full"]
        },
        status="fail",
    )
    try:
        run(args, report)
        require(
            not report.get("limit_exceeded") and not report.get("monitor_failed"),
            "resource guard failed",
        )
        report["status"] = "pass"
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = type(exc).__name__
        if isinstance(exc, InvariantError):
            report["violation"] = str(exc)
        import traceback

        report["location"] = [
            f"{Path(frame.filename).name}:{frame.name}:{frame.lineno}"
            for frame in traceback.extract_tb(exc.__traceback__)
            if "/sim/reliability/" in frame.filename
        ]
    finally:
        output = json.dumps(report, indent=2, sort_keys=True)
        if args.output:
            with args.output.open("x", encoding="utf-8") as result_file:
                result_file.write(output + "\n")
        else:
            print(output)
    return int(report["status"] != "pass")


if __name__ == "__main__":
    raise SystemExit(main())
