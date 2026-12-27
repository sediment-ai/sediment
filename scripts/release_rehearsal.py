# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build and validate the six distributions without publishing them."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Iterable
from contextlib import contextmanager
from email.parser import Parser
from pathlib import Path, PurePosixPath
from uuid import uuid4

PROJECT_FILES = (
    Path("pyproject.toml"),
    Path("packages/core/pyproject.toml"),
    Path("packages/capture/pyproject.toml"),
    Path("packages/derive/pyproject.toml"),
    Path("packages/export/pyproject.toml"),
    Path("apps/api/pyproject.toml"),
    Path("cli/pyproject.toml"),
)
FIRST_PARTY = {
    "sediment-core",
    "sediment-capture",
    "sediment-derive",
    "sediment-export",
    "sediment-api",
    "sediment-cli",
}
PROJECT_URLS = {"Source", "Documentation", "Issues", "Changelog"}
REPOSITORY_LICENSE_CONTENT = (
    Path(__file__).resolve().parents[1] / "LICENSE"
).read_bytes()
REQUIRED_CONTENT = {
    "sediment-core": (
        "sediment_core/__init__.py",
        "sediment_core/alembic/env.py",
        "sediment_core/alembic/versions/0001_postgresql_baseline.py",
    ),
    "sediment-capture": ("sediment_capture/__init__.py",),
    "sediment-derive": ("sediment_derive/__init__.py",),
    "sediment-export": ("sediment_export/__init__.py",),
    "sediment-api": ("sediment_api/__init__.py",),
    "sediment-cli": (
        "sediment_cli/__init__.py",
        "sediment_cli/transcript.py",
        "sediment_cli/delivery.py",
    ),
}
# Matches list-item, two-line (`- name:` then `uses:`), and job-level
# reusable-workflow `uses:` lines — an unpinned action must not hide in any
# of the three styles.
_ACTION_RE = re.compile(r"^\s*(?:-\s+)?uses:\s+([^\s#]+)(?:\s+#\s+(.+))?$")


@contextmanager
def scratch_database(database_url: str):
    """Own exactly one random database; never migrate the administrative target."""
    from sediment_core.postgres_engine import configure_libpq
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    name = f"sediment_rehearsal_{uuid4().hex}"
    try:
        url = make_url(database_url)
        if url.get_backend_name() != "postgresql":
            raise ValueError("PostgreSQL required")
        configure_libpq()
        engine = create_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    except Exception:
        raise RuntimeError(
            "runtime rehearsal: scratch database creation failed"
        ) from None
    created = False
    try:
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
            created = True
        except Exception:
            raise RuntimeError(
                "runtime rehearsal: scratch database creation failed"
            ) from None
        # psycopg query options override the URL path's database selector.
        runtime_url = url.difference_update_query(["dbname"]).set(database=name)
        yield runtime_url.render_as_string(hide_password=False)
    finally:
        try:
            if created:
                try:
                    with engine.connect() as connection:
                        connection.exec_driver_sql(
                            f'DROP DATABASE "{name}" WITH (FORCE)'
                        )
                except Exception:
                    raise RuntimeError(
                        f"runtime rehearsal: scratch database cleanup failed: {name}"
                    ) from None
        finally:
            engine.dispose()


