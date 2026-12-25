# SPDX-License-Identifier: AGPL-3.0-or-later
"""Capture enrollment never distributes a credential with operator authority."""

import io
import json
import os
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from sediment_cli import capture as enrollment, cli
from sediment_cli import client as api_client

OPERATOR = "test-operator-token-3a7e-2f6c"
INGEST = "test-ingest-token-3a7e-9d21"


@pytest.mark.parametrize("capture,token", [(False, INGEST), (True, OPERATOR)])
def test_login_rejects_wrong_authority_without_overwriting_config(
    app_transport, monkeypatch, capsys, capture, token
):
    original = {
        "current": "https://testserver",
        "servers": {"https://testserver": {"token": OPERATOR}},
    }
    api_client.write_config(original)
    monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
    args = ["login", "https://testserver", "--with-token"]
    if capture:
        args.append("--capture")
    assert cli.main(args) == 1
    error = capsys.readouterr().err
    assert "authority" in error
    assert ("omit --capture" if capture else "use --capture") in error
    assert api_client.read_config() == original


def test_capture_login_preserves_operator_and_records_api_proof(
    app_transport, monkeypatch
):
    api_client.write_config(
        {"servers": {"https://testserver": {"token": OPERATOR, "note": "keep"}}}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(INGEST + "\n"))
    assert cli.main(["login", "https://testserver", "--capture", "--with-token"]) == 0
    entry = api_client.read_config()["servers"]["https://testserver"]
    assert entry["token"] == OPERATOR
    assert entry["note"] == "keep"
    assert entry["capture_token"] == INGEST
    assert entry["capture_authority"] == "ingest:client"
    assert entry["capture_client_id"] == "legacy"
    monkeypatch.setattr(sys, "stdin", io.StringIO(OPERATOR + "\n"))
    assert cli.main(["login", "https://testserver", "--with-token"]) == 0
    assert (
        api_client.read_config()["servers"]["https://testserver"]["capture_token"]
        == INGEST
    )


def test_operator_error_explains_required_login(app_transport, monkeypatch):
    monkeypatch.setenv("SEDIMENT_URL", "https://testserver")
    monkeypatch.setenv("SEDIMENT_SESSION_TOKEN", INGEST)
    with pytest.raises(api_client.ClientError, match="operator.*sediment login"):
        api_client.get_json("/v1/facts")


def configured_home(tmp_path, monkeypatch, entry):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SEDIMENT_URL", raising=False)
    monkeypatch.delenv("SEDIMENT_INGEST_TOKEN", raising=False)
    config = tmp_path / ".sediment/config.json"
    monkeypatch.setattr(api_client, "CONFIG_PATH", config)
    config.parent.mkdir()
    config.write_text(
        json.dumps(
            {
                "current": "https://sediment.example",
                "servers": {"https://sediment.example": entry},
            }
        )
    )
    return config


@pytest.mark.parametrize(
    "entry",
    [
        {"token": OPERATOR},
        {"token": OPERATOR, "capture_token": INGEST},
        {
            "capture_token": OPERATOR,
            "capture_authority": "operator",
            "capture_client_id": "operator",
        },
    ],
)
def test_install_refuses_unproven_or_operator_capture_credentials(
    tmp_path, monkeypatch, entry
):
    configured_home(tmp_path, monkeypatch, entry)
    monkeypatch.setenv("SEDIMENT_SESSION_TOKEN", OPERATOR)
    with pytest.raises(ValueError, match="login.*--capture"):
        enrollment.cmd_install_env(None)
    with pytest.raises(ValueError, match="login.*--capture"):
        enrollment._install_codex_profile("capture")
    assert not (tmp_path / ".sediment/env.sh").exists()


def test_install_uses_only_proven_ingest_in_shell_fish_and_codex(tmp_path, monkeypatch):
    configured_home(
        tmp_path,
        monkeypatch,
        {
            "token": OPERATOR,
            "capture_token": INGEST,
            "capture_authority": "ingest:client",
            "capture_client_id": "legacy",
        },
    )
    monkeypatch.setenv("SEDIMENT_SESSION_TOKEN", OPERATOR)
    enrollment.cmd_install_env(None)
    codex = enrollment._install_codex_profile("capture")
    for path in (
        tmp_path / ".sediment/env.sh",
        tmp_path / ".config/fish/conf.d/sediment.fish",
        codex,
    ):
        content = path.read_text()
        assert INGEST in content
        assert OPERATOR not in content
        assert path.stat().st_mode & 0o777 == 0o600
    codex_content = codex.read_text()
    assert 'endpoint = "https://sediment.example/v1/logs"' in codex_content
    assert "/v1/events" not in codex_content


