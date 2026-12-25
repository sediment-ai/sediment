# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only API telemetry over the pinned generator-to-API SSH connection."""

import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.request

import psutil
from sqlalchemy import URL

from sim.capacity_capture import ORG
from sim.reliability.cluster import require
from .aws.guard import identity

BASE = "http://127.0.0.1:18080"
CONFIG = Path("/run/sed543")


def target(a, manifest, now):
    run = manifest["run"]
    identity(manifest["account"], manifest["region"], manifest["campaign"], run)
    require(
        manifest["target"] == "disposable"
        and manifest["owner"] == [manifest["account"], manifest["campaign"], run]
        and manifest["start"] <= now
        and now + a.duration + a.setup
        < manifest["deadline"]
        <= manifest["start"] + 43200,
        "expired or foreign",
    )
    require(
        re.fullmatch(
            rf"sed543-{run}\.[a-z0-9]+\.eu-west-2\.rds\.amazonaws\.com",
            manifest["host"],
        )
        and manifest["generator"] == "10.78.1.11"
        and manifest["api"] == "10.78.1.10",
        "unexpected destination",
    )
    require(
        getattr(a, "cohort", None) == manifest.get("cohort")
        and a.mode in ("capture", "mixed", "reads")
        and not (a.kill_worker or a.interrupt or a.recovery)
        and [a.workers, a.pool_size, a.overflow] == manifest["pools"],
        "unsupported remote mode",
    )


def connect(a, r):
    path = CONFIG / "manifest.json"
    require(
        path.stat().st_uid == 0 and not path.stat().st_mode & 0o022,
        "untrusted manifest",
    )
    m = json.loads(path.read_text())
    target(a, m, time.time())
    require(
        any(
            addr.address == m["generator"]
            for group in psutil.net_if_addrs().values()
            for addr in group
        ),
        "wrong host",
    )
    os.environ.update(
        SEDIMENT_ORG_ID=ORG,
        SEDIMENT_INGEST_URL=BASE,
        SEDIMENT_GATEWAY_INGEST_TOKEN=(CONFIG / "token").read_text().strip(),
        NO_PROXY="127.0.0.1",
    )
    for route, headers, data, codes in [
        ("/ingest/gateway", {}, b"{}", (401, 403)),
        (
            "/v1/facts",
            {"Authorization": "Bearer " + os.environ["SEDIMENT_GATEWAY_INGEST_TOKEN"]},
            None,
            (403,),
        ),
    ]:
        try:
            urllib.request.urlopen(
                urllib.request.Request(BASE + route, data, headers), timeout=3
            )
        except urllib.error.HTTPError as error:
            require(error.code in codes, "authorization")
        else:
            raise ValueError("unexpected access")
    r.update(
        environment="private-rds",
        absent=[
            "RDS process RSS",
            "RDS process CPU",
            "manual vacuum",
            "API retrieval latency",
        ],
        limits=dict(tree_bytes=a.disk_gib * 1024**3, rss_bytes=a.memory_gib * 1024**3),
    )

    def database(role):
        return URL.create(
            "postgresql+psycopg",
            role,
            (CONFIG / role).read_text().strip(),
            m["host"],
            5432,
            "sediment",
            query=dict(
                sslmode="verify-full",
                sslrootcert=str(CONFIG / "ca.pem"),
                connect_timeout="5",
            ),
        )

    return database("sediment_migrator"), database("observer")


def telemetry(final=False, offsets=None):
    output = subprocess.check_output(
        [
            "ssh",
            "-F",
            "/run/sed543/ssh_config",
            "api",
            "cd /run/sed543/probe && /opt/sediment/.venv/bin/python /opt/sediment/sim/enterprise/worker_sample.py"
            + (" aggregate" if offsets is not None else " final" if final else ""),
        ],
        input=json.dumps(offsets).encode() if offsets is not None else None,
        timeout=120 if offsets is not None else 10,
    )
    return json.loads(output)


def observe(root, r, sample):
    stats = telemetry()
    sample["processes"] = stats["processes"]
    sample["api"] = {
        key: sum(p[key] for p in sample["processes"].values())
        for key in ("cpu_s", "rss")
    }
    used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    for name, value in (
        ("tree_bytes", used),
        (
            "tree_rss",
            sample["driver"]["rss"] + sample.get("coordinator", {}).get("rss", 0),
        ),
    ):
        key = "peak_" + name
        r[key] = max(r.get(key, 0), value)
        require(value <= r["limits"][name], "generator limit")


def measured_logs(before, after):
    workers = before["processes"].keys()
    require(
        workers == after["processes"].keys() == after["logs"].keys(), "worker changed"
    )
    result = {}
    for pid, log in after["logs"].items():
        start = before["offsets"].get(pid, 0)
        require(
            pid.isdecimal()
            and log.isascii()
            and 0 <= start <= len(log)
            and (start == 0 or log[start - 1] == "\n"),
            "worker log reset",
        )
        result[pid] = log[start:]
    return result
