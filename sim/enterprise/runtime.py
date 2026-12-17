# SPDX-License-Identifier: AGPL-3.0-or-later
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

import psutil
from sediment_core.postgres_roles import DEFAULT_ROLES, provision_database
from sqlalchemy.engine import make_url

from sim.capacity_capture import ORG
from sim.reliability.cluster import require
from sim.reliability.load import sample


@contextmanager
def server(root, url):
    password = secrets.token_hex(32)
    provision_database(
        url,
        migrator_password=secrets.token_hex(32),
        runtime_password=password,
        operator_password=secrets.token_hex(32),
    )
    runtime = make_url(url).set(username=DEFAULT_ROLES.runtime, password=password)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        os.environ.update(
            SEDIMENT_DATABASE_URL=runtime.render_as_string(hide_password=False),
            SEDIMENT_API_BEARER_TOKEN=secrets.token_hex(32),
            SEDIMENT_OPERATOR_TOKEN=secrets.token_hex(32),
            SEDIMENT_GITHUB_WEBHOOK_SECRET=secrets.token_hex(32),
            SEDIMENT_ORG_ID=ORG,
            SEDIMENT_INGEST_URL=base,
        )
        fd = sock.fileno()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "sediment_api.main:app",
                "--fd",
                str(fd),
                "--log-level",
                "warning",
                "--no-access-log",
            ],
            cwd=root,
            pass_fds=(fd,),
        )
        try:
            for _ in range(100):
                require(proc.poll() is None, "API exited")
                try:
                    with urllib.request.urlopen(base + "/health", timeout=0.25) as res:
                        require(res.status == 200, "health")
                    break
                except (OSError, TimeoutError):
                    time.sleep(0.05)
            else:
                raise TimeoutError
            try:
                urllib.request.urlopen(base + "/ingest/gateway", data=b"{}", timeout=2)
            except urllib.error.HTTPError as e:
                require(e.code in (401, 403), "anonymous access")
            else:
                raise ValueError("anonymous ingest")
            yield psutil.Process(proc.pid)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def snapshot(engine, lsn, api, pg, driver=None):
    r = sample(engine, lsn)
    with engine.connect() as c:
        sql = c.exec_driver_sql
        r.update(
            sql("""select n_tup_ins,n_tup_upd,n_tup_hot_upd,autoanalyze_count,
         num_timed,num_requested,wal_fpi from pg_stat_user_tables,pg_stat_checkpointer,pg_stat_wal
         where relname='sessions'""")
            .mappings()
            .one()
        )
        r["relations"] = {
            name: dict(heap=heap, indexes=indexes, total=total)
            for name, heap, indexes, total in sql("""
        select relname,pg_relation_size(relid),pg_indexes_size(relid),pg_total_relation_size(relid)
        from pg_stat_user_tables where relname in ('sessions','inference_calls','inference_call_aliases')
        """)
        }
        r["waits"] = dict(
            sql(
                "select coalesce(wait_event,'running'),count(*) from pg_stat_activity where datname=current_database() group by 1"
            ).all()
        )
    for name, processes in [
        ("driver", [driver or psutil.Process()]),
        *([("coordinator", [psutil.Process()])] if driver else []),
        ("api", [api]),
        ("pg", [pg, *pg.children()]),
    ]:
        cpu = rss = 0
        for p in processes:
            try:
                cpu += sum(p.cpu_times()[:2])
                rss += p.memory_info().rss
            except psutil.NoSuchProcess:
                continue
        r[name] = dict(cpu_s=cpu, rss=rss)
    return r


@contextmanager
def transport():
    """Exercise the installed HTTP sender against a disposable acknowledgment stub."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"stored":true,"fact_id":"stub"}')

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Stub) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