def exercise_installed_smoke(
    workspace: Path, sediment: Path, release_version: str
) -> dict:
    """Verify installed wheels import, migrate, serve /health, ingest, derive, and export."""
    import importlib
    import importlib.metadata
    import socket
    import time

    import httpx
    from sediment_core import FactStore
    from sediment_core.postgres_engine import configure_libpq
    from sediment_export import read_derived_bundle, validate_derived_bundle
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    def require(condition: object, label: str) -> None:
        if not condition:
            raise AssertionError(f"runtime rehearsal: {label}")

    venv_root = sediment.parent.parent.resolve()
    versions = {name: importlib.metadata.version(name) for name in sorted(FIRST_PARTY)}
    require(set(versions.values()) == {release_version}, "installed version mismatch")
    installed_modules: dict[str, str] = {}
    for name in sorted(FIRST_PARTY):
        module_name = name.replace("-", "_")
        module_path = Path(importlib.import_module(module_name).__file__).resolve()
        require(
            module_path.is_relative_to(venv_root),
            f"{module_name} imported outside installed environment",
        )
        installed_modules[module_name] = str(module_path)

    workspace.mkdir(parents=True, exist_ok=True)
    configure_libpq()
    org = "release-rehearsal"
    tokens = {
        name: f"synthetic-rehearsal-{name}-3f471ad1"
        for name in ("client", "gateway", "ci", "compute")
    }
    server_root = workspace / "server"
    env = {
        **os.environ,
        "SEDIMENT_ORG_ID": org,
        "SEDIMENT_INGEST_TOKENS": json.dumps(
            {
                name: {"scope": f"ingest:{name}", "token": token}
                for name, token in tokens.items()
            }
        ),
        "SEDIMENT_OPERATOR_TOKEN": "synthetic-rehearsal-operator-480b1229",
        "SEDIMENT_GITHUB_WEBHOOK_SECRET": "synthetic-rehearsal-webhook-19e5debf",
        "SEDIMENT_MIRROR_PATH": str(server_root / "mirror"),
        "SEDIMENT_DEV_MODE": "false",
        "NO_COLOR": "1",
    }

    def command(*args: str, command_env: dict[str, str] | None = None) -> str:
        result = subprocess.run(
            [str(sediment), *args],
            cwd=workspace,
            env=env if command_env is None else command_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        require(result.returncode == 0, f"command {' '.join(args[:2])} failed")
        return result.stdout

    command("db", "upgrade")
    roles = {
        "sediment_migrator": "synthetic-rehearsal-migrator-6d1f02aa",
        "sediment_runtime": "synthetic-rehearsal-runtime-2c9b7e41",
        "sediment_operator": "synthetic-rehearsal-operator-db-81f3c5d0",
    }
    command(
        "db",
        "provision",
        command_env={
            **env,
            "SEDIMENT_BOOTSTRAP_DATABASE_URL": env["SEDIMENT_DATABASE_URL"],
            **{
                f"SEDIMENT_{role.removeprefix('sediment_').upper()}_PASSWORD": password
                for role, password in roles.items()
            },
        },
    )
    base_url = make_url(env["SEDIMENT_DATABASE_URL"])
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    server_env = {
        **{k: v for k, v in env.items() if k != "SEDIMENT_TEST_DATABASE_URL"},
        "SEDIMENT_MIGRATOR_DATABASE_URL": base_url.set(
            username="sediment_migrator", password=roles["sediment_migrator"]
        ).render_as_string(hide_password=False),
        "SEDIMENT_DATABASE_URL": base_url.set(
            username="sediment_runtime", password=roles["sediment_runtime"]
        ).render_as_string(hide_password=False),
    }
    engine = create_engine(env["SEDIMENT_DATABASE_URL"])
    try:
        with (workspace / "server.log").open("w", encoding="utf-8") as log:
            server = subprocess.Popen(
                [
                    str(sediment),
                    "server",
                    "--port",
                    str(port),
                    "--root",
                    str(server_root),
                ],
                cwd=workspace,
                env=server_env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 30
                while True:
                    try:
                        if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    require(
                        server.poll() is None and time.monotonic() < deadline,
                        "installed server did not become ready",
                    )
                    time.sleep(0.05)

                payload = {
                    "provider": "litellm",
                    "session_id": "rehearsal-smoke-session",
                    "user_id": "rehearsal-user",
                    "payload": {
                        "litellm_call_id": "rehearsal-smoke-call-0",
                        "model": "synthetic-model",
                        "messages": [{"role": "user", "content": "smoke prompt"}],
                        "response": {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "smoke completion",
                                    }
                                }
                            ]
                        },
                    },
                }

                def authorization(name):
                    return {"Authorization": "Bearer " + tokens[name]}

                for name in tokens:
                    me = httpx.get(f"{url}/v1/me", headers=authorization(name))
                    require(
                        me.status_code == 200
                        and me.json()["authority"] == f"ingest:{name}",
                        "scope probe failed",
                    )
                denied = httpx.post(
                    f"{url}/ingest/gateway",
                    headers=authorization("client"),
                    json=payload,
                )
                require(denied.status_code == 403, "client wrote a gateway claim")
                response = httpx.post(
                    f"{url}/ingest/gateway",
                    headers=authorization("gateway"),
                    json=payload,
                    timeout=10,
                )
                require(response.status_code == 200, "gateway ingest failed")
                receipt = response.json()
                require(
                    receipt.get("stored") is True and bool(receipt.get("fact_id")),
                    "gateway ingest did not store inference call",
                )
                claims = {
                    "ci": {
                        "repository_provider": "github",
                        "repository_host": "github.com",
                        "repository_id": "42",
                        "repo": "rehearsal/project",
                        "provider": "github_actions",
                        "run_id": "42",
                        "commit_sha": "a" * 40,
                        "branch": "main",
                        "result": "passed",
                    },
                    "compute": {
                        "session_id": payload["session_id"],
                        "allocation_source": "randomized",
                        "cpu_millicores": 1000,
                        "occurred_at": "2026-10-01T12:00:00Z",
                    },
                }
                for name, claim in claims.items():
                    result = httpx.post(
                        f"{url}/ingest/{name}",
                        headers=authorization(name),
                        json=claim,
                        timeout=10,
                    )
                    require(
                        result.status_code == 200
                        and result.json().get("stored") is True,
                        f"{name} ingest did not store the claim",
                    )
                calls = FactStore(engine).read_inference_calls(org)
                require(
                    len(calls) == 1
                    and calls[0].inference_call_id == receipt["fact_id"],
                    "stored inference call mismatch",
                )
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait(timeout=10)

        bundle_dir, export_dir = workspace / "bundle", workspace / "export"
        command("derive", "--out", str(bundle_dir))
        bundle = read_derived_bundle(bundle_dir)
        validate_derived_bundle(bundle)
        require(len(bundle.inference_calls) == 1, "derived bundle missing call")
        sft_out = command(
            "export", "sft", "--from", str(bundle_dir), "--out", str(export_dir)
        )
        dpo_out = command(
            "export", "dpo", "--from", str(bundle_dir), "--out", str(export_dir)
        )
        rlvr_out = command(
            "export",
            "rlvr",
            "--target",
            "sediment",
            "--from",
            str(bundle_dir),
            "--out",
            str(export_dir),
        )
        require("samples projected:" in sft_out, "sft export summary missing")
        require("pairs projected:" in dpo_out, "dpo export summary missing")
        require("rollouts derived:" in rlvr_out, "rlvr export summary missing")
        return {
            "venv": str(venv_root),
            "python_version": sys.version.split()[0],
            "runtime_versions": versions,
            "installed_modules": installed_modules,
            "health_status": 200,
            "ingested_fact_id": receipt["fact_id"],
            "inference_calls": len(bundle.inference_calls),
            "exports": ["sft", "dpo", "rlvr"],
        }
    finally:
        engine.dispose()


