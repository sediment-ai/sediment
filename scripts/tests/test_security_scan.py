# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise scanner failure and retained-inventory boundaries without a network."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def module():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(
            "security_scan", ROOT / "scripts/security_scan.py"
        )
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        return loaded
    finally:
        sys.path.pop(0)


def test_scanner_failure_never_becomes_a_clean_report(tmp_path):
    scan = module()
    with pytest.raises(scan.ScanFailure, match="exit 7"):
        scan.run([sys.executable, "-c", "raise SystemExit(7)"], cwd=tmp_path)
    with pytest.raises(scan.ScanFailure):
        scan.run([str(tmp_path / "missing-scanner")], cwd=tmp_path)


def test_python_inventory_uses_actual_installation_and_refuses_missing_first_party():
    scan = module()
    components = [{"ecosystem": "pypi", "name": "httpx", "version": "0.28.1"}]
    with pytest.raises(scan.ScanFailure, match="first-party"):
        scan.require_components(components, "client")
    for name in scan.FIRST_PARTY:
        components.append({"ecosystem": "pypi", "name": name, "version": "0.1.0"})
    scan.require_components(components, "client")


def test_retained_rescan_does_not_build_or_execute_an_old_artifact(
    tmp_path, monkeypatch
):
    import hashlib
    import json

    scan = module()
    sbom = tmp_path / "api-arm64.cdx.json"
    sbom.write_text('{"bomFormat":"CycloneDX","specVersion":"1.6"}')
    manifest = {
        "schema_version": 1,
        "artifact": "api",
        "architecture": "arm64",
        "sbom": sbom.name,
        "files": {sbom.name: hashlib.sha256(sbom.read_bytes()).hexdigest()},
        "components": [],
        "runtimes": {},
        "support": {"ends_on": "2026-12-11"},
    }
    source = tmp_path / "api-arm64.inventory.json"
    source.write_text(json.dumps(manifest))
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        output = Path(command[command.index("--output") + 1])
        output.write_text('{"SchemaVersion":2}')
        return ""

    monkeypatch.setattr(scan, "run", run)
    target = tmp_path / "rescans"
    scan.rescan_inventory(source, target, "trivy")
    assert len(commands) == 1
    assert commands[0][1] == "sbom"
    assert str(sbom) in commands[0]
    assert not any("docker" in word or word == "build" for word in commands[0])
    sbom.write_text("tampered")
    with pytest.raises(scan.ScanFailure, match="integrity"):
        scan.rescan_inventory(source, target, "trivy")


def test_rescan_inventory_refuses_a_traversal_sbom_path(tmp_path, monkeypatch):
    """review finding 12: ``inventory["sbom"]`` names a plain filename, not a
    path — reuse security_policy.check_bundled_libraries's guard."""
    import hashlib
    import json

    scan = module()
    outside = tmp_path / "outside.cdx.json"
    outside.write_text('{"bomFormat":"CycloneDX","specVersion":"1.6"}')
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    real_sbom = release_dir / "api-amd64.cdx.json"
    real_sbom.write_text(outside.read_text())
    manifest = {
        "schema_version": 1,
        "artifact": "api",
        "architecture": "amd64",
        "sbom": "../outside.cdx.json",
        "files": {real_sbom.name: hashlib.sha256(real_sbom.read_bytes()).hexdigest()},
        "components": [],
        "runtimes": {},
        "support": {"ends_on": "2026-12-11"},
    }
    source = release_dir / "api-amd64.inventory.json"
    source.write_text(json.dumps(manifest))

    def run(command, **kwargs):
        raise AssertionError("must not scan before the SBOM binding is verified")

    monkeypatch.setattr(scan, "run", run)
    with pytest.raises(scan.ScanFailure, match="not bound"):
        scan.rescan_inventory(source, tmp_path / "rescans", "trivy")


