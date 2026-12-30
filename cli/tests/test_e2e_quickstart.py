# SPDX-License-Identifier: AGPL-3.0-or-later
"""The four-command quickstart as a regression test.

Subprocess ``sediment server`` on an ephemeral port → ``login`` → ``install``
into a scratch repo → replay a frozen Claude Code tool_decision fixture into
``/v1/logs`` → ``sediment facts`` (remote) shows the decision. This is the
test that would have caught both 2026-08-13 getting-started bugs (the
README's missing OTEL_LOGS_EXPORTER and the hook path rot)."""

from __future__ import annotations

import io
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from gitfixtures import run_git
from sqlalchemy.engine import make_url

import sediment_cli.client as api_client
from sediment_cli import cli

FIXTURE = (
    Path(__file__).parents[2]
    / "packages"
    / "capture"
    / "tests"
    / "fixtures"
    / "otlp"
    / "claude_code"
    / "tool_decision_accept_user.json"
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def quickstart_server(tmp_path, postgres_database_url):
    """A real ``sediment server`` subprocess, storing where the quickstart
    says it does: the default ``~/.sediment/server`` under a scratch HOME.
    No ``--root``, so the default the doc relies on is the one exercised."""
    port = _free_port()
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("SEDIMENT_")}
    env["HOME"] = str(home)
    # Provision once as the administrator; the server then migrates as the
    # migrator and serves as the runtime role (ADR 0027).
    passwords = {
        role: secrets.token_hex(16) for role in ("migrator", "runtime", "operator")
    }
    subprocess.run(
        [sys.executable, "-m", "sediment_cli.cli", "db", "provision"],
        cwd=tmp_path,
        env={
            **env,
            "SEDIMENT_BOOTSTRAP_DATABASE_URL": postgres_database_url,
            **{
                f"SEDIMENT_{role.upper()}_PASSWORD": value
                for role, value in passwords.items()
            },
        },
        check=True,
        capture_output=True,
    )
    for variable, role in (
        ("SEDIMENT_MIGRATOR_DATABASE_URL", "migrator"),
        ("SEDIMENT_DATABASE_URL", "runtime"),
    ):
        env[variable] = (
            make_url(postgres_database_url)
            .set(username=f"sediment_{role}", password=passwords[role])
            .render_as_string(hide_password=False)
        )
    proc = subprocess.Popen(
        [sys.executable, "-m", "sediment_cli.cli", "server", "--port", str(port)],
        cwd=tmp_path,  # a stray checkout .env must not leak into Settings
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if proc.poll() is not None or time.monotonic() > deadline:
                out = proc.stdout.read() if proc.stdout else ""
                pytest.fail(f"server did not come up:\n{out}")
            time.sleep(0.2)
        server_env = home / ".sediment" / "server" / "server.env"
        token = dict(
            line.split("=", 1) for line in server_env.read_text().splitlines()
        )["SEDIMENT_API_BEARER_TOKEN"]
        yield url, token, home, postgres_database_url, passwords
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture()
def installed_repo(quickstart_server, isolated_hook_paths, monkeypatch, capsys):
    url, _, home, *_ = quickstart_server
    for name in list(os.environ):
        if name.startswith("SEDIMENT_"):
            monkeypatch.delenv(name)

    # sediment login — against the real subprocess server, exactly as
    # docs/quickstart.md §3 spells it: the bare loopback URL, nothing
    # piped. The prompt is trapped; reaching it means the documented step
    # still asks a question.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(api_client, "CONFIG_PATH", home / ".sediment" / "config.json")
    monkeypatch.setattr(api_client, "_transport", None)
    monkeypatch.setattr(cli, "_prompt_token", lambda: pytest.fail("prompted"))
    assert cli.main(["login", url]) == 0
    assert "logged in" in capsys.readouterr().out

    # sediment install — a scratch repo; agent hooks + env land in fake HOME.
    repo = home / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "--template=")
    hooks = run_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    assert Path(hooks.strip()) == repo.resolve() / ".git/hooks"
    (home / ".claude").mkdir()  # "agent present" — install wires it
    assert cli.main(["install", str(repo)]) == 0
    assert (repo / ".git/hooks/post-commit").exists()
    return repo