@pytest.mark.parametrize(
    "authority",
    [
        "ingest:client",
        "ingest",
        "ingest:gateway",
        "ingest:ci",
        "ingest:compute",
        "operator",
        "retrieval",
        None,
    ],
)
def test_explicit_capture_override_requires_live_ingest_authority(
    tmp_path, monkeypatch, authority
):
    configured_home(tmp_path, monkeypatch, {"token": OPERATOR})

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/me"
            assert self.headers["Authorization"] == "Bearer explicit-ingest"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {"authority": authority, "client_id": "developer", "org_id": "org"}
                ).encode()
            )

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SEDIMENT_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("SEDIMENT_INGEST_TOKEN", "explicit-ingest")
    try:
        if authority == "ingest:client":
            enrollment.cmd_install_env(None)
            assert "explicit-ingest" in (tmp_path / ".sediment/env.sh").read_text()
        else:
            with pytest.raises(ValueError, match="ingest:client authority"):
                enrollment.cmd_install_env(None)
            assert not (tmp_path / ".sediment/env.sh").exists()
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_server_migrates_then_runs_only_runtime_database_authority(
    tmp_path, monkeypatch, capsys
):
    import sediment_core.postgres_roles as roles

    monkeypatch.setattr(
        os,
        "environ",
        {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("SEDIMENT_")
        },
    )
    migrator = (
        "postgresql+psycopg://sediment_migrator:migrator-secret@127.0.0.1:5432/"
        "evaluation"
    )
    runtime = (
        "postgresql+psycopg://sediment_runtime:runtime-secret@127.0.0.1:5432/evaluation"
    )
    monkeypatch.setenv("SEDIMENT_MIGRATOR_DATABASE_URL", migrator)
    monkeypatch.setenv("SEDIMENT_DATABASE_URL", runtime)
    monkeypatch.setenv("SEDIMENT_OPERATOR_PASSWORD", "unused-operator-secret")
    calls = []

    def migrate(*args, **kwargs):
        calls.append((args, kwargs))
        return True

    monkeypatch.setattr(roles, "migrate_database", migrate)
    monkeypatch.setattr(
        roles,
        "provision_database",
        lambda *a, **k: pytest.fail("provisioned an external database"),
    )
    environments = []
    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        types.SimpleNamespace(
            run=lambda *a, **k: environments.append(dict(os.environ))
        ),
    )
    root = tmp_path / "server"
    assert cli.main(["server", "--root", str(root)]) == 0
    values = cli._load_server_env(root / "server.env")
    names = (
        "SEDIMENT_OPERATOR_TOKEN",
        "SEDIMENT_API_BEARER_TOKEN",
        "SEDIMENT_GITHUB_WEBHOOK_SECRET",
    )
    assert len({values[name] for name in names}) == len(names)
    assert not any(name.endswith("_PASSWORD") for name in values)
    assert calls == [((migrator, roles.RoleNames()), {})]
    running = environments[0]
    assert running["SEDIMENT_DATABASE_URL"] == runtime
    for name in (
        "SEDIMENT_MIGRATOR_DATABASE_URL",
        "SEDIMENT_BOOTSTRAP_DATABASE_URL",
        "SEDIMENT_OPERATOR_PASSWORD",
    ):
        assert name not in running
    output = capsys.readouterr()
    for secret in (*(values[name] for name in names), "migrator-secret"):
        assert secret not in output.out + output.err
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "server.env").stat().st_mode & 0o777 == 0o600


def _identity_response(monkeypatch, body: bytes):
    monkeypatch.setattr(
        api_client,
        "_transport",
        httpx.MockTransport(lambda request: httpx.Response(200, content=body)),
    )


def test_doctor_requires_operator_authority_for_saved_read_credentials(
    tmp_path, monkeypatch
):
    configured_home(tmp_path, monkeypatch, {"token": INGEST})
    _identity_response(
        monkeypatch,
        json.dumps(
            {"org_id": "org", "authority": "ingest:client", "client_id": "legacy"}
        ).encode(),
    )
    finding = enrollment._doctor_server()
    assert finding[0] == enrollment.DOCTOR_FAIL
    assert "operator" in finding[2]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (None, None),
        (
            "0.2.0",
            "server version 0.2.0 differs from client {client}; install the "
            "server's version: uv tool install --python 3.12 --upgrade "
            "'sediment-cli==0.2.0'",
        ),
        (
            "0.2.0'; rm -rf ~; echo '",
            "server reported an unrecognized version; client is {client}. "
            "Install your deployment's release: uv tool install --python 3.12 "
            "--upgrade 'sediment-cli==<version>'",
        ),
    ],
    ids=["absent", "older-server", "shell-syntax"],
)
def test_doctor_names_the_servers_install_command(
    tmp_path, monkeypatch, version, expected
):
    from sediment_cli import __version__ as client

    configured_home(tmp_path, monkeypatch, {"token": OPERATOR})
    body = {"org_id": "org", "authority": "operator", "client_id": "operator"}
    if version is not None:
        body["version"] = version
    _identity_response(monkeypatch, json.dumps(body).encode())
    finding = enrollment._doctor_server()
    detail = "reachable, operator token valid (org org)"
    if expected is None:
        assert finding == (enrollment.DOCTOR_OK, finding[1], detail)
    else:
        assert finding == (
            enrollment.DOCTOR_INFO,
            finding[1],
            f"{detail}; {expected.format(client=client)}",
        )


