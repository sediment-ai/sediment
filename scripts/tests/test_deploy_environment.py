# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private deployment settings and the Compose configuration they produce."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from scripts import create_deploy_env as creator

ROOT = Path(__file__).resolve().parents[2]


def test_secrets_are_private_distinct_and_capture_authority_is_named(
    tmp_path, monkeypatch
):
    path = tmp_path / ".env"
    original = os.fdopen

    def checked_fdopen(fd, *args, **kwargs):
        assert os.fstat(fd).st_mode & 0o777 == 0o600
        assert os.fstat(fd).st_size == 0
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(creator.os, "fdopen", checked_fdopen)
    old = os.umask(0)
    try:
        creator.create_environment(path)
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o600
    values = dotenv_values(path)
    names = [
        "POSTGRES_PASSWORD",
        "SEDIMENT_MIGRATOR_PASSWORD",
        "SEDIMENT_RUNTIME_PASSWORD",
        "SEDIMENT_OPERATOR_PASSWORD",
        "SEDIMENT_OPERATOR_TOKEN",
        "SEDIMENT_GATEWAY_INGEST_TOKEN",
        "SEDIMENT_GITHUB_WEBHOOK_SECRET",
        "LITELLM_MASTER_KEY",
    ]
    secrets = [values[name] for name in names]
    assert len(set(secrets)) == len(secrets)
    assert all(len(secret) >= 64 for secret in secrets)
    grants = json.loads(values["SEDIMENT_INGEST_TOKENS"])
    assert {k: v["scope"] for k, v in grants.items()} == {
        k: f"ingest:{k}" for k in ("gateway", "ci", "compute")
    }
    assert grants["gateway"]["token"] == values["SEDIMENT_GATEWAY_INGEST_TOKEN"]
    assert values["SEDIMENT_OPERATOR_TOKEN"] not in values["SEDIMENT_INGEST_TOKENS"]
    assert values["SEDIMENT_API_BEARER_TOKEN"] == ""


def test_existing_file_and_symlink_are_never_overwritten(tmp_path):
    target = tmp_path / "existing"
    target.write_text("retained")
    with pytest.raises(FileExistsError):
        creator.create_environment(target)
    link = tmp_path / ".env"
    link.symlink_to(target)
    with pytest.raises(FileExistsError):
        creator.create_environment(link)
    assert target.read_text() == "retained"


def test_shared_writable_parent_is_rejected(tmp_path):
    tmp_path.chmod(0o777)
    try:
        with pytest.raises(PermissionError, match="chmod go-w"):
            creator.create_environment(tmp_path / ".env")
        assert not (tmp_path / ".env").exists()
    finally:
        tmp_path.chmod(0o700)


def test_named_clients_can_enroll_from_a_generated_environment(tmp_path):
    path = tmp_path / ".env"
    result = subprocess.run(
        [
            sys.executable,
            "-S",  # Deployment generation must work without workspace dependencies.
            str(ROOT / "scripts/create_deploy_env.py"),
            "--output",
            str(path),
            "--ingest-client",
            "alice-laptop",
            "--ingest-client",
            "bob.desktop",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    values = dotenv_values(path)
    clients = json.loads(values["SEDIMENT_INGEST_TOKENS"])
    assert set(clients) == {"gateway", "ci", "compute", "alice-laptop", "bob.desktop"}
    assert clients["alice-laptop"]["scope"] == "ingest:client"
    tokens = [grant["token"] for grant in clients.values()]
    assert len(set(tokens)) == 5
    assert all(len(token) == 64 for token in tokens)
    assert values["SEDIMENT_OPERATOR_TOKEN"] not in tokens
    assert all(token not in result.stdout + result.stderr for token in tokens)
    assert path.stat().st_mode & 0o777 == 0o600
    # Import the server's eager Settings singleton in a separate process so
    # this generated deployment cannot become another test's configuration.
    validation = subprocess.run(
        [
            sys.executable,
            "-c",
            "from sediment_api.config import settings; "
            "assert not settings.validate_production_security()",
        ],
        cwd=tmp_path,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("SEDIMENT_")},
            "SEDIMENT_DATABASE_URL": "postgresql+psycopg://runtime@localhost/sediment",
        },
        capture_output=True,
        text=True,
    )
    assert validation.returncode == 0, validation.stderr


