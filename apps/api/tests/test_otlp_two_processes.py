# SPDX-License-Identifier: AGPL-3.0-or-later
"""Split tool exports across two API processes on one PostgreSQL database."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from sediment_core import FactStore
from sediment_core.postgres_engine import create_postgres_engine
from sediment_derive import read_developer_decisions

TOKEN = "test-ingest-token-3a7e-9d21"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# One entry above this size, or this many entries, overflowed the old cache.
OLD_ENTRY_BYTES = 512 * 1024
OLD_ENTRIES = 2048


class Process:
    """One API process that a test can stop and start again."""

    def __init__(self, database_url, home) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.log = home / f"api-{self.port}.log"
        self.environment = {
            **{k: v for k, v in os.environ.items() if not k.startswith("SEDIMENT_")},
            "HOME": str(home),
            "SEDIMENT_ORG_ID": "acme",
            "SEDIMENT_DEV_MODE": "true",
            "SEDIMENT_DATABASE_URL": database_url,
            "SEDIMENT_API_BEARER_TOKEN": TOKEN,
            "SEDIMENT_OPERATOR_TOKEN": "test-operator-token-3a7e-2f6c",
            "SEDIMENT_GITHUB_WEBHOOK_SECRET": "test-webhook-secret-3a7e-51c8",
        }
        self.start()

    def start(self) -> None:
        with self.log.open("a") as log:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "sediment_api.main:app",
                    "--port",
                    str(self.port),
                ],
                cwd=self.log.parent,
                env=self.environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 60
        while True:
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/health").is_success:
                    return
            except httpx.HTTPError:
                pass
            if self.process.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f"the API did not serve:\n{self.log.read_text()}")
            time.sleep(0.1)

    def stop(self) -> None:
        # No shutdown hook may be needed to keep an acknowledged half.
        self.process.kill()
        self.process.wait(timeout=20)

    def send(self, *records) -> None:
        response = httpx.post(
            f"http://127.0.0.1:{self.port}/v1/logs",
            json=export(*records),
            headers=AUTH,
            timeout=60,
        )
        assert (response.status_code, response.json()) == (200, {})


def export(*records):
    user = [{"key": "user.id", "value": {"stringValue": "dev"}}]
    return {
        "resourceLogs": [
            {
                "resource": {"attributes": user},
                "scopeLogs": [{"logRecords": list(records)}],
            }
        ]
    }


def record(at, call, **attributes):
    values = {"conversation.id": "s1", "call_id": call, **attributes}
    return {
        "observedTimeUnixNano": str(1_783_542_925_000_000_000 + at),
        "attributes": [
            {"key": key, "value": {"stringValue": value}}
            for key, value in values.items()
        ],
    }


def halves(call, *files, tool="exec_command", at=0):
    patch = "\n".join(
        ["*** Begin Patch", *(f"*** Add File: {f}\n+x" for f in files), "*** End Patch"]
    )
    arguments = (
        json.dumps({"cmd": f"apply_patch <<'EOF'\n{patch}\nEOF"})
        if tool == "exec_command"
        else patch
    )
    return (
        record(
            at,
            call,
            **{"event.name": "codex.tool_decision"},
            tool_name=tool,
            decision="approved",
            source="User",
        ),
        record(
            at + 5,
            call,
            **{"event.name": "codex.tool_result"},
            tool_name=tool,
            arguments=arguments,
        ),
    )


def decisions(store):
    return [
        item.model_dump(exclude={"captured_at"})
        for item in read_developer_decisions(store, "acme").decisions
    ]


@pytest.fixture
def replicas(postgres_database_factory, tmp_path):
    url = postgres_database_factory()
    engine = create_postgres_engine(url)
    running = []
    try:
        for _ in range(2):
            running.append(Process(url, tmp_path))
        yield *running, FactStore(engine)
    finally:
        for process in running:
            process.stop()
        engine.dispose()


@pytest.mark.parametrize("decision_first", [True, False])
def test_a_restart_between_halves_matches_one_complete_export(
    replicas, postgres_store, decision_first
):
    first, second, store = replicas
    # The large patch and the calls in between pass both limits of the old cache.
    large = "x" * OLD_ENTRY_BYTES
    calls = [
        halves("shell", "a.py", "b.py"),
        halves("patch", "c.py", f"{large}.py", tool="apply_patch", at=100),
    ]
    others = [
        half
        for n in range(OLD_ENTRIES + 1)
        for half in halves(f"other-{n}", "d.py", at=200 + n)[: 1 + n % 2]
    ]
    order = calls if decision_first else [call[::-1] for call in calls]
    first.send(*(call[0] for call in order))
    first.stop()
    second.send(*others)
    second.send(*(call[1] for call in order))
    first.start()

    # A single complete export, translated and stored by one process.
    from sediment_capture import parse_otlp_logs

    everything = export(*(half for call in calls for half in call), *others)
    capture = parse_otlp_logs(everything, org_id="acme", client_id="legacy")
    postgres_store.store_session_facts(capture.tool_call_observations)
    expected = decisions(postgres_store)
    assert {row["file_path"] for row in expected if row["call_ref_id"] == "shell"} == {
        "a.py",
        "b.py",
    }
    assert decisions(store) == expected

    # Any process can take a redelivery, even at the same moment.
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda n: (first, second)[n % 2].send(*calls[n // 2 % 2]), range(16)
            )
        )
    assert decisions(store) == expected
