# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private postmaster. Never discover a process by name or accept a DSN."""

import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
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


@contextmanager
def workspace():
    root = Path(tempfile.mkdtemp(prefix="qualification-", dir="/tmp")).resolve()
    original = root.stat()
    try:
        yield root
    finally:
        # Never remove a data directory when ownership or shutdown is uncertain.
        require(
            not root.is_symlink()
            and os.path.samestat(original, root.stat())
            and not (root / "pg" / "postmaster.pid").exists(),
            "unsafe cleanup",
        )
        shutil.rmtree(root)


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
        require(
            not self.data.exists() and not self.data.is_symlink(), "existing cluster"
        )
        subprocess.run(
            [
                self.bin / "initdb",
                "-D",
                self.data,
                "-U",
                "postgres",
                "--auth=scram-sha-256",
                "--pwfile=/dev/stdin",
                "--locale=C",
                "-E",
                "UTF8",
            ],
            check=True,
            input=(password + "\n").encode(),
            timeout=40,
            stdout=subprocess.DEVNULL,
        )
        self.identity = self.data.stat()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = str(sock.getsockname()[1])
        self.url = (
            f"postgresql+psycopg://postgres:{password}@127.0.0.1:{self.port}/postgres"
        )

    @contextmanager
    def offline(self):
        """Hold the stopped server port and close probes before authentication."""
        require(self.process is None, "postmaster still running")
        with socket.socket() as reserved:
            reserved.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reserved.bind(("127.0.0.1", int(self.port)))
            reserved.listen()
            reserved.settimeout(0.05)
            stop = threading.Event()

            def reject():
                while not stop.is_set():
                    try:
                        client, _ = reserved.accept()
                    except TimeoutError:
                        continue
                    client.close()

            worker = threading.Thread(target=reject, daemon=True)
            worker.start()
            try:
                yield
            finally:
                stop.set()
                worker.join()

    def start(self):
        require(self.process is None, "already running")
        require(
            not self.data.is_symlink()
            and os.path.samestat(self.identity, self.data.stat()),
            "replaced cluster",
        )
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
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            require(self.process.poll() is None, "postmaster exited")
            # A free port selection isn't a reservation. Don't even probe
            # the endpoint until this child's postmaster reports ready.
            try:
                lines = (self.data / "postmaster.pid").read_text().splitlines()
            except FileNotFoundError:
                lines = []
            if len(lines) < 8 or lines[7].strip() != "ready":
                time.sleep(0.05)
                continue
            require(
                lines[0] == str(self.process.pid)
                and lines[1] == str(self.data)
                and lines[3] == self.port,
                "foreign postmaster",
            )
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
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.send_signal(signal.SIGQUIT)
                child.wait(timeout=15)
                raise
        self.process = None


@contextmanager
def private_cluster(
    root, duration, report, *, tree_bytes=2 * 1024**3, rss_bytes=2 * 1024**3
):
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
        tree_bytes=tree_bytes,
        rss_bytes=rss_bytes,
        reserve_bytes=2 * gib,
    )

    def guard():
        try:
            sample()
        except Exception:
            report["monitor_failed"] = True
            os.kill(os.getpid(), signal.SIGINT)

    def sample():
        while not stop.wait(1):
            if time.monotonic() > deadline or shutil.disk_usage(root).free < 2 * gib:
                report["limit_exceeded"] = True
                os.kill(os.getpid(), signal.SIGINT)
                return
            used = 0
            for path in root.rglob("*"):
                try:
                    if not path.is_symlink() and path.is_file():
                        used += path.stat().st_size
                except FileNotFoundError:
                    continue
            rss = process.memory_info().rss
            for child in process.children(recursive=True):
                try:
                    rss += child.memory_info().rss
                except psutil.NoSuchProcess:
                    continue
            report["peak_tree_bytes"] = max(used, report.get("peak_tree_bytes", 0))
            report["peak_tree_rss"] = max(rss, report.get("peak_tree_rss", 0))
            if used > tree_bytes or rss > rss_bytes:
                report["limit_exceeded"] = True
                os.kill(os.getpid(), signal.SIGINT)
                return

    monitor = threading.Thread(target=guard, daemon=True)
    cluster = None
    monitor.start()
    try:
        cluster = Cluster(root)
        cluster.start()
        yield cluster
    finally:
        stop.set()
        monitor.join()
        if cluster is not None:
            cluster.stop()
