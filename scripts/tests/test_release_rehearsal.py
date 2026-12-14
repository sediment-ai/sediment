# SPDX-License-Identifier: AGPL-3.0-or-later
"""Release-contract tests for the six no-publish distributions."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.serial

REPO_ROOT = Path(__file__).resolve().parents[2]
LICENSE_TEXT = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
MEMBER_PROJECTS = (
    REPO_ROOT / "packages" / "core" / "pyproject.toml",
    REPO_ROOT / "packages" / "capture" / "pyproject.toml",
    REPO_ROOT / "packages" / "derive" / "pyproject.toml",
    REPO_ROOT / "packages" / "export" / "pyproject.toml",
    REPO_ROOT / "apps" / "api" / "pyproject.toml",
    REPO_ROOT / "cli" / "pyproject.toml",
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
INTERNAL_REQUIREMENTS = {
    "sediment-core": (),
    "sediment-capture": ("sediment-core",),
    "sediment-derive": ("sediment-core",),
    "sediment-export": ("sediment-core", "sediment-derive"),
    "sediment-api": (
        "sediment-core",
        "sediment-capture",
        "sediment-derive",
        "sediment-export",
    ),
    "sediment-cli": (
        "sediment-core",
        "sediment-derive",
        "sediment-export",
        "sediment-api",
    ),
}


def _load_rehearsal():
    path = REPO_ROOT / "scripts" / "release_rehearsal.py"
    spec = importlib.util.spec_from_file_location("release_rehearsal", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _project(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))["project"]


def _requirement_name(requirement: str) -> str:
    return re.split(r"[<>=!~\[ ;]", requirement, maxsplit=1)[0]


def _copy_release_source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    shutil.copy2(REPO_ROOT / "LICENSE", root / "LICENSE")
    for source in (REPO_ROOT / "pyproject.toml", *MEMBER_PROJECTS):
        relative = source.relative_to(REPO_ROOT)
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if source in MEMBER_PROJECTS:
            shutil.copy2(source.with_name("LICENSE"), target.with_name("LICENSE"))
    runtime = REPO_ROOT / "apps" / "api" / "sediment_api" / "__init__.py"
    target = root / runtime.relative_to(REPO_ROOT)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(runtime, target)
    return root


def _write_wheel(
    directory: Path,
    name: str,
    *,
    version: str = "0.1.0",
    requirement_override: str | None = None,
    include_content: bool = True,
    include_urls: bool = True,
    include_enterprise: bool = False,
    include_license: bool = True,
    license_text: str = LICENSE_TEXT,
) -> Path:
    normalized = name.replace("-", "_")
    path = directory / f"{normalized}-0.1.0-py3-none-any.whl"
    metadata = [
        "Metadata-Version: 2.4",
        f"Name: {name}",
        f"Version: {version}",
        f"Summary: {name} summary",
        "Requires-Python: >=3.12",
        "License-Expression: AGPL-3.0-or-later",
    ]
    if include_license:
        metadata.append("License-File: LICENSE")
    if include_urls:
        metadata.extend(
            f"Project-URL: {label}, https://example.test/{label.lower()}"
            for label in sorted(PROJECT_URLS)
        )
    requirements = [
        f"{dependency}==0.1.0" for dependency in INTERNAL_REQUIREMENTS[name]
    ]
    if requirement_override is not None:
        requirements[0] = requirement_override
    metadata.extend(f"Requires-Dist: {requirement}" for requirement in requirements)
    metadata.append("")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{normalized}-0.1.0.dist-info/METADATA", "\n".join(metadata))
        if include_content:
            for member in REQUIRED_CONTENT[name]:
                archive.writestr(member, "")
        if include_enterprise:
            archive.writestr("enterprise/private.py", "")
        if include_license:
            archive.writestr(
                f"{normalized}-0.1.0.dist-info/licenses/LICENSE", license_text
            )
    return path


def _wheel_set(directory: Path) -> list[Path]:
    directory.mkdir()
    return [_write_wheel(directory, name) for name in sorted(FIRST_PARTY)]


def _write_sdist(
    directory: Path,
    name: str,
    *,
    version: str = "0.1.0",
    include_content: bool = True,
    include_urls: bool = True,
    include_enterprise: bool = False,
    include_license: bool = True,
    license_text: str = LICENSE_TEXT,
    buildable: bool = True,
) -> Path:
    directory.mkdir(exist_ok=True)
    normalized = name.replace("-", "_")
    path = directory / f"{normalized}-0.1.0.tar.gz"
    root = f"{normalized}-0.1.0"
    metadata = [
        "Metadata-Version: 2.4",
        f"Name: {name}",
        f"Version: {version}",
        f"Summary: {name} summary",
        "Requires-Python: >=3.12",
        "License-Expression: AGPL-3.0-or-later",
    ]
    if include_license:
        metadata.append("License-File: LICENSE")
    if include_urls:
        metadata.extend(
            f"Project-URL: {label}, https://example.test/{label.lower()}"
            for label in sorted(PROJECT_URLS)
        )
    metadata.append("")
    backend = "hatchling.build" if buildable else "missing_backend.build"
    files = {
        f"{root}/PKG-INFO": "\n".join(metadata),
        f"{root}/pyproject.toml": (
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            f'build-backend = "{backend}"\n\n'
            "[project]\n"
            f'name = "{name}"\n'
            'version = "0.1.0"\n'
        ),
    }
    if include_content:
        files.update({f"{root}/{member}": "" for member in REQUIRED_CONTENT[name]})
    if include_enterprise:
        files[f"{root}/enterprise/private.py"] = ""
    if include_license:
        files[f"{root}/LICENSE"] = license_text
    with tarfile.open(path, "w:gz") as archive:
        for member, contents in files.items():
            encoded = contents.encode()
            info = tarfile.TarInfo(member)
            info.size = len(encoded)
            archive.addfile(info, io.BytesIO(encoded))
    return path


def _sdist_set(directory: Path) -> list[Path]:
    return [_write_sdist(directory, name) for name in sorted(FIRST_PARTY)]


def test_source_release_metadata_is_synchronized_and_complete() -> None:
    release_version = _project(REPO_ROOT / "pyproject.toml")["version"]
    for path in (REPO_ROOT / "pyproject.toml", *MEMBER_PROJECTS):
        project = _project(path)
        assert project["version"] == release_version, path
        for requirement in project.get("dependencies", []):
            if _requirement_name(requirement) in FIRST_PARTY:
                assert requirement == (
                    f"{_requirement_name(requirement)}=={release_version}"
                ), path
    for path in MEMBER_PROJECTS:
        project = _project(path)
        assert project["description"].strip(), path
        assert project["requires-python"] == ">=3.12", path
        assert project["license"] == "AGPL-3.0-or-later", path
        assert project["license-files"] == ["LICENSE"], path
        assert path.with_name("LICENSE").read_text(encoding="utf-8") == LICENSE_TEXT
        assert set(project.get("urls", {})) == PROJECT_URLS, path


def test_workflow_actions_are_immutable_and_tracked() -> None:
    assert _load_rehearsal().validate_actions(REPO_ROOT) == []
    dependabot = (REPO_ROOT / ".github" / "dependabot.yml").read_text()
    assert "package-ecosystem: github-actions" in dependabot


def test_rehearsal_exposes_shared_release_validators() -> None:
    rehearsal = _load_rehearsal()
    for name in (
        "validate_source",
        "validate_actions",
        "validate_wheels",
        "validate_sdists",
        "rebuild_wheels_from_sdists",
        "validate_installed_hooks",
        "validate_smoke_report",
        "build_and_install",
        "exercise_installed_release",
        "exercise_installed_smoke",
        "rehearse",
        "scratch_database",
    ):
        assert callable(getattr(rehearsal, name, None)), name


@pytest.mark.parametrize(
    ("defect", "expected"),
    (
        ("version", "version"),
        ("requirement", "exact"),
        ("runtime", "runtime"),
        ("tag", "tag"),
        ("release-shape", "release version must"),
    ),
)
def test_source_validator_rejects_release_skew(
    tmp_path: Path, defect: str, expected: str
) -> None:
    root = _copy_release_source(tmp_path)
    current = re.search(
        r'^version = "([^"]+)"', (root / "pyproject.toml").read_text(), re.M
    ).group(1)
    tag = f"v{current}"
    if defect == "version":
        path = root / "packages" / "capture" / "pyproject.toml"
        path.write_text(
            path.read_text().replace(f'version = "{current}"', 'version = "9.9.9"')
        )
    elif defect == "requirement":
        path = root / "packages" / "capture" / "pyproject.toml"
        path.write_text(
            path.read_text().replace(f"sediment-core=={current}", "sediment-core")
        )
    elif defect == "runtime":
        path = root / "apps" / "api" / "sediment_api" / "__init__.py"
        path.write_text(path.read_text().replace(f'"{current}"', '"9.9.9"'))
    elif defect == "release-shape":
        path = root / "pyproject.toml"
        path.write_text(
            path.read_text().replace(
                f'version = "{current}"', f'version = "{current}rc1.post1"'
            )
        )
    else:
        tag = "v9.9.9"

    errors = _load_rehearsal().validate_source(root, tag)
    assert any(expected in error for error in errors), errors


@pytest.mark.parametrize(
    "body",
    (
        "jobs:\n  test:\n    steps:\n      - uses: actions/checkout@v7\n",
        "jobs:\n  test:\n    steps:\n      - name: Check out\n"
        "        uses: actions/checkout@v7\n",
    ),
)
def test_action_validator_rejects_mutable_references(tmp_path: Path, body: str) -> None:
    workflow = tmp_path / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(body, encoding="utf-8")
    errors = _load_rehearsal().validate_actions(tmp_path)
    assert any("immutable" in error for error in errors), errors


@pytest.mark.parametrize(
    ("defect", "expected"),
    (
        ("missing", "wheel set"),
        ("extra", "wheel set"),
        ("version", "version"),
        ("requirement", "exact"),
        ("content", "missing package content"),
        ("metadata", "project URLs"),
        ("enterprise", "forbidden package content"),
        ("license", "license file"),
        ("license-content", "license file content"),
    ),
)
def test_wheel_validator_rejects_release_defects(
    tmp_path: Path, defect: str, expected: str
) -> None:
    wheels = _wheel_set(tmp_path / "wheels")
    if defect == "missing":
        wheels.pop()
    elif defect == "extra":
        extra = tmp_path / "wheels" / "not_sediment-0.1.0-py3-none-any.whl"
        with zipfile.ZipFile(extra, "w"):
            pass
        wheels.append(extra)
    else:
        name = {
            "version": "sediment-core",
            "requirement": "sediment-capture",
            "content": "sediment-cli",
            "metadata": "sediment-export",
            "enterprise": "sediment-core",
            "license": "sediment-derive",
            "license-content": "sediment-api",
        }[defect]
        wheels.remove(
            next(path for path in wheels if name.replace("-", "_") in path.name)
        )
        wheels.append(
            _write_wheel(
                tmp_path / "wheels",
                name,
                version="9.9.9" if defect == "version" else "0.1.0",
                requirement_override=(
                    "sediment-core>=0.1.0" if defect == "requirement" else None
                ),
                include_content=defect != "content",
                include_urls=defect != "metadata",
                include_enterprise=defect == "enterprise",
                include_license=defect != "license",
                license_text="wrong" if defect == "license-content" else LICENSE_TEXT,
            )
        )

    errors = _load_rehearsal().validate_wheels(wheels, "0.1.0")
    assert any(expected in error for error in errors), errors


@pytest.mark.parametrize(
    ("defect", "expected"),
    (
        ("missing", "source distribution set"),
        ("extra", "source distribution set"),
        ("version", "version"),
        ("content", "missing package content"),
        ("metadata", "project URLs"),
        ("enterprise", "forbidden package content"),
        ("license", "license file"),
        ("license-content", "license file content"),
    ),
)
def test_sdist_validator_rejects_release_defects(
    tmp_path: Path, defect: str, expected: str
) -> None:
    sdists = _sdist_set(tmp_path / "sdists")
    if defect == "missing":
        sdists.pop()
    elif defect == "extra":
        extra = tmp_path / "sdists" / "not_sediment-0.1.0.tar.gz"
        with tarfile.open(extra, "w:gz"):
            pass
        sdists.append(extra)
    else:
        name = {
            "version": "sediment-core",
            "content": "sediment-cli",
            "metadata": "sediment-export",
            "enterprise": "sediment-capture",
            "license": "sediment-derive",
            "license-content": "sediment-api",
        }[defect]
        sdists.remove(
            next(path for path in sdists if name.replace("-", "_") in path.name)
        )
        sdists.append(
            _write_sdist(
                tmp_path / "sdists",
                name,
                version="9.9.9" if defect == "version" else "0.1.0",
                include_content=defect != "content",
                include_urls=defect != "metadata",
                include_enterprise=defect == "enterprise",
                include_license=defect != "license",
                license_text="wrong" if defect == "license-content" else LICENSE_TEXT,
            )
        )

    errors = _load_rehearsal().validate_sdists(sdists, "0.1.0")
    assert any(expected in error for error in errors), errors


def test_sdist_rebuild_reports_an_isolation_failure(tmp_path: Path) -> None:
    sdist = _write_sdist(tmp_path / "sdists", "sediment-core", buildable=False)
    _, errors = _load_rehearsal().rebuild_wheels_from_sdists(
        [sdist], tmp_path / "rebuilt", tmp_path
    )
    assert any("wheel build failed" in error for error in errors), errors


def test_rehearsal_requires_a_postgresql_target() -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"SEDIMENT_DATABASE_URL", "SEDIMENT_TEST_DATABASE_URL"}
    }
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "release_rehearsal.py")],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "--database-url" in result.stderr


def test_pull_request_and_tag_workflows_run_the_same_rehearsal() -> None:
    command = "uv run python scripts/release_rehearsal.py"
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    release = (REPO_ROOT / ".github" / "workflows" / "release.yaml").read_text()
    assert command in ci
    assert f'{command} --tag "$GITHUB_REF_NAME" --out-dir dist' in release
    assert release.count(command) == 1
    assert release.index(command) < release.index("uv publish")


def test_tag_release_uses_one_validated_artifact_handoff() -> None:
    release = (REPO_ROOT / ".github" / "workflows" / "release.yaml").read_text()

    assert "concurrency:" in release
    assert "release-${{ github.ref }}" in release
    assert "releases remain disabled while the repository is private" in release
    assert 'git cat-file -t "$GITHUB_REF_NAME"' in release
    assert "git merge-base --is-ancestor HEAD origin/main" in release
    assert release.count('git rev-parse "$GITHUB_REF_NAME^{commit}"') == 3
    assert "release-commit:" in release
    assert "EXPECTED_RELEASE_COMMIT" in release
    assert "persist-credentials: false" in release
    assert "actions/upload-artifact@" in release
    assert release.count("actions/download-artifact@") == 4
    assert release.count("uv run python scripts/release_rehearsal.py") == 1

    assert "publish-pypi:" in release
    assert "needs: build" in release
    assert "name: pypi" in release
    publish_pypi = release.split("  publish-pypi:", 1)[1].split("  publish-github:", 1)[
        0
    ]
    assert "actions/checkout@" in publish_pypi
    assert "EXPECTED_RELEASE_COMMIT" in publish_pypi
    assert "git merge-base --is-ancestor HEAD origin/main" in publish_pypi
    assert publish_pypi.index('git rev-parse "$GITHUB_REF_NAME^{commit}"') < (
        publish_pypi.index("uv publish")
    )
    assert release.count("id-token: write") == 2
    assert "id-token: write # Sigstore keyless signing for SHA256SUMS" in release
    assert "id-token: write # PyPI trusted publishing" in publish_pypi
    assert "uv publish" in release
    assert "--trusted-publishing always" in release
    assert "--publish-url https://upload.pypi.org/legacy/" in release
    assert "--check-url https://pypi.org/simple/" in release
    publish_order = (
        "dist/sediment_api-*",
        "dist/sediment_capture-*",
        "dist/sediment_cli-*",
        "dist/sediment_core-*",
        "dist/sediment_derive-*",
        "dist/sediment_export-*",
    )
    assert [release.index(pattern) for pattern in publish_order] == sorted(
        release.index(pattern) for pattern in publish_order
    )

    assert "publish-github:" in release
    assert "needs: [build, security, prepare-release, publish-pypi]" in release
    assert "contents: write" in release
    assert "SHA256SUMS" in release
    assert "SHA256SUMS.sigstore.json" in release
    assert "cosign sign-blob" in release
    assert "install.sh" in release
    assert "gh release create" in release
    assert "--draft" in release
    assert "gh release delete-asset" in release
    assert "expected_assets" in release
    assert "actual_assets" in release
    assert "gh release edit" in release
    assert "--prerelease" in release


def test_installed_hook_validator_rejects_checkout_commands(tmp_path: Path) -> None:
    sediment = tmp_path / "venv" / "bin" / "sediment"
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionEnd": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": 'python3 "/checkout/scripts/sediment_transcript.py" --agent claude-code',
                                }
                            ]
                        }
                    ],
                    "PreToolUse": [
                        {
                            "matcher": "Edit|Write|MultiEdit",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": 'python3 "/checkout/scripts/sediment_transcript.py" snapshot --agent claude-code',
                                }
                            ],
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    errors = _load_rehearsal().validate_installed_hooks(settings, sediment)
    assert any("installed sediment" in error for error in errors), errors


def test_rehearsal_fails_before_building_when_source_contract_is_invalid(
    tmp_path: Path,
) -> None:
    root = _copy_release_source(tmp_path)
    errors = _load_rehearsal().rehearse(
        root, "postgresql+psycopg://postgres:postgres@localhost/postgres", "v9.9.9"
    )
    assert any("tag" in error for error in errors), errors


def test_rehearsal_does_not_report_success_when_runtime_check_fails(
    tmp_path: Path,
) -> None:
    errors = _load_rehearsal().exercise_installed_release(
        tmp_path / "venv",
        [],
        "0.1.0",
        "postgresql+psycopg://postgres:postgres@127.0.0.1:9/postgres",
        tmp_path / "run",
    )
    assert errors == ["runtime rehearsal: scratch database creation failed"]


@pytest.mark.parametrize("query_override", [False, True])
def test_scratch_database_owns_and_cleans_exact_database(
    query_override: bool, postgres_admin_url: str
) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    rehearsal = _load_rehearsal()
    admin_url = postgres_admin_url
    if query_override:
        parsed = make_url(admin_url)
        admin_url = parsed.update_query_dict(
            {"dbname": parsed.database}
        ).render_as_string(hide_password=False)
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with rehearsal.scratch_database(admin_url) as scratch_url:
            name = make_url(scratch_url).database
            assert name != make_url(admin_url).database
            assert re.fullmatch(r"sediment_rehearsal_[0-9a-f]{32}", name)
            runtime_engine = create_engine(scratch_url)
            try:
                with runtime_engine.connect() as connection:
                    assert (
                        connection.exec_driver_sql(
                            "SELECT current_database()"
                        ).scalar_one()
                        == name
                    )
            finally:
                runtime_engine.dispose()
            with engine.connect() as connection:
                assert (
                    connection.execute(
                        text("SELECT count(*) FROM pg_database WHERE datname=:name"),
                        {"name": name},
                    ).scalar_one()
                    == 1
                )
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM pg_database WHERE datname=:name"),
                    {"name": name},
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_scratch_database_cleans_up_when_body_raises(postgres_admin_url: str) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    with pytest.raises(ValueError, match="synthetic stop"):
        with _load_rehearsal().scratch_database(postgres_admin_url) as scratch_url:
            name = make_url(scratch_url).database
            raise ValueError("synthetic stop")
    engine = create_engine(postgres_admin_url)
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM pg_database WHERE datname=:name"),
                    {"name": name},
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_scratch_database_rejects_unavailable_or_non_postgresql_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlalchemy

    rehearsal = _load_rehearsal()
    with pytest.raises(
        RuntimeError, match="scratch database creation failed"
    ) as caught:
        with rehearsal.scratch_database(
            "postgresql+psycopg://secret-user:secret-password@127.0.0.1:9/operator"
        ):
            pytest.fail("unavailable administration admitted")
    assert "secret" not in str(caught.value)

    monkeypatch.setattr(
        sqlalchemy,
        "create_engine",
        lambda *a, **kw: pytest.fail("non-PostgreSQL engine creation attempted"),
    )
    with pytest.raises(RuntimeError, match="scratch database creation failed"):
        with rehearsal.scratch_database("mysql://operator@localhost/operator"):
            pytest.fail("non-PostgreSQL target admitted")


def _smoke_report(venv: Path) -> dict:
    root = venv.resolve()
    return {
        "venv": str(root),
        "python_version": "3.12.16",
        "runtime_versions": dict.fromkeys(sorted(FIRST_PARTY), "0.1.0"),
        "installed_modules": {
            name.replace("-", "_"): str(root / "lib" / f"{name.replace('-', '_')}.py")
            for name in sorted(FIRST_PARTY)
        },
        "health_status": 200,
        "ingested_fact_id": "fact-smoke-1",
        "inference_calls": 1,
        "exports": ["sft", "dpo", "rlvr"],
    }


def test_smoke_report_accepts_complete_report(tmp_path: Path) -> None:
    rehearsal = _load_rehearsal()
    assert (
        rehearsal.validate_smoke_report(
            _smoke_report(tmp_path), venv=tmp_path, release_version="0.1.0"
        )
        == []
    )


_MISSING = object()


@pytest.mark.parametrize(
    ("label", "path", "value"),
    [
        ("runtime versions", ("runtime_versions", "sediment-core"), "9.9.9"),
        ("installed modules", ("installed_modules", "sediment_core"), "/checkout/x.py"),
        ("installed modules", ("installed_modules",), ["not-a-dict"]),
        ("installed modules", ("venv",), "/elsewhere"),
        ("Python version", ("python_version",), "3.13.0"),
        ("health status", ("health_status",), 503),
        ("health status", ("health_status",), True),
        ("ingested fact", ("ingested_fact_id",), ""),
        ("ingested fact", ("ingested_fact_id",), _MISSING),
        ("derived inference calls", ("inference_calls",), True),
        ("export entrypoints", ("exports",), ["sft"]),
    ],
)
def test_smoke_report_rejects_missing_or_invalid_fields(
    tmp_path: Path, label: str, path: tuple[str, ...], value: object
) -> None:
    rehearsal = _load_rehearsal()
    report = _smoke_report(tmp_path)
    target = report
    for key in path[:-1]:
        target = target[key]
    if value is _MISSING:
        target.pop(path[-1])
    else:
        target[path[-1]] = value
    assert rehearsal.validate_smoke_report(
        report, venv=tmp_path, release_version="0.1.0"
    ) == [f"runtime rehearsal: {label} evidence absent or contradictory"]


_WORKER_TREE = """
import json, subprocess, sys, threading
server = subprocess.Popen(
    [sys.executable, "-c", "import threading; threading.Event().wait()"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
stubborn = subprocess.Popen(
    [sys.executable, "-c",
     "import signal, threading; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
     "print('ready', flush=True); threading.Event().wait()"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
)
assert stubborn.stdout.readline() == "ready\\n"
print(json.dumps({"server_pid": server.pid, "stubborn_pid": stubborn.pid}), flush=True)
threading.Event().wait()
"""

_INTERRUPTION_ERRORS = {
    "timeout": "runtime rehearsal: installed smoke timed out",
    "interrupt": "runtime rehearsal: installed smoke interrupted",
    "worker_exit": "runtime rehearsal: installed smoke produced no report",
}


def _running(pid: int) -> bool:
    status = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bool(status) and not status.startswith("Z")


@pytest.mark.parametrize("interruption", ["timeout", "interrupt", "worker_exit"])
def test_worker_cleanup_stops_its_process_group_and_reports_the_cause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interruption: str
) -> None:
    owned: dict[str, int] = {}
    real_popen = subprocess.Popen

    def instrument_worker(args, *a, **kw):
        if "-c" not in args:
            return real_popen(args, *a, **kw)
        assert kw.get("start_new_session") is True
        process = real_popen(args, *a, **kw)
        communicate = process.communicate
        triggered = False

        def interrupt(input=None, timeout=None):
            nonlocal triggered
            if not triggered:
                triggered = True
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    assert ready.select(timeout=20), "worker never reported"
                receipt = json.loads(process.stdout.readline())
                owned.update(receipt, worker_pid=process.pid)
                if interruption == "interrupt":
                    raise KeyboardInterrupt
                if interruption == "worker_exit":
                    process.kill()
                else:
                    return communicate(input=input, timeout=0)
            return communicate(input=input, timeout=timeout)

        process.communicate = interrupt
        return process

    peer = subprocess.Popen(
        [sys.executable, "-c", "import threading; threading.Event().wait()"],
        start_new_session=True,
    )
    monkeypatch.setattr(subprocess, "Popen", instrument_worker)
    try:
        _, errors = _load_rehearsal()._run_installed_smoke(
            [sys.executable, "-c", _WORKER_TREE],
            cwd=tmp_path,
            env=dict(os.environ),
            venv=tmp_path,
            release_version="0.1.0",
        )
        deadline = time.monotonic() + 3
        while (
            any(_running(pid) for pid in owned.values()) and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert not any(_running(pid) for pid in owned.values())
        assert peer.poll() is None
        assert errors == [_INTERRUPTION_ERRORS[interruption]]
    finally:
        for pid in owned.values():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        peer.terminate()
        peer.wait(timeout=5)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "extra",
        "wrong-version",
        "missing",
        "swapped",
        "duplicate-id",
        "incomplete",
    ],
)
def test_release_bundle_signing_inputs(tmp_path, fault):
    """Execute the workflow's preparation step without signing or publishing."""
    dist = tmp_path / "dist"
    dist.mkdir()
    for project in FIRST_PARTY:
        _write_wheel(dist, project)
        _write_sdist(dist, project)
    (tmp_path / "install.sh").write_text("echo install\n")
    for index, target in enumerate(
        ("api-amd64", "api-arm64", "postgres-amd64", "postgres-arm64")
    ):
        folder = tmp_path / "sboms" / f"sbom-{target}"
        folder.mkdir(parents=True)
        image = {
            "name": f"sediment-security:{target}",
            "type": "container",
            "properties": [
                {"name": "aquasecurity:trivy:ImageID", "value": f"sha256:{index:064x}"}
            ],
        }
        components = [{"name": "libc", "type": "library"}]
        if index == 1:
            if fault == "missing":
                continue
            if fault == "swapped":
                image["name"] = "sediment-security:api-amd64"
            if fault == "duplicate-id":
                image["properties"][0]["value"] = f"sha256:{0:064x}"
            if fault == "incomplete":
                components = [{}]
        (folder / f"{target}.cdx.json").write_text(
            json.dumps(
                {
                    "bomFormat": "CycloneDX",
                    "metadata": {"component": image},
                    "components": components,
                }
            )
        )
    if fault == "extra":
        (dist / "unexpected.txt").touch()
    if fault == "wrong-version":
        (dist / "sediment_cli-0.1.0.tar.gz").rename(dist / "sediment_cli-0.2.0.tar.gz")

    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/release.yaml").read_text()
    )
    steps = workflow["jobs"]["prepare-release"]["steps"]
    bundle = next(step for step in steps if step.get("id") == "bundle")
    result = subprocess.run(
        [sys.executable, "-c", bundle["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_REF_NAME": "v0.1.0",
            "EXPECTED_RELEASE_COMMIT": "a" * 40,
        },
        capture_output=True,
        text=True,
    )
    sums = dist / "SHA256SUMS"
    if fault:
        assert result.returncode != 0
        assert not sums.exists()
        return
    assert result.returncode == 0, result.stderr
    lines = sums.read_text().splitlines()
    assert len(lines) == 18
    assert set(lines) == {
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
        for path in dist.iterdir()
        if path != sums
    }
