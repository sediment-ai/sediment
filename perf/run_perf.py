# SPDX-License-Identifier: AGPL-3.0-or-later
"""Production-mode API launcher for contract lock and k6 load tests."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]

OPERATOR_TOKEN = "sediment-perf-operator-token-0001"
RETRIEVAL_TOKEN = "sediment-perf-retrieval-token-0002"
INGEST_TOKEN = "sediment-perf-ingest-token-0003"
WEBHOOK_SECRET = "sediment-perf-webhook-secret-0004"

MIGRATOR_PASS = "sediment-perf-migrator-pass-0001"
RUNTIME_PASS = "sediment-perf-runtime-pass-0002"
OPERATOR_DB_PASS = "sediment-perf-operator-pass-0003"


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def _provision_roles(database_url: str) -> str:
    env = {
        **os.environ,
        "SEDIMENT_BOOTSTRAP_DATABASE_URL": database_url,
        "SEDIMENT_MIGRATOR_PASSWORD": MIGRATOR_PASS,
        "SEDIMENT_RUNTIME_PASSWORD": RUNTIME_PASS,
        "SEDIMENT_OPERATOR_PASSWORD": OPERATOR_DB_PASS,
    }
    sediment_bin = str(Path(sys.executable).parent / "sediment")
    subprocess.run(
        [sediment_bin, "db", "provision"],
        cwd=ROOT,
        env=env,
        check=True,
    )
    parsed = make_url(database_url)
    return parsed.set(
        username="sediment_runtime", password=RUNTIME_PASS
    ).render_as_string(hide_password=False)


def _api_env(runtime_db_url: str, manifest: dict[str, object]) -> dict[str, str]:
    grant_ids = manifest["grant_session_ids"]
    return {
        **os.environ,
        "SEDIMENT_DATABASE_URL": runtime_db_url,
        "SEDIMENT_ORG_ID": str(manifest["org_id"]),
        "SEDIMENT_OPERATOR_TOKEN": OPERATOR_TOKEN,
        "SEDIMENT_RETRIEVAL_TOKEN": RETRIEVAL_TOKEN,
        "SEDIMENT_RETRIEVAL_SESSION_IDS": json.dumps(grant_ids),
        "SEDIMENT_INGEST_TOKENS": json.dumps({"perf-client": INGEST_TOKEN}),
        "SEDIMENT_GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "SEDIMENT_ALLOWED_CLONE_HOSTS": json.dumps(["github.com"]),
        "SEDIMENT_ENABLE_DOCS": "false",
        "SEDIMENT_DEV_MODE": "false",
    }


def _wait_health(base_url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=2.0)
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"API failed to become healthy at {base_url}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Sediment API perf harness.")
    parser.add_argument(
        "--database-url",
        default="postgresql+psycopg://postgres@127.0.0.1:55432/sediment_perf",
    )
    parser.add_argument("--runtime-database-url", default=None)
    parser.add_argument("--provision", action="store_true")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--manifest", default="perf/manifest.json")
    parser.add_argument("--lock-file", default="perf/contract_snapshot.json.gz")
    parser.add_argument("--verify-contract", action="store_true")
    parser.add_argument("--contract-concurrency", type=int, default=1)
    parser.add_argument("--load-test", action="store_true")
    parser.add_argument("--summary-out", default=None)
    parser.add_argument("--endpoint-duration", type=int, default=8)
    parser.add_argument("--mixed-duration", type=int, default=15)
    parser.add_argument("--control-run", action="store_true")
    parser.add_argument("--api-log", default="/tmp/sediment_perf_api.log")
    args = parser.parse_args()

    if args.control_run and not args.summary_out:
        parser.error("control measurements require a summary")
    manifest = json.loads(Path(args.manifest).read_text())
    if args.runtime_database_url:
        runtime_db_url = args.runtime_database_url
    elif args.provision:
        runtime_db_url = _provision_roles(args.database_url)
    else:
        parsed = make_url(args.database_url)
        runtime_db_url = parsed.set(
            username="sediment_runtime", password=RUNTIME_PASS
        ).render_as_string(hide_password=False)

    if make_url(runtime_db_url).host != "127.0.0.1":
        parser.error("benchmarks require a disposable loopback database")
    base_url = f"http://127.0.0.1:{args.port}"
    api_env = _api_env(runtime_db_url, manifest)
    log_path = Path(args.api_log)
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "sediment_api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
            ],
            cwd=ROOT,
            env=api_env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            _wait_health(base_url)
            if args.verify_contract:
                subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "perf" / "contract_lock.py"),
                        "--verify",
                        "--base-url",
                        base_url,
                        "--manifest",
                        args.manifest,
                        "--lock-file",
                        args.lock_file,
                        "--concurrency",
                        str(args.contract_concurrency),
                        "--operator-token",
                        OPERATOR_TOKEN,
                        "--retrieval-token",
                        RETRIEVAL_TOKEN,
                        "--ingest-token",
                        INGEST_TOKEN,
                    ],
                    cwd=ROOT,
                    check=True,
                )
            if args.load_test:
                k6_env = {
                    **os.environ,
                    "BASE_URL": base_url,
                    "OPERATOR_TOKEN": OPERATOR_TOKEN,
                    "RETRIEVAL_TOKEN": RETRIEVAL_TOKEN,
                    "INGEST_TOKEN": INGEST_TOKEN,
                    "MANIFEST_PATH": str((ROOT / args.manifest).resolve()),
                    "ENDPOINT_DURATION_S": str(args.endpoint_duration),
                    "MIXED_DURATION_S": str(args.mixed_duration),
                }
                if args.summary_out:
                    k6_env["SUMMARY_OUT"] = str(Path(args.summary_out).resolve())
                load = subprocess.run(
                    ["k6", "run", "--quiet", str(ROOT / "perf" / "load_test.js")],
                    cwd=ROOT,
                    env=k6_env,
                )
                # Preserve overload measurements on the comparison revision only.
                # The gate still requires complete, successful candidate runs.
                if not (args.control_run and load.returncode == 99):
                    load.check_returncode()
        except Exception:
            if proc.poll() is not None:
                print(log_path.read_text(errors="replace"), file=sys.stderr)
            raise
        finally:
            _stop_process(proc)


if __name__ == "__main__":
    main()