def test_resolved_audit_requires_every_observed_dependency():
    scan = module()
    observed = [
        {"ecosystem": "pypi", "name": "httpx", "version": "0.28.1"},
        {"ecosystem": "pypi", "name": "anyio", "version": "4.12.1"},
    ]
    clean = {
        "dependencies": [
            {"name": p["name"], "version": p["version"], "vulns": []} for p in observed
        ]
    }
    scan.require_python_audit(clean, observed)
    for broken in [
        {"dependencies": clean["dependencies"][:1]},
        {"dependencies": [dict(d, version="0.0") for d in clean["dependencies"]]},
        {
            "dependencies": [
                dict(d, skip_reason="not found") for d in clean["dependencies"]
            ]
        },
        {
            "dependencies": [
                dict(d, vulns=[{"id": "CVE-example"}]) for d in clean["dependencies"]
            ]
        },
    ]:
        with pytest.raises(scan.ScanFailure):
            scan.require_python_audit(broken, observed)


def test_image_package_names_use_registry_canonical_spelling():
    scan = module()
    result = scan.components_from_trivy(
        {
            "Results": [
                {
                    "Type": "python-pkg",
                    "Packages": [
                        {"Name": "MarkupSafe", "Version": "3.0.3"},
                        {"Name": "google_crc32c", "Version": "1.8.0"},
                    ],
                }
            ]
        }
    )
    assert {p["name"] for p in result} == {"markupsafe", "google-crc32c"}


def test_debian_inventory_keeps_epoch_and_vendor_security_revision():
    scan = module()
    result = scan.components_from_trivy(
        {
            "Results": [
                {
                    "Type": "debian",
                    "Packages": [
                        {
                            "ID": "libssl3@3.0.20-1~deb12u2",
                            "Name": "libssl3",
                            "Version": "3.0.20",
                            "Release": "1~deb12u2",
                        },
                        {
                            "ID": "libllvm19@1:19.1.7-3~deb12u1",
                            "Name": "libllvm19",
                            "Epoch": 1,
                            "Version": "19.1.7",
                            "Release": "3~deb12u1",
                        },
                    ],
                }
            ]
        }
    )
    assert {p["version"] for p in result} == {"3.0.20-1~deb12u2", "1:19.1.7-3~deb12u1"}


def upstream_tags(tags: dict[str, str], commands: list | None = None):
    """Serve matching-refs and annotated tag dates for a stubbed ``gh api``."""
    import hashlib
    import json

    shas = {tag: hashlib.sha1(tag.encode()).hexdigest() for tag in tags}

    def run(command, **kwargs):
        if commands is not None:
            commands.append(command)
        path = command[-1]
        for tag, released in tags.items():
            if path.endswith(f"/git/tags/{shas[tag]}"):
                return json.dumps({"tagger": {"date": f"{released}T12:00:00Z"}})
        return json.dumps(
            [
                {"ref": f"refs/tags/{tag}", "object": {"type": "tag", "sha": sha}}
                for tag, sha in shas.items()
            ]
        )

    return run


def test_runtime_patch_check_uses_upstream_release_tags(monkeypatch, tmp_path):
    from datetime import date

    scan = module()
    commands = []
    monkeypatch.setattr(
        scan,
        "run",
        upstream_tags(
            {"v3.12.14": "2026-08-01", "v3.12.15rc1": "2026-09-01"}, commands
        ),
    )
    today = date(2026, 9, 29)
    out = tmp_path / "runtime.json"
    assert scan.live_runtime_maintenance({"python": "3.12.14"}, out, today) == []
    assert scan.live_runtime_maintenance({"python": "3.12.13"}, out, today) == [
        "python 3.12.13: a later upstream patch is available"
    ]
    assert commands[0][1:3] == [
        "api",
        "repos/python/cpython/git/matching-refs/tags/v3.12.",
    ]
    monkeypatch.setattr(scan, "run", lambda *a, **kw: "[]")
    assert scan.live_runtime_maintenance({"python": "3.12.14"}, out, today)