@pytest.mark.parametrize(
    "clients",
    [
        ("operator",),
        ("legacy",),
        ("retrieval",),
        ("gateway",),
        ("ci",),
        ("compute",),
        ("alice", "alice"),
        ("",),
        ("a" * 65,),
        ("alice\nSEDIMENT_DEV_MODE=true",),
        ("${TOKEN}",),
    ],
)
def test_invalid_client_names_leave_no_environment_file(tmp_path, clients):
    path = tmp_path / ".env"
    with pytest.raises(ValueError, match="client"):
        creator.create_environment(path, ingest_clients=clients)
    assert not path.exists()


def test_pilot_environment_selects_complete_stack_and_records_source(tmp_path):
    path = tmp_path / ".env"
    creator.create_environment(
        path,
        domain="sediment.example.com",
        email="pilot+ops@example.com",
        provider_key="sk-ant-test-only-12345678901234567890",
        ingest_clients=("alice-laptop",),
    )
    values = dotenv_values(path)
    assert set(json.loads(values["SEDIMENT_INGEST_TOKENS"])) == {
        "gateway",
        "ci",
        "compute",
        "alice-laptop",
    }
    assert values["COMPOSE_PROFILES"] == "https"
    assert values["SEDIMENT_DOMAIN"] == "sediment.example.com"
    assert values["SEDIMENT_ACME_EMAIL"] == "pilot+ops@example.com"
    assert values["ANTHROPIC_API_KEY"] == "sk-ant-test-only-12345678901234567890"
    assert len(values["SEDIMENT_SOURCE_REVISION"]) == 40
    assert len(values["SEDIMENT_SOURCE_DIGEST"]) == 64
    assert values["SEDIMENT_DELIVERY_DIR"] == ""
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "domain",
    [
        "localhost",
        "127.0.0.1",
        "https://sediment.example.com",
        "sediment.example.com/path",
        "*.example.com",
        "bad_name.example.com",
        "-bad.example.com",
        "example.com:443",
        "example.com\nOTHER=value",
        "{{env}}.example.com",
        "example.local",
        "a" * 64 + ".com",
    ],
)
def test_pilot_rejects_invalid_domain_without_creating_file(tmp_path, domain):
    path = tmp_path / ".env"
    with pytest.raises(ValueError, match="hostname"):
        creator.create_environment(
            path,
            domain=domain,
            email="ops@example.com",
            provider_key="sk-ant-test-only-12345678901234567890",
        )
    assert not path.exists()


@pytest.mark.parametrize(
    ("email", "provider_key"),
    [
        ("", "sk-ant-test-only-12345678901234567890"),
        ("ops@example.com\nOTHER=value", "sk-ant-test-only-12345678901234567890"),
        ("ops@example.com", ""),
        ("ops@example.com", "secret\nOTHER=value"),
        ("ops@example.com", "sk-ant-${EXPANDED}-12345678901234567890"),
    ],
)
def test_pilot_rejects_invalid_inputs_without_exposing_them(
    tmp_path, email, provider_key
):
    with pytest.raises(ValueError) as exc:
        creator.create_environment(
            tmp_path / ".env",
            domain="sediment.example.com",
            email=email,
            provider_key=provider_key,
        )
    assert "OTHER=value" not in str(exc.value)
    if provider_key:
        assert provider_key not in str(exc.value)
    assert not (tmp_path / ".env").exists()


def test_pilot_noninteractive_setup_does_not_echo_a_secret(tmp_path):
    secret = "sk-ant-noninteractive-12345678901234567890"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/create_deploy_env.py"),
            "--domain",
            "sediment.example.com",
            "--output",
            str(tmp_path / ".env"),
        ],
        input="",
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "ANTHROPIC_API_KEY": secret,
            "SEDIMENT_ACME_EMAIL": "ops@example.com",
        },
    )
    assert result.returncode == 0, result.stderr
    assert secret not in result.stdout + result.stderr
    assert "https://sediment.example.com/health" in result.stdout
    assert "--source-digest" in result.stdout
    assert "docker compose --env-file " in result.stdout
    assert " up -d --build --wait" in result.stdout


