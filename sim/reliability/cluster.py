# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private postmaster. Never discover a process by name or accept a DSN."""

import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
import psycopg


class InvariantError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InvariantError(message)


class Cluster:
    process = None

    def __init__(self, root):
        self.data = root / "pg"
        self.bin = Path(
            subprocess.check_output(["pg_config", "--bindir"], text=True).strip()
        )
        require(
            subprocess.check_output([self.bin / "postgres", "--version"]).startswith(
                b"postgres (PostgreSQL) 17."
            ),
            "need PostgreSQL 17",
        )
        password = secrets.token_hex(20)
        password_file = root / "password"
        password_file.write_text(password)
        subprocess.run(
            [
                self.bin / "initdb",
                "-D",
                self.data,
                "-U",
                "postgres",
                "--auth=scram-sha-256",
                f"--pwfile={password_file}",
                "--locale=C",
                "-E",
                "UTF8",
            ],
            check=True,
            timeout=40,
            stdout=subprocess.DEVNULL,
        )
        password_file.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = str(sock.getsockname()[1])
        self.url = (
            f"postgresql+psycopg://postgres:{password}@127.0.0.1:{self.port}/postgres"
        )

    def start(self):
        require(self.process is None, "already running")
        self.process = subprocess.Popen(
            [
                self.bin / "postgres",
                "-D",
                self.data,
                "-p",
                self.port,
                "-h",
                "127.0.0.1",
                "-k",
                "",
                "-c",
                "timezone=UTC",
                "-c",
                "shared_buffers=32MB",
                "-c",
                "max_wal_size=128MB",
                "-c",
                "temp_file_limit=65536",
                "-c",
                "statement_timeout=30000",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(200):
            require(self.process.poll() is None, "postmaster exited")
            try:
                with psycopg.connect(
                    self.url.replace("+psycopg", ""), connect_timeout=2
                ) as conn:
                    require(
                        Path(conn.execute("show data_directory").fetchone()[0])
                        == self.data,
                        "foreign cluster",
                    )
                    return
            except psycopg.OperationalError:
                time.sleep(0.05)
        raise TimeoutError

    def stop(self, crash=False):
        child = self.process
        if child and child.poll() is None:
            owner = psutil.Process(child.pid)
            require(
                owner.ppid() == os.getpid() and str(self.data) in owner.cmdline(),
                "foreign process",
            )
            child.send_signal(signal.SIGQUIT if crash else signal.SIGINT)
            child.wait(timeout=30)
        self.process = None


@contextmanager
def private_cluster(root, duration, report):
    gib = 1024**3
    require(
        shutil.disk_usage(root).free > (6 if duration >= 3600 else 3) * gib
        and psutil.virtual_memory().available > gib,
        "resource preflight",
    )
    stop = threading.Event()
    deadline = time.monotonic() + duration + 180
    process = psutil.Process()

    report["limits"] = dict(
        seconds=duration + 180,
        tree_bytes=2 * gib,
        rss_bytes=2 * gib,
        reserve_bytes=2 * gib,
    )

    def guard():
        while not stop.wait(1):
            if time.monotonic() > deadline or shutil.disk_usage(root).free < 2 * gib:
                report["limit_exceeded"] = True
                os.kill(os.getpid(), signal.SIGINT)
                return
            try:
                used = sum(f.stat().st_size for f in root.rglob("*") if f.is_file())
                rss = sum(
                    p.memory_info().rss
                    for p in [process, *process.children(recursive=True)]
                    if p.is_running()
                )
            except (FileNotFoundError, psutil.NoSuchProcess):
                continue
            report["peak_tree_bytes"] = max(used, report.get("peak_tree_bytes", 0))
            report["peak_tree_rss"] = max(rss, report.get("peak_tree_rss", 0))
            if used > 2 * gib or rss > 2 * gib:
                report["limit_exceeded"] = True
                os.kill(os.getpid(), signal.SIGINT)
                return

    monitor = threading.Thread(target=guard, daemon=True)
    monitor.start()
    try:
        cluster = Cluster(root)
        try:
            cluster.start()
            yield cluster
        finally:
            cluster.stop()
    finally:
        stop.set()
        monitor.join()