def validate_smoke_report(
    report: dict, *, venv: Path, release_version: str
) -> list[str]:
    """Require complete installed-wheel smoke evidence before passing."""
    root = venv.resolve()
    expected_modules = {name.replace("-", "_") for name in FIRST_PARTY}

    def installed() -> bool:
        modules = report["installed_modules"]
        return (
            isinstance(modules, dict)
            and Path(report["venv"]) == root
            and set(modules) == expected_modules
            and all(Path(path).is_relative_to(root) for path in modules.values())
        )

    checks = {
        "runtime versions": lambda: (
            report["runtime_versions"]
            == dict.fromkeys(sorted(FIRST_PARTY), release_version)
        ),
        "installed modules": installed,
        "Python version": lambda: report["python_version"].startswith("3.12."),
        "health status": lambda: (
            type(report["health_status"]) is int and report["health_status"] == 200
        ),
        "ingested fact": lambda: (
            isinstance(report["ingested_fact_id"], str)
            and bool(report["ingested_fact_id"])
        ),
        "derived inference calls": lambda: (
            type(report["inference_calls"]) is int and report["inference_calls"] == 1
        ),
        "export entrypoints": lambda: report["exports"] == ["sft", "dpo", "rlvr"],
    }
    errors = []
    for label, check in checks.items():
        try:
            passed = check() is True
        except (AttributeError, KeyError, TypeError, ValueError):
            passed = False
        if not passed:
            errors.append(
                f"runtime rehearsal: {label} evidence absent or contradictory"
            )
    return errors


