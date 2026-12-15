# SPDX-License-Identifier: AGPL-3.0-or-later
"""Prove decision-only Session accounting through native ingest and the CLI."""

import hashlib
import json
import os
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import httpx
from sediment_cli.local_postgres import managed_postgres
from sqlalchemy.engine import make_url

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
CLI = Path(sys.executable).with_name("sediment")
FEATURE = "model-report-history"


def save(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def unique_object(pairs):
    # A later duplicate must never mask a nonempty row list or a bad count.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def wait_ready(client, server, credentials):
    deadline = time.monotonic() + 30
    while server.poll() is None and time.monotonic() < deadline:
        try:
            response = client.get("/health", timeout=1)
        except httpx.HTTPError:
            time.sleep(0.2)
            continue
        health = response.json(object_pairs_hook=unique_object)
        if (
            response.status_code == 200
            and health["status"] == "ok"
            and isinstance(health["version"], str)
            and health["version"].strip()
            and credentials.stat().st_mode & 0o777 == 0o600
        ):
            return
        raise ValueError("unhealthy server")
    raise RuntimeError("server startup failed")


def report_fields(output):
    report = json.loads(output, object_pairs_hook=unique_object)
    skips = report["abandonment"]["derivation_skipped"]
    # Never persist unexpected model names or arbitrary strings from a failure.
    rows = report["rows"]
    if not isinstance(rows, list) or not isinstance(skips, dict):
        raise ValueError("invalid report")
    if any(type(count) is not int for count in skips.values()):
        raise ValueError("invalid skip count")
    if skips.keys() - {"session_commit_unobserved"}:
        raise ValueError("unexpected skip reason")
    return {
        "rows": [] if not rows else {"unexpected_count": len(rows)},
        "abandonment": {"derivation_skipped": skips},
    }


@contextmanager
def logged_in_server(home, bootstrap, manifest, log):
    port = str(manifest["port"])
    org = manifest["org"]
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "NO_COLOR": "1"}
    url = f"http://127.0.0.1:{port}"

    def run(*args, **settings):
        command = shlex.join(["sediment", *args])
        manifest["stage"] = args[0]
        print(command, file=log, flush=True)
        result = subprocess.run(
            [CLI, *args],
            cwd=home,
            env={**env, **settings},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        print("exit", result.returncode, file=log)
        result.check_returncode()
        return result.stdout

    passwords = {
        role: secrets.token_hex(24) for role in ("migrator", "runtime", "operator")
    }
    run(
        "db",
        "provision",
        SEDIMENT_BOOTSTRAP_DATABASE_URL=bootstrap,
        **{
            f"SEDIMENT_{role.upper()}_PASSWORD": value
            for role, value in passwords.items()
        },
    )

    def role_url(role):
        return (
            make_url(bootstrap)
            .set(username=f"sediment_{role}", password=passwords[role])
            .render_as_string(hide_password=False)
        )

    manifest["stage"] = "server"
    args = ["server", "--host", "127.0.0.1", "--port", port]
    server = subprocess.Popen(
        [CLI, *args],
        cwd=home,
        env={
            **env,
            "SEDIMENT_ORG_ID": org,
            # The SFT fixture's signed Push points to a local Git repository.
            "SEDIMENT_DEV_MODE": str(manifest["feature"] == "sft-export"),
            "SEDIMENT_DATABASE_URL": role_url("runtime"),
            "SEDIMENT_MIGRATOR_DATABASE_URL": role_url("migrator"),
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    try:
        manifest["server_pid"] = server.pid
        print("sediment", *args, file=log)
        credentials = home / ".sediment/server/server.env"
        with httpx.Client(base_url=url, trust_env=False) as client:
            wait_ready(client, server, credentials)
            print("GET /health 200 status=ok", file=log)
            run("login", url)
            yield run, client, credentials, role_url("operator")
            if server.poll() is not None:
                raise RuntimeError("server exited during verification")
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
            raise
        finally:
            print("sediment server exit", server.returncode, file=log)
    if server.returncode not in (0, -signal.SIGTERM):
        raise RuntimeError("server shutdown failed")


def post_decision(client, credentials, fixture, expected, log):
    token = dict(line.split("=", 1) for line in credentials.read_text().splitlines())[
        "SEDIMENT_API_BEARER_TOKEN"
    ]
    response = client.post(
        "/v1/events",
        content=fixture,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    print("POST /v1/events", response.status_code, file=log)
    if response.status_code != 200:
        raise ValueError("ingest failed")
    ingest = response.json(object_pairs_hook=unique_object)
    if (
        ingest != expected
        or type(ingest["stored"]) is not int
        or type(ingest["duplicates"]) is not int
    ):
        raise ValueError("unexpected ingest response")
    return ingest


def fact_counts(output, path):
    facts = {}
    for line in output.splitlines():
        fields = line.split()
        if fields and fields[0] in ("developer_decisions", "inference_calls"):
            table, total, visible = fields
            if table in facts:
                raise ValueError("duplicate fact count")
            facts[table] = {"total": int(total), "visible": int(visible)}
    path.write_text(
        "table total visible\n"
        + "".join(
            f"{table} {row['total']} {row['visible']}\n" for table, row in facts.items()
        )
    )
    return facts


def drive(home, bootstrap, evidence, manifest, comparison, log, fixture):
    org = manifest["org"]
    with logged_in_server(home, bootstrap, manifest, log) as (
        run,
        client,
        credentials,
        operator_url,
    ):
        manifest["stage"] = "ingest"
        ingest = post_decision(
            client, credentials, fixture, comparison["expected"]["ingest"], log
        )
        save(evidence / "ingest-response.json", ingest)
        facts = fact_counts(run("facts"), evidence / "facts.txt")
        actual = {"ingest": ingest, "facts": facts}
        for name, options in (("historical", []), ("windowed", ["--since-days", "1"])):
            output = run(
                "report",
                "model",
                "--org",
                org,
                "--json",
                *options,
                SEDIMENT_DATABASE_URL=operator_url,
            )
            actual[name] = report_fields(output)
            save(evidence / f"{name}.json", actual[name])
        manifest["stage"] = "comparison"
        comparison["actual"] = actual
        if actual != comparison["expected"]:
            raise ValueError("comparison failed")


def main(revision, port, feature=FEATURE, journey=drive):
    started = time.monotonic()
    root = Path("/tmp/sediment-verify-evidence")
    root.mkdir(mode=0o700, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix=feature + "-", dir=root))
    print(evidence, flush=True)
    manifest = {
        "feature": feature,
        "entry_point": f".skills/verify-sediment/bin/prove {feature}",
        "revision": revision,
        "org": "verify-" + secrets.token_hex(8),
        "port": int(port),
        "stage": "setup",
        "exit_code": 1,
    }
    comparison = {"passed": False}
    try:
        fixture = (FIXTURES / f"{feature}.json").read_bytes()
        manifest["fixture_sha256"] = hashlib.sha256(fixture).hexdigest()
        comparison["expected"] = json.loads(
            (FIXTURES / f"{feature}.expected.json").read_text(),
            object_pairs_hook=unique_object,
        )
        with (
            tempfile.TemporaryDirectory(
                prefix="sediment-verify-", dir="/tmp"
            ) as directory,
            (evidence / "commands.log").open("w") as log,
        ):
            home = Path(directory)
            manifest["home"] = directory
            with (
                redirect_stdout(sys.stderr),
                managed_postgres(home, secrets.token_hex(24)) as bootstrap,
            ):
                manifest["postgres_pid"] = int(
                    (home / "postgres/postmaster.pid").read_text().splitlines()[0]
                )
                journey(home, bootstrap, evidence, manifest, comparison, log, fixture)
                manifest["stage"] = "cleanup"
        if not (evidence / "commands.log").stat().st_size:
            raise ValueError("missing transcript")
        comparison["passed"] = True
        manifest.update(stage="complete", exit_code=0)
    except (Exception, KeyboardInterrupt) as error:
        print(
            f"{feature} failed at {manifest['stage']} ({type(error).__name__})",
            file=sys.stderr,
        )
    finally:
        manifest["seconds"] = round(time.monotonic() - started, 3)
        save(evidence / "assertions.json", comparison)
        save(evidence / "manifest.json", manifest)
    return manifest["exit_code"]


def interrupt(signum, frame):
    raise KeyboardInterrupt


def entry_point(journey):
    # libpq can redirect even an explicit loopback URL via PGHOSTADDR.
    for key in list(os.environ):
        if key.startswith(("PG", "SEDIMENT_")):
            del os.environ[key]
    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main(*sys.argv[1:], journey=journey))


if __name__ == "__main__":
    entry_point(drive)