def test_runtime_patch_check_waits_for_packagers_then_fails(monkeypatch, tmp_path):
    import json
    from datetime import date

    scan = module()
    monkeypatch.setattr(
        scan,
        "run",
        upstream_tags({"openssl-3.5.8": "2026-07-01", "openssl-3.5.9": "2026-09-29"}),
    )
    out = tmp_path / "runtime.json"
    assert (
        scan.live_runtime_maintenance({"openssl": "3.5.8"}, out, date(2026, 10, 13))
        == []
    )
    assert json.loads(out.read_text())["runtimes"][0]["pending"] == {
        "version": "3.5.9",
        "released_on": "2026-09-29",
        "deadline": "2026-10-13",
    }
    assert scan.live_runtime_maintenance(
        {"openssl": "3.5.8"}, out, date(2026, 10, 14)
    ) == ["openssl 3.5.8: a later upstream patch is available"]
    # The window starts at the first missed patch, not the latest one.
    assert scan.live_runtime_maintenance(
        {"openssl": "3.5.7"}, out, date(2026, 9, 30)
    ) == ["openssl 3.5.7: a later upstream patch is available"]


def test_runtime_patch_check_fails_closed_without_a_release_date(monkeypatch, tmp_path):
    from datetime import date

    scan = module()
    monkeypatch.setattr(
        scan,
        "run",
        lambda *a, **kw: (
            '[{"ref":"refs/tags/openssl-3.5.9",'
            '"object":{"type":"tree","sha":"' + "9" * 40 + '"}}]'
        ),
    )
    assert scan.live_runtime_maintenance(
        {"openssl": "3.5.8"}, tmp_path / "runtime.json", date(2026, 9, 29)
    ) == ["openssl 3.5.8: runtime release check failed (ValueError)"]


def test_evaluation_rejects_missing_required_scanner_evidence(tmp_path):
    import hashlib

    scan = module()
    sbom = tmp_path / "api.cdx.json"
    sbom.write_text("{}")
    manifest = {
        "schema_version": 1,
        "artifact": "api",
        "architecture": "arm64",
        "files": {sbom.name: hashlib.sha256(sbom.read_bytes()).hexdigest()},
        "components": [{"ecosystem": "pypi", "name": "example", "version": "1.0"}],
        "runtimes": {"python": "3.12.14"},
        "support": {"ends_on": "2099-01-01"},
    }
    catalog = {
        "schema_version": 1,
        "owner": "Maintainer",
        "reviewed_on": "2026-09-12",
        "expires_on": "2026-10-12",
        "packages": {},
        "runtimes": {},
    }
    errors = scan.evaluate(manifest, tmp_path, tmp_path, catalog, [], online=False)
    assert any("required scanner" in error for error in errors)
    assert not any("unsupported or unreviewed" in error for error in errors)


def test_production_npm_inventory_handles_nested_versions_and_missing_data():
    scan = module()
    tree = {
        "name": "sediment-pi",
        "version": "0.1.0",
        "dependencies": {
            "@scope/example": {
                "version": "1.0.0",
                "dependencies": {"other": {"version": "2.0.0"}},
            },
            "other": {"version": "3.0.0"},
        },
    }
    assert {(p["name"], p["version"]) for p in scan.npm_components(tree)} == {
        ("@scope/example", "1.0.0"),
        ("other", "2.0.0"),
        ("other", "3.0.0"),
    }
    assert scan.npm_components({"name": "sediment-pi", "version": "0.1.0"}) == []
    with pytest.raises(scan.ScanFailure):
        scan.npm_components({"dependencies": {"missing": {"missing": True}}})


def test_image_source_binding_rejects_stale_or_unverified_images():
    scan = module()
    labels = {
        "org.opencontainers.image.revision": "a" * 40,
        "io.sediment.source-digest": "b" * 64,
    }
    scan.require_image_source(labels, "a" * 40, "b" * 64)
    for bad in (
        {},
        dict(labels, **{"io.sediment.source-digest": "unverified"}),
        dict(labels, **{"org.opencontainers.image.revision": "c" * 40}),
    ):
        with pytest.raises(scan.ScanFailure, match="source"):
            scan.require_image_source(bad, "a" * 40, "b" * 64)


def test_scan_identity_rejects_another_image():
    scan = module()
    scan.require_scan_image({"Metadata": {"ImageID": "sha256:a"}}, "sha256:a")
    for report in ({}, {"Metadata": {"ImageID": "sha256:b"}}):
        with pytest.raises(scan.ScanFailure, match="image"):
            scan.require_scan_image(report, "sha256:a")