def _project(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))["project"]


def _requirement_name(requirement: str) -> str:
    return re.split(r"[<>=!~\[ ;]", requirement, maxsplit=1)[0].lower()


def validate_source(root: Path, tag: str | None = None) -> list[str]:
    errors: list[str] = []
    release_version = _project(root / PROJECT_FILES[0])["version"]
    if re.fullmatch(r"\d+\.\d+\.\d+(?:rc\d+)?", release_version) is None:
        errors.append(
            f"release version must be X.Y.Z or X.Y.ZrcN; got {release_version!r}"
        )
    root_license = (root / "LICENSE").read_bytes()
    for relative in PROJECT_FILES:
        project = _project(root / relative)
        if project["version"] != release_version:
            errors.append(
                f"{relative}: version {project['version']} != {release_version}"
            )
        for requirement in project.get("dependencies", []):
            name = _requirement_name(requirement)
            if name in FIRST_PARTY and requirement != f"{name}=={release_version}":
                errors.append(
                    f"{relative}: {name} must use exact version {release_version}"
                )
        if relative != PROJECT_FILES[0]:
            if not str(project.get("description", "")).strip():
                errors.append(f"{relative}: summary is missing")
            if project.get("requires-python") != ">=3.12":
                errors.append(f"{relative}: requires-python must be >=3.12")
            if project.get("license") != "AGPL-3.0-or-later":
                errors.append(f"{relative}: license must be AGPL-3.0-or-later")
            if project.get("license-files") != ["LICENSE"]:
                errors.append(f"{relative}: license file must be LICENSE")
            license_path = (root / relative).with_name("LICENSE")
            if not license_path.is_file() or license_path.read_bytes() != root_license:
                errors.append(f"{relative}: license file must match repository LICENSE")
            if set(project.get("urls", {})) != PROJECT_URLS:
                errors.append(
                    f"{relative}: project URLs must be {sorted(PROJECT_URLS)}"
                )

    runtime_path = root / "apps/api/sediment_api/__init__.py"
    runtime_match = re.search(
        r'^__version__\s*=\s*["\']([^"\']+)["\']',
        runtime_path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    runtime_version = runtime_match.group(1) if runtime_match else None
    if runtime_version != release_version:
        errors.append(
            f"runtime version {runtime_version!r} != release version {release_version}"
        )
    if tag is not None and tag != f"v{release_version}":
        errors.append(f"tag {tag!r} != v{release_version}")
    return errors


def validate_actions(root: Path) -> list[str]:
    errors: list[str] = []
    workflows = root / ".github" / "workflows"
    for path in sorted((*workflows.glob("*.yml"), *workflows.glob("*.yaml"))):
        for line_number, line in enumerate(path.read_text().splitlines(), start=1):
            match = _ACTION_RE.match(line)
            if match is None or match.group(1).startswith("./"):
                continue
            reference, comment = match.groups()
            location = f"{path.relative_to(root)}:{line_number}"
            if re.search(r"@[0-9a-f]{40}$", reference) is None:
                errors.append(f"{location}: action must use an immutable commit SHA")
            if comment is None or re.fullmatch(r"v\d+(?:\.\d+){0,2}", comment) is None:
                errors.append(f"{location}: action needs a readable version comment")
    return errors


def _group_first_party_distributions(
    paths: Iterable[Path], kind: str, errors: list[str]
) -> dict[str, list[Path]]:
    by_name: dict[str, list[Path]] = {name: [] for name in FIRST_PARTY}
    unexpected: list[str] = []
    for path in paths:
        matches = [
            name
            for name in FIRST_PARTY
            if path.name.startswith(f"{name.replace('-', '_')}-")
        ]
        if len(matches) != 1:
            unexpected.append(path.name)
        else:
            by_name[matches[0]].append(path)
    missing = sorted(name for name, items in by_name.items() if len(items) != 1)
    if missing or unexpected:
        errors.append(
            f"{kind} set mismatch: expected {sorted(FIRST_PARTY)}; "
            f"missing/duplicate {missing}; unexpected {sorted(unexpected)}"
        )
    return by_name


def _validate_distribution_metadata(
    path_name: str,
    name: str,
    release_version: str,
    metadata: object,
    errors: list[str],
    *,
    license_content: bytes | None = None,
    check_license_present: bool = False,
) -> None:
    if metadata.get("Name", "").lower().replace("_", "-") != name:
        errors.append(f"{path_name}: metadata name != {name}")
    if metadata.get("Version") != release_version:
        errors.append(f"{path_name}: metadata version != {release_version}")
    if not metadata.get("Summary", "").strip():
        errors.append(f"{path_name}: summary is missing")
    if metadata.get("Requires-Python") != ">=3.12":
        errors.append(f"{path_name}: Requires-Python must be >=3.12")
    if metadata.get("License-Expression") != "AGPL-3.0-or-later":
        errors.append(f"{path_name}: license expression is missing")
    if metadata.get_all("License-File", []) != ["LICENSE"]:
        errors.append(f"{path_name}: license file metadata must name LICENSE")
    if check_license_present:
        if license_content is None:
            errors.append(f"{path_name}: license file is missing")
        elif license_content != REPOSITORY_LICENSE_CONTENT:
            errors.append(
                f"{path_name}: license file content does not match repository LICENSE"
            )
    url_labels = {
        value.split(",", 1)[0].strip()
        for value in metadata.get_all("Project-URL", [])
        if "," in value
    }
    if url_labels != PROJECT_URLS:
        errors.append(f"{path_name}: project URLs must be {sorted(PROJECT_URLS)}")
    for requirement in metadata.get_all("Requires-Dist", []):
        dependency = _requirement_name(requirement)
        if dependency in FIRST_PARTY and requirement != (
            f"{dependency}=={release_version}"
        ):
            errors.append(
                f"{path_name}: {dependency} must use exact version {release_version}"
            )


def validate_wheels(wheels: Iterable[Path], release_version: str) -> list[str]:
    errors: list[str] = []
    by_name = _group_first_party_distributions(wheels, "wheel", errors)
    for name, paths in sorted(by_name.items()):
        if len(paths) != 1:
            continue
        path = paths[0]
        if not path.name.startswith(f"{name.replace('-', '_')}-{release_version}-"):
            errors.append(f"{path.name}: filename version != {release_version}")
        try:
            with zipfile.ZipFile(path) as archive:
                members = set(archive.namelist())
                metadata_files = [
                    member
                    for member in members
                    if member.endswith(".dist-info/METADATA")
                ]
                if len(metadata_files) != 1:
                    errors.append(f"{path.name}: expected one METADATA file")
                    continue
                metadata = Parser().parsestr(
                    archive.read(metadata_files[0]).decode("utf-8")
                )
                dist_info = metadata_files[0].rsplit("/", 1)[0]
                license_member = f"{dist_info}/licenses/LICENSE"
                license_content = (
                    archive.read(license_member) if license_member in members else None
                )
        except (OSError, UnicodeError, zipfile.BadZipFile) as exc:
            errors.append(f"{path.name}: unreadable wheel ({exc})")
            continue

        _validate_distribution_metadata(
            path.name,
            name,
            release_version,
            metadata,
            errors,
            license_content=license_content,
            check_license_present=True,
        )
        for required in REQUIRED_CONTENT[name]:
            if required not in members:
                errors.append(f"{path.name}: missing package content {required}")
        if any("enterprise" in PurePosixPath(member).parts for member in members):
            errors.append(f"{path.name}: forbidden package content enterprise/")
    return errors


def validate_sdists(sdists: Iterable[Path], release_version: str) -> list[str]:
    errors: list[str] = []
    by_name = _group_first_party_distributions(sdists, "source distribution", errors)
    for name, paths in sorted(by_name.items()):
        if len(paths) != 1:
            continue
        path = paths[0]
        expected_root = f"{name.replace('-', '_')}-{release_version}"
        if path.name != f"{expected_root}.tar.gz":
            errors.append(f"{path.name}: filename version != {release_version}")
        try:
            with tarfile.open(path, "r:gz") as archive:
                members = set(archive.getnames())
                metadata_file = archive.extractfile(f"{expected_root}/PKG-INFO")
                if metadata_file is None:
                    errors.append(f"{path.name}: expected one PKG-INFO file")
                    continue
                metadata = Parser().parsestr(metadata_file.read().decode("utf-8"))
                license_member = f"{expected_root}/LICENSE"
                license_file = (
                    archive.extractfile(license_member)
                    if license_member in members
                    else None
                )
                license_content = license_file.read() if license_file else None
        except (KeyError, OSError, UnicodeError, tarfile.TarError) as exc:
            errors.append(f"{path.name}: unreadable source distribution ({exc})")
            continue

        _validate_distribution_metadata(
            path.name, name, release_version, metadata, errors
        )
        for required in ("pyproject.toml", "LICENSE", *REQUIRED_CONTENT[name]):
            if f"{expected_root}/{required}" not in members:
                errors.append(f"{path.name}: missing package content {required}")
        if (
            license_content is not None
            and license_content != REPOSITORY_LICENSE_CONTENT
        ):
            errors.append(
                f"{path.name}: license file content does not match repository LICENSE"
            )
        if any("enterprise" in PurePosixPath(member).parts for member in members):
            errors.append(f"{path.name}: forbidden package content enterprise/")
    return errors


def rebuild_wheels_from_sdists(
    sdists: Iterable[Path], out_dir: Path, cwd: Path
) -> tuple[list[Path], list[str]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for sdist in sdists:
        build = subprocess.run(
            [
                "uv",
                "build",
                str(sdist),
                "--wheel",
                "--out-dir",
                str(out_dir),
            ],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
        if build.returncode != 0:
            errors.append(
                f"{sdist.name}: source distribution wheel build failed with "
                f"exit code {build.returncode}"
            )
    return sorted(out_dir.glob("*.whl")), errors


def validate_installed_hooks(settings_path: Path, sediment: Path) -> list[str]:
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"installed transcript settings are unreadable ({exc})"]
    hooks = settings.get("hooks", {}) if isinstance(settings, dict) else {}
    snapshot = f'"{sediment}" transcript snapshot --agent claude-code || true'
    expected = {
        "SessionEnd": f'"{sediment}" transcript --agent claude-code || true',
        "PreToolUse": snapshot,
        "PostToolUse": snapshot,
    }
    errors: list[str] = []
    for event, expected_command in expected.items():
        blocks = hooks.get(event, []) if isinstance(hooks, dict) else []
        commands = [
            hook.get("command")
            for block in blocks
            if isinstance(block, dict)
            for hook in block.get("hooks", [])
            # The Attribution marker can share PostToolUse with the snapshot.
            if isinstance(hook, dict) and "mark --tool" not in str(hook.get("command"))
        ]
        if commands != [expected_command]:
            errors.append(
                f"{event} must invoke the installed sediment command; got {commands}"
            )
    pre_tool = hooks.get("PreToolUse", []) if isinstance(hooks, dict) else []
    if not (
        len(pre_tool) == 1
        and isinstance(pre_tool[0], dict)
        and pre_tool[0].get("matcher") == "Edit|Write|MultiEdit"
    ):
        errors.append("PreToolUse must use the Edit|Write|MultiEdit matcher")
    return errors


def _run_installed_worker(
    command: list[str], *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Bound the installed worker and stop its owned descendants before return."""
    worker = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            stdout, stderr = worker.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            raise RuntimeError("runtime rehearsal: installed smoke timed out") from None
        except KeyboardInterrupt:
            raise RuntimeError(
                "runtime rehearsal: installed smoke interrupted"
            ) from None
        return subprocess.CompletedProcess(command, worker.returncode, stdout, stderr)
    finally:
        try:
            # A stopped leader can leave descendants alive. Address the group
            # even after communicate() reaps the leader, without process scans.
            for stop_signal in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(worker.pid, stop_signal)
                except ProcessLookupError:
                    pass
                try:
                    worker.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    if stop_signal == signal.SIGKILL:
                        raise RuntimeError(
                            "runtime rehearsal: installed smoke cleanup timed out"
                        ) from None
        finally:
            worker.stdout.close()
            worker.stderr.close()


def _run_installed_smoke(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    venv: Path,
    release_version: str,
) -> tuple[dict, list[str]]:
    """Run the bounded worker and validate its smoke report."""
    try:
        result = _run_installed_worker(command, cwd=cwd, env=env)
    except RuntimeError as exc:
        return {}, [str(exc)]
    try:
        report = json.loads(result.stdout)
    except (ValueError, TypeError):
        return {}, ["runtime rehearsal: installed smoke produced no report"]
    if result.returncode != 0:
        return {}, [report.get("error", "runtime rehearsal: installed smoke failed")]
    return report, validate_smoke_report(
        report, venv=venv, release_version=release_version
    )


def rehearse(
    root: Path,
    database_url: str,
    tag: str | None = None,
    out_dir: Path | None = None,
) -> list[str]:
    errors = validate_source(root, tag)
    errors.extend(validate_actions(root))
    if errors:
        return errors
    release_version = _project(root / "pyproject.toml")["version"]
    preserved_artifacts_dir: Path | None = None
    if out_dir is not None:
        preserved_artifacts_dir = out_dir if out_dir.is_absolute() else root / out_dir
        if preserved_artifacts_dir.exists() and any(preserved_artifacts_dir.iterdir()):
            return [
                f"artifact output directory must be empty: {preserved_artifacts_dir}"
            ]
        preserved_artifacts_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sediment-release-") as raw_temp:
        temp = Path(raw_temp)
        venv, wheels, errors = build_and_install(
            root, preserved_artifacts_dir or temp / "dist", temp, release_version
        )
        if errors:
            return errors
        return exercise_installed_release(
            venv, wheels, release_version, database_url, temp
        )


def build_and_install(
    root: Path, artifacts_dir: Path, temp: Path, release_version: str
) -> tuple[Path | None, list[Path], list[str]]:
    """Build and inspect all twelve artifacts, then install the wheels in *temp*."""
    wheel_build = subprocess.run(
        [
            "uv",
            "build",
            "--all-packages",
            "--wheel",
            "--out-dir",
            str(artifacts_dir),
        ],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if wheel_build.returncode != 0:
        return None, [], [f"wheel build failed with exit code {wheel_build.returncode}"]
    sdist_build = subprocess.run(
        [
            "uv",
            "build",
            "--all-packages",
            "--sdist",
            "--out-dir",
            str(artifacts_dir),
        ],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if sdist_build.returncode != 0:
        return (
            None,
            [],
            [
                "source distribution build failed with exit code "
                f"{sdist_build.returncode}"
            ],
        )
    wheels = sorted(artifacts_dir.glob("*.whl"))
    sdists = sorted(artifacts_dir.glob("*.tar.gz"))
    errors = validate_wheels(wheels, release_version)
    errors.extend(validate_sdists(sdists, release_version))
    if errors:
        return None, [], errors
    rebuilt_wheels, errors = rebuild_wheels_from_sdists(sdists, temp / "rebuilt", temp)
    if errors:
        return None, [], errors
    errors = validate_wheels(rebuilt_wheels, release_version)
    if errors:
        return None, [], [f"source distribution rebuild: {error}" for error in errors]

    venv = temp / "venv"
    create_venv = subprocess.run(
        ["uv", "venv", "--python", "3.12", str(venv)],
        cwd=temp,
        check=False,
        capture_output=True,
        text=True,
    )
    if create_venv.returncode != 0:
        return (
            None,
            [],
            [
                f"isolated environment creation failed with exit code "
                f"{create_venv.returncode}"
            ],
        )
    python = venv / "bin" / "python"
    install = subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            *[str(wheel) for wheel in wheels],
        ],
        cwd=temp,
        check=False,
        capture_output=True,
        text=True,
    )
    if install.returncode != 0:
        return (
            None,
            [],
            [f"wheel installation failed with exit code {install.returncode}"],
        )
    return venv, wheels, []


def exercise_installed_release(
    venv: Path,
    wheels: list[Path],
    release_version: str,
    database_url: str,
    temp: Path,
) -> list[str]:
    """Run the installed CLI checks and wheel smoke test on a scratch database."""
    python = venv / "bin" / "python"
    sediment = venv / "bin" / "sediment"
    home = temp / "home"
    (home / ".claude").mkdir(parents=True)
    repo = temp / "repo"
    git_init = subprocess.run(
        ["git", "init", str(repo)],
        cwd=temp,
        check=False,
        capture_output=True,
        text=True,
    )
    if git_init.returncode != 0:
        return [f"runtime rehearsal: git init exited {git_init.returncode}"]
    inherited_path = os.environ.get("PATH", "/usr/bin:/bin")
    isolated_env = {
        **{
            key: value
            for key, value in os.environ.items()
            if key not in {"PYTHONPATH", "VIRTUAL_ENV"}
            and not key.startswith(("SEDIMENT_", "OTEL_"))
        },
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "PATH": f"{venv / 'bin'}{os.pathsep}{inherited_path}",
        "SEDIMENT_DEV_MODE": "false",
        "SEDIMENT_ORG_ID": "release-rehearsal",
    }

    try:
        with scratch_database(database_url) as runtime_url:
            isolated_env["SEDIMENT_DATABASE_URL"] = runtime_url
            isolated_env["SEDIMENT_TEST_DATABASE_URL"] = runtime_url
            commands = (
                ("help", [str(sediment), "--help"]),
                ("version", [str(sediment), "--version"]),
                ("db upgrade", [str(sediment), "db", "upgrade"]),
                ("db status", [str(sediment), "db", "status"]),
                ("facts", [str(sediment), "facts"]),
                (
                    "transcript install",
                    [
                        str(sediment),
                        "install",
                        str(repo),
                        "--transcripts",
                        "--no-agents",
                        "--no-env",
                    ],
                ),
            )
            results: dict[str, subprocess.CompletedProcess[str]] = {}
            for label, command in commands:
                result = subprocess.run(
                    command,
                    cwd=temp,
                    env=isolated_env,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                results[label] = result
                if result.returncode != 0:
                    return [f"runtime rehearsal: {label} exited {result.returncode}"]
            if results["version"].stdout.strip() != f"sediment {release_version}":
                return [
                    "runtime rehearsal: version output "
                    f"{results['version'].stdout.strip()!r} != sediment {release_version}"
                ]
            if "at_head" not in results["db status"].stdout:
                return ["runtime rehearsal: database status didn't report at_head"]
            if "inference_calls" not in results["facts"].stdout:
                return ["runtime rehearsal: facts output omitted inference_calls"]
            errors = validate_installed_hooks(
                home / ".claude" / "settings.json", sediment
            )
            if errors:
                return errors
            child_code = """import json, runpy, sys
from pathlib import Path
owner = runpy.run_path(sys.argv[1])
try:
    report = owner["exercise_installed_smoke"](Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
except AssertionError as exc:
    print(json.dumps({"error": str(exc)}))
    sys.exit(1)
print(json.dumps(report, sort_keys=True))
"""
            report, errors = _run_installed_smoke(
                [
                    str(python),
                    "-I",
                    "-c",
                    child_code,
                    str(Path(__file__).resolve()),
                    str(temp / "smoke"),
                    str(sediment),
                    release_version,
                ],
                cwd=temp,
                env=isolated_env,
                venv=venv,
                release_version=release_version,
            )
            if errors:
                return errors
            report["wheel_sha256"] = {
                wheel.name: hashlib.sha256(wheel.read_bytes()).hexdigest()
                for wheel in wheels
            }
            print("pipeline acceptance: " + json.dumps(report, sort_keys=True))
    except RuntimeError as exc:
        return [str(exc)]
    return []


def build_parser() -> argparse.ArgumentParser:
    database_url = os.environ.get("SEDIMENT_TEST_DATABASE_URL") or os.environ.get(
        "SEDIMENT_DATABASE_URL"
    )
    parser = argparse.ArgumentParser(
        description=(
            "Build and validate all six wheels and source distributions without "
            "publishing."
        )
    )
    parser.add_argument(
        "--database-url",
        default=database_url,
        required=database_url is None,
        help="PostgreSQL administrative URL with permission to create/drop scratch databases",
    )
    parser.add_argument("--tag", help="optional release tag, for example v0.1.0")
    parser.add_argument(
        "--out-dir",
        type=Path,
        help="preserve validated distribution artifacts in this empty directory",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    errors = rehearse(
        Path(__file__).resolve().parents[1],
        args.database_url,
        args.tag,
        args.out_dir,
    )
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1
    print(
        "release rehearsal passed: six wheels and six source distributions "
        "validated; installed smoke test validated; nothing published"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
