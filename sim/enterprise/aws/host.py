# SPDX-License-Identifier: AGPL-3.0-or-later
"""Entrypoints for the two private hosts. Read secrets only on stdin."""

import json
import os
import secrets
import sys
import time
from types import SimpleNamespace

import psutil
from sqlalchemy import URL, create_engine

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, "/opt/sediment")

from sim.capacity_capture import ORG
from sim.enterprise.remote import CONFIG, target
from sim.enterprise.aws.guard import check


def main():
    for key in list(os.environ):
        if key.startswith(("PG", "SEDIMENT_", "UVICORN_")):
            del os.environ[key]
    role = sys.argv[1]
    data = json.load(sys.stdin)
    m = data["manifest"]
    workers, size, overflow = m["pools"]
    if m.get("cohort") is not None:
        from sim.enterprise.day import options

        check(m["cohort"] in ("day", "qualification"), "unsupported remote cohort")
        config = options(m["cohort"])
    else:
        config = SimpleNamespace(
            cohort=m.get("cohort"),
            workers=workers,
            pool_size=size,
            overflow=overflow,
            mode="mixed",
            kill_worker=False,
            interrupt=False,
            recovery=False,
            duration=1,
            setup=120,
        )
    target(config, m, time.time())
    check(
        any(
            a.address == m[role]
            for group in psutil.net_if_addrs().values()
            for a in group
        ),
        "unexpected host",
    )

    def url(user, password):
        return URL.create(
            "postgresql+psycopg",
            user,
            password,
            m["host"],
            5432,
            "sediment",
            query={"sslmode": "verify-full", "sslrootcert": str(CONFIG / "ca.pem")},
        ).render_as_string(hide_password=False)

    os.umask(0o077)
    if role == "api":
        if m.get("cohort"):
            import resource

            resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024**2, 128 * 1024**2))
        os.chdir(CONFIG / "probe")
        check(not list((CONFIG / "probe").iterdir()), "old probe")
        (CONFIG / "probe" / "measuring").touch()
        os.environ.update(
            SEDIMENT_DATABASE_URL=url("sediment_runtime", data["runtime"]),
            SEDIMENT_ORG_ID=ORG,
            SEDIMENT_INGEST_TOKENS=json.dumps(
                {"gateway": {"scope": "ingest:gateway", "token": data["token"]}}
            ),
            SEDIMENT_OPERATOR_TOKEN=secrets.token_hex(32),
            SEDIMENT_GITHUB_WEBHOOK_SECRET=secrets.token_hex(32),
            SEDIMENT_API_POOL_SIZE=str(size),
            SEDIMENT_API_MAX_OVERFLOW=str(overflow),
        )
        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "uvicorn",
                "sim.enterprise.probe:observed",
                "--app-dir",
                "/opt/sediment",
                "--workers",
                str(workers),
                "--host",
                "127.0.0.1",
                "--port",
                "18080",
                "--no-access-log",
            ],
        )
    check(role == "generator", "wrong role")
    check(
        not any(
            (CONFIG / name).exists()
            for name in ("manifest.json", "token", "sediment_migrator", "observer")
        ),
        "generator already provisioned",
    )
    from sediment_core.postgres_roles import provision_database

    admin = url("provisioner", data["admin"])
    engine = create_engine(admin)
    with engine.begin() as c:
        check(
            c.exec_driver_sql(
                "select current_user='provisioner' and current_database()='sediment' and current_setting('server_version_num')::int/10000=17 and not exists(select from pg_tables where schemaname='public') and not exists(select from pg_roles where rolname like 'sediment_%%') and (select ssl from pg_stat_ssl where pid=pg_backend_pid())"
            ).scalar(),
            "database not fresh",
        )
    migrator = secrets.token_hex(32)
    observer = secrets.token_hex(32)
    provision_database(
        admin,
        migrator_password=migrator,
        runtime_password=data["runtime"],
        operator_password=secrets.token_hex(32),
    )
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE ROLE observer LOGIN PASSWORD '{observer}'")
        c.exec_driver_sql("GRANT CONNECT ON DATABASE sediment TO observer")
        c.exec_driver_sql("GRANT pg_read_all_stats TO observer")
    for name, value in dict(
        token=data["token"], sediment_migrator=migrator, observer=observer
    ).items():
        with (CONFIG / name).open("x") as f:
            f.write(value)
    with (CONFIG / "manifest.json").open("x") as f:
        json.dump(m, f)
    for name in ("token", "sediment_migrator", "observer", "manifest.json"):
        path = CONFIG / name
        path.chmod(0o440)
        os.chown(path, 0, int(os.environ["SUDO_GID"]))


if __name__ == "__main__":
    main()