def test_postgres_runtime_version_handles_vendor_suffix_without_inventing_a_version():
    scan = module()
    assert (
        scan.postgres_version("postgres (PostgreSQL) 17.11 (Debian 17.11-1.pgdg12+2)\n")
        == "17.11"
    )
    assert scan.postgres_version("postgres (PostgreSQL) 17.11\n") == "17.11"
    for invalid in ("", "postgres (PostgreSQL) unknown", "unrelated 17.11"):
        with pytest.raises(scan.ScanFailure):
            scan.postgres_version(invalid)


def test_image_scan_must_cover_each_executed_python_distribution():
    scan = module()
    observed = [
        {"ecosystem": "pypi", "name": "httpx", "version": "0.28.1"},
        {"ecosystem": "pypi", "name": "numpy", "version": "2.5.3"},
    ]
    scan.require_python_scan_coverage(observed, observed)
    with pytest.raises(scan.ScanFailure, match="Python"):
        scan.require_python_scan_coverage(observed, observed[:1])
    with pytest.raises(scan.ScanFailure, match="Python"):
        scan.require_python_scan_coverage(
            observed, [dict(p, version="0.0") for p in observed]
        )


def test_registry_metadata_names_the_github_project_without_a_catalog_source():
    scan = module()
    assert scan.github_repository("https://github.com/psycopg/psycopg") == (
        "psycopg/psycopg",
        True,
    )
    assert scan.github_repository("git+https://github.com/org/name.git") == (
        "org/name",
        True,
    )
    assert scan.github_repository("git@github.com:org/name.git") == ("org/name", True)
    assert scan.github_repository("git+ssh://git@github.com:org/name.git") == (
        "org/name",
        True,
    )
    assert scan.github_repository("ssh://git@github.com:org/name.git") == (
        "org/name",
        True,
    )
    assert scan.github_repository("git+ssh://git@github.com/org/name.git") == (
        "org/name",
        True,
    )
    assert scan.github_repository("ssh://git@github.com:443/owner/repo.git") == (
        "owner/repo",
        True,
    )
    assert scan.github_repository("ssh://git@github.com:443/owner/repo.git#main") == (
        "owner/repo",
        True,
    )
    assert scan.github_repository("git@github.com:org/name.git#v1.2.3") == (
        "org/name",
        True,
    )
    assert scan.github_repository("git+ssh://git@github.com:org/name.git?foo=1") == (
        "org/name",
        True,
    )
    assert scan.github_repository("ssh://git@github.com:org/name/tree/main") == (
        "org/name",
        False,
    )
    assert (
        scan.github_repository("https://example.com/?q=git@github.com:evil/repo")
        is None
    )
    assert scan.github_repository("github:org/name") == ("org/name", True)
    assert scan.github_repository("github:org/name.git#v1.2.3") == ("org/name", True)
    assert scan.github_repository("github:org/name/tree/main") == ("org/name", False)
    assert scan.github_repository("https://github.com/org/name/issues") == (
        "org/name",
        False,
    )
    assert scan.github_repository("https://example.com/github.com/org/name") is None
    psycopg = {
        "project_urls": {
            "Code": "https://github.com/psycopg/psycopg",
            "Funding": "https://github.com/sponsors/dvarrazzo",
            "Issue Tracker": "https://github.com/psycopg/psycopg/issues",
        }
    }
    assert scan.registry_github_repository(psycopg) == "psycopg/psycopg"
    typing_extensions = {
        "project_urls": {
            "Q & A": "https://github.com/python/typing/discussions",
            "Repository": "https://github.com/python/typing_extensions",
        }
    }
    assert scan.registry_github_repository(typing_extensions) == (
        "python/typing_extensions"
    )
    assert (
        scan.registry_github_repository(
            {"project_urls": {"Issue Tracker": "https://github.com/sqlalchemy/mako"}}
        )
        == "sqlalchemy/mako"
    )
    assert scan.registry_github_repository(
        {"repository": {"url": "git+https://github.com/npm/cli.git"}}
    ) == ("npm/cli")
    assert (
        scan.registry_github_repository(
            {"repository": "git+ssh://git@github.com:old/abandoned.git"}
        )
        == "old/abandoned"
    )
    assert scan.registry_github_repository(
        {"repository": "github:left-pad/left-pad"}
    ) == ("left-pad/left-pad")