def test_source_digest_tracks_uncommitted_build_inputs(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    subprocess.run(
        ["git", "clone", "--quiet", "--local", str(ROOT), str(checkout)], check=True
    )
    monkeypatch.setattr(creator, "ROOT", checkout)

    def labels():
        path = tmp_path / ".env"
        creator.create_environment(
            path,
            domain="sediment.example.com",
            email="ops@example.com",
            provider_key="sk-ant-test-only-12345678901234567890",
        )
        values = dotenv_values(path)
        path.unlink()
        return values["SEDIMENT_SOURCE_REVISION"], values["SEDIMENT_SOURCE_DIGEST"]

    revision, clean = labels()
    dockerfile = checkout / "Dockerfile"
    original = dockerfile.read_bytes()
    dockerfile.write_bytes(original + b"\nLABEL local=true\n")
    same_revision, edited = labels()
    assert same_revision == revision
    assert edited != clean
    dockerfile.write_bytes(original)
    assert labels() == (revision, clean)
    (checkout / "apps/api/local.py").write_text("local = True\n")
    assert labels()[1] != clean


UPSTREAM_GATEWAY_IMAGE = (
    "ghcr.io/berriai/litellm:v1.104.0"
    "@sha256:625981c83410a3ea68eb0697590a57ec1d764d634514d54fa5db0591077ee839"
)


def _core_environment() -> dict[str, str]:
    return {
        "POSTGRES_PASSWORD": "postgres",
        "SEDIMENT_MIGRATOR_PASSWORD": "migration-password",
        "SEDIMENT_RUNTIME_PASSWORD": "runtime-password",
        "SEDIMENT_OPERATOR_PASSWORD": "operator-password",
        "SEDIMENT_OPERATOR_TOKEN": "operator-token",
        "SEDIMENT_INGEST_TOKENS": '{"gateway":{"scope":"ingest:gateway","token":"gateway-ingest-token"}}',
        "SEDIMENT_GATEWAY_INGEST_TOKEN": "gateway-ingest-token",
        "SEDIMENT_ORG_ID": "sediment",
        "SEDIMENT_API_BEARER_TOKEN": "api-token",
        "SEDIMENT_GITHUB_WEBHOOK_SECRET": "webhook-secret",
        "SEDIMENT_ALLOWED_CLONE_HOSTS": '["github.com"]',
        "SEDIMENT_ENABLE_DOCS": "false",
        "SEDIMENT_DEV_MODE": "false",
    }


def _compose(
    tmp_path, values, *, profiles=("operator", "gateway"), shell=None, check=True
):
    shutil.copyfile(ROOT / "docker-compose.yml", tmp_path / "docker-compose.yml")
    (tmp_path / ".env").write_text(
        "".join(f"{key}={value}\n" for key, value in values.items())
    )
    args = [part for profile in profiles for part in ("--profile", profile)]
    env = {
        k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "DOCKER_CONFIG"}
    }
    result = subprocess.run(
        ["docker", "compose", *args, "config", "--format", "json"],
        cwd=tmp_path,
        env=env | (shell or {}),
        text=True,
        capture_output=True,
    )
    if not check:
        return result
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_compose_service_boundaries(tmp_path):
    values = _core_environment() | {
        "ANTHROPIC_API_KEY": "sentinel-provider-592",
        "LITELLM_MASTER_KEY": "sentinel-gateway-592",
    }
    config = _compose(tmp_path, values)
    services = config["services"]
    keys = {
        service: {
            key
            for key, value in config.get("environment", {}).items()
            if value is not None
        }
        for service, config in services.items()
    }

    assert keys["postgres"] == {
        "POSTGRES_DB",
        "POSTGRES_PASSWORD",
        "POSTGRES_USER",
        "POSTGRES_INITDB_ARGS",
    }
    assert keys["migrate"] == {
        "SEDIMENT_BOOTSTRAP_DATABASE_URL",
        "SEDIMENT_MIGRATOR_PASSWORD",
        "SEDIMENT_RUNTIME_PASSWORD",
        "SEDIMENT_OPERATOR_PASSWORD",
    }
    assert keys["operator"] == {
        "SEDIMENT_DATABASE_URL",
        "SEDIMENT_ORG_ID",
        "SEDIMENT_MIRROR_PATH",
        "TMPDIR",
    }
    assert keys["api"] == {
        "SEDIMENT_OPERATOR_TOKEN",
        "SEDIMENT_INGEST_TOKENS",
        "SEDIMENT_ALLOWED_CLONE_HOSTS",
        "SEDIMENT_API_BEARER_TOKEN",
        "SEDIMENT_DATABASE_URL",
        "SEDIMENT_DEV_MODE",
        "SEDIMENT_ENABLE_DOCS",
        "SEDIMENT_GITHUB_WEBHOOK_SECRET",
        "SEDIMENT_GITHUB_HOST",
        "SEDIMENT_MIRROR_PATH",
        "SEDIMENT_ORG_ID",
    }
    assert keys["gateway"] == {
        "SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN",
        "ANTHROPIC_API_KEY",
        "LITELLM_MASTER_KEY",
        "HOME",
        "PYTHONPATH",
        "SEDIMENT_GATEWAY_INGEST_TOKEN",
        "SEDIMENT_INGEST_URL",
        "SEDIMENT_DELIVERY_DIR",
        "SEDIMENT_DELIVERY_REDACT",
    }

    for service in ("postgres", "migrate", "api", "operator"):
        values = services[service].get("environment", {}).values()
        assert "sentinel-provider-592" not in values
        assert "sentinel-gateway-592" not in values

    assert set(services["postgres"]["networks"]) == {"database"}
    assert config["networks"]["database"]["internal"] is True
    assert "database" not in services["gateway"]["networks"]
    assert not services["postgres"].get("ports")
    assert (
        "sediment_runtime:runtime-password@"
        in services["api"]["environment"]["SEDIMENT_DATABASE_URL"]
    )
    assert (
        "sediment_operator:operator-password@"
        in services["operator"]["environment"]["SEDIMENT_DATABASE_URL"]
    )
    assert services["migrate"]["command"] == ["sediment", "db", "provision"]
    # A read-only operator invocation must not start credential provisioning.
    assert set(services["operator"]["depends_on"]) == {"postgres"}
    assert (
        services["gateway"]["environment"]["SEDIMENT_GATEWAY_INGEST_TOKEN"]
        == "gateway-ingest-token"
    )
    assert (
        services["gateway"]["environment"]["SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN"]
        == "http://api:8000"
    )
    for service in services.values():
        assert all(mount.startswith("/") for mount in service.get("tmpfs", []))
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in service["security_opt"]
        assert int(service["mem_limit"]) > 0 and int(service["pids_limit"]) > 0
        assert float(service["cpus"]) > 0
        assert service["logging"]["options"] == {"max-file": "3", "max-size": "10m"}
        assert not any("docker.sock" in str(v) for v in service.get("volumes", []))


