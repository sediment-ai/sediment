# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import os
from pathlib import Path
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
def server(root, url, a):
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
        token = secrets.token_hex(32)
        os.environ.update(
            SEDIMENT_DATABASE_URL=runtime.render_as_string(hide_password=False),
            SEDIMENT_GATEWAY_INGEST_TOKEN=token,
            SEDIMENT_INGEST_TOKENS=json.dumps(
                {"gateway": {"scope": "ingest:gateway", "token": token}}
            ),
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
                "sim.enterprise.probe:observed",
                "--app-dir",
                str(Path(__file__).resolve().parents[2]),
                "--workers",
                str(a.workers),
                "--fd",
                str(fd),
                "--log-level",
                "warning",
                "--no-access-log",
            ],
            cwd=root,
            env=dict(
                os.environ,
                SEDIMENT_API_POOL_SIZE=str(a.pool_size),
                SEDIMENT_API_MAX_OVERFLOW=str(a.overflow),
            ),
            start_new_session=True,
            pass_fds=(fd,),
        )
        try:
            for _ in range(100):
                require(proc.poll() is None, "API exited")
                try:
                    with urllib.request.urlopen(base + "/health", timeout=0.25) as res:
                        require(res.status == 200, "health")
                    if len(list(root.glob("ready-*"))) == a.workers:
                        break
                    time.sleep(0.05)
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
            request = urllib.request.Request(
                base + "/v1/facts",
                headers={
                    "Authorization": "Bearer "
                    + os.environ["SEDIMENT_GATEWAY_INGEST_TOKEN"]
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=2):
                    raise ValueError("ingest credential read Facts")
            except urllib.error.HTTPError as e:
                require(e.code == 403, "operator boundary")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, 9)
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
        r["api_connections"], r["other_connections"] = sql(
            """
        select count(*) filter(where usename=%s), count(*) filter(where usename<>%s)
        from pg_stat_activity where datname=current_database() and backend_type='client backend'
        """,
            (DEFAULT_ROLES.runtime, DEFAULT_ROLES.runtime),
        ).one()
        r["clients"] = dict(
            sql("""select application_name,count(*) from pg_stat_activity
          where datname=current_database() and backend_type='client backend' group by 1""").all()
        )
        r["waits"] = dict(
            sql(
                "select coalesce(wait_event,'running'),count(*) from pg_stat_activity where datname=current_database() group by 1"
            ).all()
        )
    r["processes"] = {}
    for name, processes in [
        ("driver", [driver or psutil.Process()]),
        *([("coordinator", [psutil.Process()])] if driver else []),
        *(
            (
                ("api", [api, *api.children(recursive=True)]),
                ("pg", [pg, *pg.children()]),
            )
            if api is not None
            else ()
        ),
    ]:
        cpu = rss = 0
        for p in processes:
            try:
                seconds = sum(p.cpu_times()[:2])
                resident = p.memory_info().rss
                if name == "api":
                    r["processes"][str(p.pid)] = dict(cpu_s=seconds, rss=resident)
                cpu += seconds
                rss += resident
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


def worker_stats(root, r, rows=None):
    from . import distribution

    if rows is None:
        rows = {}
    for path in root.glob("worker-*"):
        pid = path.name.split("-")[1]
        lines = path.read_text().splitlines()
        peak_file = root / f"checkout-peak-{pid}"
        rows[pid] = dict(
            responses=lines.count("ack"),
            checkout_ms=distribution(int(x) / 1e6 for x in lines if x != "ack"),
            connections=0,
            checkout_peak=int(peak_file.read_text()) if peak_file.is_file() else 0,
            cpu_s=0,
            rss=0,
        )
    samples = [
        r["idle"],
        r["before"],
        *(s for _, s in r["samples"]),
        r["window_end"],
        r["after"],
        r["vacuum"],
    ]
    for observation in samples:
        for pid, metrics in observation["processes"].items():
            if pid in rows:
                rows[pid]["connections"] = max(
                    rows[pid]["connections"], observation["clients"].get(pid, 0)
                )
                for key, value in metrics.items():
                    rows[pid][key] = max(rows[pid][key], value)
    r["workers"] = rows
    # Sampled pg_stat_activity peaks are a lower bound; checkout_peak is exact.
    r["api_peak"] = max(s["api_connections"] for s in samples)
    r["api_peak_sampled"] = r["api_peak"]
    r["checkout_peak"] = sum(row["checkout_peak"] for row in rows.values())
    responses = [row["responses"] for row in rows.values()]
    total = sum(responses)
    r["worker_share"] = (
        dict(
            minimum=min(responses) / total,
            maximum=max(responses) / total,
            skew=(max(responses) - min(responses)) / total,
        )
        if total
        else dict(minimum=0, maximum=0, skew=0)
    )
    r["killed"] = [p.name.split("-")[1] for p in root.glob("killed-*")]