def test_unlisted_release_passes_until_it_is_withdrawn_or_archived(
    monkeypatch, tmp_path
):
    import json

    scan = module()
    pages = {
        "https://pypi.org/pypi/psycopg/3.3.10/json": {
            "info": {
                "yanked": False,
                "project_urls": {"Code": "https://github.com/psycopg/psycopg"},
            }
        },
        "https://pypi.org/pypi/abandoned/1.0.0/json": {
            "info": {
                "yanked": False,
                "project_urls": {"Source": "https://github.com/old/abandoned"},
            }
        },
        "https://pypi.org/pypi/ssh-abandoned/1.0.0/json": {
            "info": {
                "yanked": False,
                "project_urls": {
                    "Source": "git+ssh://git@github.com:old/abandoned.git#main"
                },
            }
        },
        "https://pypi.org/pypi/local-only/1.0.0/json": {
            "info": {
                "yanked": False,
                "project_urls": {"Homepage": "https://example.com"},
            }
        },
        "https://registry.npmjs.org/left-pad/1.0.0": {
            "deprecated": "superseded",
            "repository": {"url": "git+https://github.com/left-pad/left-pad.git"},
        },
    }

    def json_url(url):
        if url not in pages:
            raise AssertionError(url)
        return pages[url]

    repos = {
        "repos/psycopg/psycopg": {"archived": False, "disabled": False},
        "repos/old/abandoned": {"archived": True, "disabled": False},
        "repos/left-pad/left-pad": {"archived": False, "disabled": False},
    }

    def run(command, **kwargs):
        assert command[:2] == ["gh", "api"]
        return json.dumps(repos[command[2]])

    monkeypatch.setattr(scan, "_json_url", json_url)
    monkeypatch.setattr(scan, "run", run)
    out = tmp_path / "upstream.json"
    assert (
        scan.live_maintenance(
            [{"ecosystem": "pypi", "name": "psycopg", "version": "3.3.10"}],
            {"packages": {}},
            out,
        )
        == []
    )
    assert json.loads(out.read_text())["packages"][0]["source"] == (
        "https://github.com/psycopg/psycopg"
    )
    assert scan.live_maintenance(
        [{"ecosystem": "pypi", "name": "abandoned", "version": "1.0.0"}],
        {},
        out,
    ) == ["abandoned 1.0.0: upstream repository missing, archived, or disabled"]
    assert scan.live_maintenance(
        [{"ecosystem": "pypi", "name": "ssh-abandoned", "version": "1.0.0"}],
        {},
        out,
    ) == ["ssh-abandoned 1.0.0: upstream repository missing, archived, or disabled"]
    assert (
        scan.live_maintenance(
            [{"ecosystem": "pypi", "name": "local-only", "version": "1.0.0"}],
            {},
            out,
        )
        == []
    )
    assert scan.live_maintenance(
        [{"ecosystem": "npm", "name": "left-pad", "version": "1.0.0"}],
        {},
        out,
    ) == ["left-pad 1.0.0: registry metadata missing, withdrawn, or deprecated"]


def test_latest_stable_window_does_not_require_a_version_allowlist(
    monkeypatch, tmp_path
):
    scan = module()

    def json_url(url):
        if url.endswith("/1.0/json"):
            return {"info": {"yanked": False, "project_urls": {}}}
        if url == "https://pypi.org/pypi/idna/json":
            return {"releases": {"1.0": [{}], "3.21": [{}]}}
        raise AssertionError(url)

    monkeypatch.setattr(scan, "_json_url", json_url)
    errors = scan.live_maintenance(
        [{"ecosystem": "pypi", "name": "idna", "version": "1.0"}],
        {"packages": {"pypi/idna": {"support_window": "latest_stable"}}},
        tmp_path / "upstream.json",
    )
    assert errors == [
        "idna 1.0: installed release is outside upstream latest-version support"
    ]