@pytest.mark.parametrize(
    "key",
    sorted(
        _core_environment().keys()
        - {"SEDIMENT_GATEWAY_INGEST_TOKEN", "SEDIMENT_API_BEARER_TOKEN"}
    ),
)
def test_compose_names_a_missing_required_secret(tmp_path, key):
    values = _core_environment()
    del values[key]
    result = _compose(tmp_path, values, check=False)
    assert result.returncode != 0
    assert key in result.stderr


@pytest.mark.parametrize(
    "project,api,gateway",
    [("sediment", "8000", "4000"), ("pilot-check", "18080", "14000")],
)
def test_project_ports_volumes_and_images(tmp_path, project, api, gateway):
    values = _core_environment()
    if project != "sediment":
        values.update(
            COMPOSE_PROJECT_NAME=project,
            SEDIMENT_API_PORT=api,
            SEDIMENT_GATEWAY_PORT=gateway,
        )
    config = _compose(tmp_path, values)
    assert config["name"] == project
    services = config["services"]
    for name, port, target in (("api", api, 8000), ("gateway", gateway, 4000)):
        assert services[name]["ports"] == [
            {
                "mode": "ingress",
                "host_ip": "127.0.0.1",
                "target": target,
                "published": port,
                "protocol": "tcp",
            }
        ]
        assert "SEDIMENT_API_PORT" not in services[name]["environment"]
        assert "SEDIMENT_GATEWAY_PORT" not in services[name]["environment"]
    for name in ("api", "migrate", "operator"):
        assert services[name]["image"] == f"{project}-api:local"
    assert services["postgres"]["image"] == f"{project}-postgres:local"
    assert services["gateway"]["image"] == UPSTREAM_GATEWAY_IMAGE
    assert services["gateway-volume"]["image"] == UPSTREAM_GATEWAY_IMAGE
    assert all(v["name"].startswith(f"{project}_") for v in config["volumes"].values())


def test_api_only_compose_does_not_require_gateway_keys(tmp_path):
    result = _compose(
        tmp_path, _core_environment(), profiles=("operator",), check=False
    )
    assert result.returncode == 0, result.stderr
    assert "ANTHROPIC_API_KEY" not in result.stderr
    assert "LITELLM_MASTER_KEY" not in result.stderr