@pytest.mark.parametrize(
    "body", [b"invalid private-response", b"x" * 8193], ids=["malformed", "oversized"]
)
def test_doctor_rejects_unreadable_identity_without_reproducing_response(
    tmp_path, monkeypatch, body
):
    configured_home(tmp_path, monkeypatch, {"token": OPERATOR})
    _identity_response(monkeypatch, body)
    finding = enrollment._doctor_server()
    assert finding[0] == enrollment.DOCTOR_FAIL
    assert "private-response" not in str(finding)


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("plural", [False, True])
def test_retrieval_credential_cannot_enroll_or_replace_operator_login(
    app_transport, monkeypatch, capsys, capture, plural
):
    from pydantic import SecretStr
    from sediment_api.config import settings

    token = "retrieval-test-token-long-enough"
    monkeypatch.setattr(settings, "retrieval_token", SecretStr(token))
    monkeypatch.setattr(
        settings, "retrieval_session_id", None if plural else "source-session"
    )
    monkeypatch.setattr(
        settings, "retrieval_session_ids", ("source-session",) if plural else None
    )
    original = {
        "current": "https://testserver",
        "servers": {"https://testserver": {"token": OPERATOR}},
    }
    api_client.write_config(original)
    monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
    args = ["login", "https://testserver", "--with-token"]
    if capture:
        args.append("--capture")
    assert cli.main(args) == 1
    assert "authority required" in capsys.readouterr().err
    assert api_client.read_config() == original


def test_capture_only_login_points_to_setup_not_operator_reads(
    app_transport, monkeypatch, capsys
):
    monkeypatch.delenv("SEDIMENT_DATABASE_URL", raising=False)
    monkeypatch.delenv("SEDIMENT_URL", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(INGEST + "\n"))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert (
        cli.main(
            ["login", "--server", "https://testserver", "--capture", "--with-token"]
        )
        == 0
    )
    login = capsys.readouterr()
    assert "install --help" in login.err
    assert "sediment facts" not in login.out + login.err
    assert cli.main(["facts"]) == 1
    failure = capsys.readouterr()
    assert "operator" in failure.err and "sediment doctor ." in failure.err
    assert INGEST not in login.out + login.err + failure.err


@pytest.mark.parametrize("stderr", ["redirected", "missing", "closed"])
def test_login_override_warning_stays_on_available_stderr(
    app_transport, monkeypatch, capsys, stderr
):
    monkeypatch.setenv("SEDIMENT_URL", "https://other.example")
    monkeypatch.setattr(sys, "stdin", io.StringIO(OPERATOR + "\n"))
    if stderr == "missing":
        monkeypatch.setattr(sys, "stderr", None)
    elif stderr == "closed":
        stream = io.StringIO()
        stream.close()
        monkeypatch.setattr(sys, "stderr", stream)
    assert cli.main(["login", "https://testserver", "--with-token"]) == 0
    assert api_client.read_config()["current"] == "https://testserver"
    output = capsys.readouterr()
    assert "logged in to https://testserver" in output.out
    assert "SEDIMENT_URL" not in output.out
    assert OPERATOR not in output.out + output.err
    if stderr == "redirected":
        assert "SEDIMENT_URL overrides this login" in output.err


@pytest.mark.parametrize(
    "damaged",
    [
        None,
        b'{"token":"private"',
        b'{"token":"private\xff"}',
        b"[]",
        b'{"servers":[]}',
        b'{"servers":{"x":{"token":"private"}},"servers":{}}',
    ],
)
def test_login_never_replaces_unreadable_config(
    app_transport, monkeypatch, capsys, damaged
):
    path = api_client.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    original = damaged or b'{"servers":{"x":{"token":"private"}}}'
    path.write_bytes(original)
    if damaged is None:
        read = type(path).read_text

        def unreadable(self, *args, **kwargs):
            if self == path:
                raise PermissionError("private")
            return read(self, *args, **kwargs)

        monkeypatch.setattr(type(path), "read_text", unreadable)
    monkeypatch.setattr(sys, "stdin", io.StringIO(OPERATOR + "\n"))
    assert cli.main(["login", "https://testserver", "--with-token"]) == 1
    assert path.read_bytes() == original
    error = capsys.readouterr().err
    assert "config.json" in error
    assert "private" not in error and OPERATOR not in error


@pytest.mark.parametrize(
    "scope", ["ingest:gateway", "ingest:ci", "ingest:compute", "ingest"]
)
def test_login_refuses_integration_or_unclassified_tokens_before_profile_write(
    tmp_path, monkeypatch, capsys, scope
):
    path = configured_home(tmp_path, monkeypatch, {"token": OPERATOR})
    original = path.read_bytes()
    _identity_response(
        monkeypatch,
        json.dumps(
            {"org_id": "org", "authority": scope, "client_id": "sender"}
        ).encode(),
    )
    token = "sensitive-integration-secret"
    monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
    assert (
        cli.main(["login", "https://sediment.example", "--capture", "--with-token"])
        == 1
    )
    assert path.read_bytes() == original
    output = capsys.readouterr()
    assert token not in output.out + output.err