def test_closed_stderr_preserves_login_reads_and_replay(quickstart_server):
    url, _, home, *_ = quickstart_server

    def run(*args, **env):
        return subprocess.run(
            [
                "/bin/sh",
                "-c",
                'exec "$@" 2>&-',
                "sh",
                Path(sys.executable).with_name("sediment"),
                *args,
            ],
            cwd=home,
            env={"HOME": str(home), "PATH": os.environ["PATH"], **env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        ).stdout

    login = run("login", url, SEDIMENT_URL="https://other.example")
    assert "logged in" in login
    assert "SEDIMENT_URL" not in login
    assert json.loads((home / ".sediment/config.json").read_text())["current"] == url
    assert run("login", url) == login
    assert "quarantine_revision: 0" in run("facts")
    queue = home / "empty"
    queue.mkdir(mode=0o700)
    assert json.loads(run("delivery", "replay", "--directory", queue))["attempted"] == 0


def test_quickstart_end_to_end(quickstart_server, installed_repo, tmp_path, capsys):
    url, token, home, bootstrap_url, passwords = quickstart_server
    env_sh = (home / ".sediment" / "env.sh").read_text()
    assert "OTEL_LOGS_EXPORTER=otlp" in env_sh
    assert f"OTEL_EXPORTER_OTLP_ENDPOINT={url}" in env_sh
    identities = cli._load_server_env(home / ".sediment/server/server.env")
    assert token in env_sh
    assert identities["SEDIMENT_OPERATOR_TOKEN"] not in env_sh
    login = api_client.read_config()["servers"][url]
    assert login["authority"] == "operator"
    assert login["capture_authority"] == "ingest:client"
    assert (
        httpx.get(
            f"{url}/v1/facts", headers={"Authorization": f"Bearer {token}"}
        ).status_code
        == 403
    )

    # A wired agent's decision lands: replay the frozen wire fixture.
    payload = json.loads(FIXTURE.read_text())
    resp = httpx.post(
        f"{url}/v1/logs",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    assert resp.status_code == 200

    # sediment facts — remote, via the stored login.
    assert cli.main(["facts"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if "tool_call_observations" in line)
    # The fixture holds the verdict and its result.
    assert row.split() == ["tool_call_observations", "2", "2"]

    # The Compose operator command needs database/org settings only. The
    # operator role that provisioning created has quarantine read authority.
    from sqlalchemy.engine import make_url

    operator_url = (
        make_url(bootstrap_url)
        .set(username="sediment_operator", password=passwords["operator"])
        .render_as_string(hide_password=False)
    )
    operator_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("SEDIMENT_")
    }
    operator_env.update(SEDIMENT_DATABASE_URL=operator_url, SEDIMENT_ORG_ID="default")
    result = subprocess.run(
        [sys.executable, "-m", "sediment_cli.cli", "quarantine-log"],
        cwd=tmp_path,
        env=operator_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "0 rows" in result.stdout


def test_post_commit_persists_session_for_new_head(installed_repo, monkeypatch):
    repo = installed_repo
    run_git(repo, "config", "sediment.repo", "acme/billing")
    run_git(repo, "config", "sediment.repositoryProvider", "github")
    run_git(repo, "config", "sediment.repositoryHost", "github.com")
    run_git(repo, "config", "sediment.repositoryId", "101")
    session = "verify-stamp"
    payload = json.dumps({"session_id": session, "cwd": str(repo)})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert cli.main(["mark", "--tool", "codex"]) == 0
    marker = repo / ".git/sediment-sessions"
    assert json.loads(marker.read_text())["session_id"] == session

    run_git(
        repo,
        "-c",
        "user.name=Verify",
        "-c",
        "user.email=verify@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "verify",
    )
    head = run_git(repo, "rev-parse", "HEAD").strip()
    assert not marker.exists()

    result = api_client.get_json(
        f"/query/commit/{head}?repository_provider=github&repository_host=github.com&repository_id=101"
    )
    assert result["commit_sha"] == head
    [observed_repo] = result["repos"]
    assert observed_repo["repo"] == "acme/billing"
    assert observed_repo["repository_identity"] == {
        "provider": "github",
        "host": "github.com",
        "repository_id": "101",
    }
    [observed] = observed_repo["observed_sessions"]
    assert observed["session_id"] == session
    [observation_id] = observed["session_commit_observation_ids"]
    assert observation_id