@pytest.mark.parametrize("missing", ["ANTHROPIC_API_KEY", "LITELLM_MASTER_KEY", None])
def test_gateway_startup(tmp_path, missing):
    values = _core_environment() | {
        "ANTHROPIC_API_KEY": "sk-anthropic",
        "LITELLM_MASTER_KEY": "sk-master",
    }
    if missing:
        del values[missing]
    image_entrypoint = tmp_path / "prod_entrypoint.sh"
    image_entrypoint.write_text("#!/bin/sh\nexit 0\n")
    image_entrypoint.chmod(0o755)
    gateway = _compose(tmp_path, values)["services"]["gateway"]
    entrypoint = gateway.get("entrypoint")
    assert isinstance(entrypoint, list), "gateway has no runtime key validation"
    runtime_entrypoint = [
        part.replace("$$", "$").replace(
            "/app/docker/prod_entrypoint.sh", str(image_entrypoint)
        )
        if isinstance(part, str)
        else part
        for part in entrypoint
    ]
    result = subprocess.run(
        [*runtime_entrypoint, *gateway["command"]],
        cwd=tmp_path,
        env={**os.environ, **gateway["environment"]},
        text=True,
        capture_output=True,
        check=False,
    )

    if missing:
        assert result.returncode != 0
        assert missing in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_gateway_readiness_and_replay(tmp_path):
    values = _core_environment()
    gateway = _compose(tmp_path, values)["services"]["gateway"]
    assert "/health/liveliness" in " ".join(gateway["healthcheck"]["test"])
    assert gateway["environment"].get("SEDIMENT_DELIVERY_DIR") == ""
    mounts = {v["target"]: v for v in gateway["volumes"]}
    assert mounts["/app/sediment_delivery.py"]["source"].endswith(
        "cli/sediment_cli/delivery.py"
    )
    assert mounts["/app/sediment_delivery.py"]["read_only"] is True
    assert mounts["/data/delivery"]["type"] == "volume"
    services = _compose(
        tmp_path, values | {"SEDIMENT_DELIVERY_DIR": "/data/delivery/pending"}
    )["services"]
    assert (
        services["gateway"]["environment"]["SEDIMENT_DELIVERY_DIR"]
        == "/data/delivery/pending"
    )
    for service in ("api", "migrate", "postgres"):
        assert "SEDIMENT_DELIVERY_DIR" not in services[service]["environment"]


@pytest.mark.parametrize(
    "source_setting,source_value",
    [
        ("SEDIMENT_RETRIEVAL_SESSION_ID", "one-source-session"),
        ("SEDIMENT_RETRIEVAL_SESSION_IDS", '["source-one","source-two"]'),
    ],
)
def test_compose_retrieval_pair_is_absent_by_default_and_scoped_to_api(
    tmp_path, source_setting, source_value
):
    values = _core_environment()
    services = _compose(tmp_path, values)["services"]
    for service in services.values():
        assert not any(
            key.startswith("SEDIMENT_RETRIEVAL_") and value is not None
            for key, value in service.get("environment", {}).items()
        )

    retrieval = {
        "SEDIMENT_RETRIEVAL_TOKEN": "retrieval-test-token-long-enough",
        source_setting: source_value,
    }
    for shell in (True, False):
        config = (
            _compose(tmp_path, values, shell=retrieval)
            if shell
            else _compose(tmp_path, values | retrieval)
        )
        services = config["services"]
        for name, service in services.items():
            supplied = service.get("environment", {})
            for key, value in retrieval.items():
                if name == "api":
                    assert supplied.get(key) == value
                else:
                    assert key not in supplied


def test_pilot_profile_starts_gateway_and_private_proxy(tmp_path):
    values = {
        **_core_environment(),
        "COMPOSE_PROFILES": "https",
        "SEDIMENT_DOMAIN": "sediment.example.com",
        "SEDIMENT_ACME_EMAIL": "ops@example.com",
    }
    services = _compose(tmp_path, values, profiles=())["services"]
    assert "proxy" in services
    assert "gateway" in services
    proxy = services["proxy"]
    assert set(proxy["networks"]) == {"edge"}
    assert proxy["depends_on"]["gateway"]["condition"] == "service_healthy"
    assert proxy["depends_on"]["api"]["condition"] == "service_healthy"
    assert {p["published"] for p in proxy["ports"]} == {"80", "443"}
    assert proxy["read_only"] is True
    assert proxy["cap_drop"] == ["ALL"]
    assert all("docker.sock" not in str(m) for m in proxy["volumes"])
    assert not any(
        "TOKEN" in key or "PASSWORD" in key or "API_KEY" in key
        for key in proxy["environment"]
    )
    assert proxy["healthcheck"]["test"]
    assert any(m["type"] == "volume" for m in proxy["volumes"])
    assert (
        proxy["environment"].get(
            "TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_KEYTYPE"
        )
        == "EC" + "384"
    )
