# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise workflow routing against Git histories and run the summary gates."""

import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

from scripts import ci_preflight as scope

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repository(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    for name in ("README.md", "uv.lock"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original\n")
    git("add", ".")
    git("commit", "-qm", "base")
    return tmp_path, git, git("rev-parse", "HEAD")


def decisions(root, event, base):
    return (
        scope.requires_full_validation(root, event, base),
        scope.requires_shim_validation(root, event, base),
        scope.requires_artifact_scans(root, event, base),
    )


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize(
    "name,full,shims,scans",
    [
        ("README.md", False, False, False),
        (".skills/example/SKILL.md", False, False, False),
        ("docs/operate/security.md", False, False, False),
        ("docker/postgres/README.md", False, False, False),
        ("docs/reference/api.md", True, False, False),
        ("docs/exports/consumers.md", True, False, False),
        ("docs/operate/agent-guide.md", True, False, False),
        ("openapi.yaml", True, False, False),
        ("cli/hatch_build.py", True, True, False),
        ("cli/sediment_cli/capture.py", True, True, False),
        ("cli/sediment_cli/attribution.py", True, True, False),
        ("scripts/ci_preflight.py", True, True, False),
        ("scripts/tests/test_ci_preflight.py", True, True, False),
        (".github/workflows/shims.yml", True, True, False),
        ("shims/pi/package.json", True, True, False),
        ("shims/pi/package-lock.json", True, True, True),
        ("uv.lock", True, True, True),
        ("pyproject.toml", True, True, True),
        ("cli/pyproject.toml", True, True, True),
        ("packages/core/pyproject.toml", True, False, True),
        ("docker/tests/test_container_images.py", True, False, False),
        ("Dockerfile", True, False, True),
        ("docker/postgres/Dockerfile", True, False, True),
        ("docker-compose.yml", True, False, True),
        (".dockerignore", True, False, True),
        (".env.example", True, False, True),
        ("scripts/create_deploy_env.py", True, False, True),
        ("security/vex.json", True, False, True),
        (".github/workflows/security.yml", True, False, True),
    ],
)
def test_selection(repository, event, name, full, shims, scans):
    root, git, base = repository
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n")
    git("add", ".")
    git("commit", "-qm", "edit")
    assert decisions(root, event, base) == (full, shims, scans)


@pytest.mark.parametrize(
    "mutation", ["delete", "rename", "mixed", "symlink", "executable"]
)
def test_prose_cannot_hide_other_changes(repository, mutation):
    root, git, base = repository
    path = root / "README.md"
    path.write_text("prose\n")
    if mutation == "delete":
        (root / "uv.lock").unlink()
    elif mutation == "rename":
        git("mv", "uv.lock", "moved.md")
    elif mutation == "mixed":
        (root / "uv.lock").write_text("new")
    elif mutation == "symlink":
        path.unlink()
        path.symlink_to("uv.lock")
    else:
        path.chmod(0o755)
    git("add", "-A")
    git("commit", "-qm", "changes")
    selected = mutation in {"delete", "rename", "mixed"}
    assert decisions(root, "pull_request", base) == (True, selected, selected)


@pytest.mark.parametrize(
    "event,base",
    [
        ("workflow_dispatch", None),
        ("workflow_call", None),
        ("schedule", None),
        ("pull_request", ""),
        ("merge_group", "0" * 40),
        ("push", "--output=/tmp/unsafe"),
        ("pull_request", "empty"),
    ],
)
def test_fallback_runs_every_check(repository, event, base):
    root, git, original = repository
    if base != "empty":
        (root / "README.md").write_text("prose")
        git("commit", "-qam", "edit")
        assert decisions(root, "push", original) == (False, True, True)
    assert decisions(root, event, original if base in (None, "empty") else base) == (
        True,
        True,
        True,
    )


def workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / f"{name}.yml").read_text())


@pytest.mark.parametrize(
    "name,job,selector",
    [
        ("ci", "preflight", "scope"),
        ("ci", "compose-and-rehearsal", "scope"),
        ("security", "source", "scans"),
        ("shims", "shims", "shims"),
    ],
)
def test_scope_uses_complete_history_and_ready_prs(name, job, selector):
    config = workflow(name)
    events = config.get("on", config.get(True))
    assert "ready_for_review" in events["pull_request"]["types"]
    assert not {"paths", "paths-ignore"}.intersection(events["pull_request"])
    steps = config["jobs"][job]["steps"]
    checkout = next(
        s for s in steps if s.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0
    step = next(s for s in steps if s.get("id") == "scope")
    assert f"ci_preflight.py {selector}" in step["run"]
    assert "github.event.merge_group.base_sha" in step["env"]["CI_BASE_SHA"]


def test_suite_gates():
    jobs = workflow("ci")["jobs"]
    assert jobs["test"]["needs"] == ["suite", "compose-and-rehearsal"]
    assert jobs["suite"]["needs"] == ["preflight", "pytest", "pytest-selected"]
    assert jobs["suite"]["if"].startswith("always() &&")
    assert jobs["pytest"]["needs"] == "preflight"
    assert (
        jobs["pytest"]["if"]
        == "needs.preflight.outputs.full == 'true' && needs.preflight.outputs.pytest_scope != 'selected'"
    )
    assert jobs["pytest-selected"]["needs"] == "preflight"
    assert (
        jobs["pytest-selected"]["if"]
        == "needs.preflight.outputs.full == 'true' && needs.preflight.outputs.pytest_scope == 'selected'"
    )
    assert jobs["preflight"]["outputs"]["full"] == "${{ steps.scope.outputs.full }}"
    assert (
        jobs["preflight"]["outputs"]["pytest_scope"]
        == "${{ steps.scope.outputs.pytest_scope }}"
    )
    steps = jobs["preflight"]["steps"]
    commands = [s.get("run", "") for s in steps]
    assert "uv run ruff check ." in commands
    assert "uv run ruff format --check ." in commands
    assert "uv run --locked ty check @scripts/ty-files.txt" in commands
    assert "uv run python scripts/check_test_quality.py" in commands
    assert not any("docker build --pull" in c for c in commands)
    prose = next(s for s in steps if s.get("name") == "Check prose contracts")
    assert prose["if"] == "steps.scope.outputs.full == 'false'"
    for token in (
        "scripts/tests/test_check_docs.py",
        "cli/tests/test_pilot_enrollment.py",
        "test_release_rehearsal_block",
    ):
        assert token in prose["run"]
    for step in jobs["compose-and-rehearsal"]["steps"]:
        if any(
            t in step.get("run", "")
            for t in (
                "docker build --pull",
                "test_pilot_compose.py",
                "scripts/release_rehearsal.py",
            )
        ):
            assert step["if"] == "steps.scope.outputs.full == 'true'"


def test_pytest_matrix_partitions_collection():
    job = workflow("ci")["jobs"]["pytest"]
    shards = job["strategy"]["matrix"]["shard"]
    assert shards.count("isolated") == 1

    def collect(*args):
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", *args],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        nodes = result.stdout.split("\n\n", 1)[0].splitlines()
        assert nodes and all("::" in node for node in nodes)
        return Counter(nodes)

    expected = collect()
    actual = collect("-m", "cluster_roles") + collect("-m", "serial")
    sizes = []
    for shard in shards:
        if shard != "isolated":
            selected = collect(
                "-m", "not cluster_roles and not serial", f"--ci-shard={shard}"
            )
            sizes.append(selected.total())
            actual.update(selected)
    assert max(sizes) - min(sizes) <= 1
    assert actual == expected
    assert set(actual.values()) == {1}


@pytest.mark.parametrize(
    "name,job,selector",
    [
        ("ci", "test", None),
        ("ci", "suite", "FULL"),
        ("security", "security", "SCANS"),
        ("shims", "shims", "SHIMS"),
    ],
)
def test_summary_rejects_failed_or_missing_work(name, job, selector):
    step = workflow(name)["jobs"][job]["steps"][-1]
    env = dict.fromkeys(step["env"], "success")
    if selector:
        env[selector] = "true"
    if name == "ci" and job == "suite":
        # Full matrix path: selected pytest stays skipped.
        env["SCOPE"] = "full"
        env["SELECTED_RESULT"] = "skipped"

    def passes(values):
        return (
            subprocess.run(
                ["bash", "-euo", "pipefail", "-c", step["run"]],
                env=values,
                capture_output=True,
            ).returncode
            == 0
        )

    assert passes(env)
    for key in env:
        if name == "ci" and job == "suite" and key == "SCOPE":
            # Routing label; covered by test_suite_accepts_selected_pytest_path.
            continue
        for state in ("failure", "cancelled", "skipped", ""):
            if (
                name == "ci"
                and job == "suite"
                and key == "SELECTED_RESULT"
                and state == "skipped"
            ):
                continue
            assert not passes(env | {key: state}), (key, state)
    if selector:
        first = {
            "ci": "PREFLIGHT",
            "security": "SOURCE_RESULT",
            "shims": "SCOPE_RESULT",
        }[name]
        skipped = dict.fromkeys(env, "skipped") | {selector: "false", first: "success"}
        if name == "ci" and job == "suite":
            skipped["SCOPE"] = "full"
        assert passes(skipped)
        assert not passes(skipped | {first: "failure"})


def test_suite_accepts_selected_pytest_path():
    step = workflow("ci")["jobs"]["suite"]["steps"][-1]
    env = {
        "PREFLIGHT": "success",
        "FULL": "true",
        "SCOPE": "selected",
        "PYTEST_RESULT": "skipped",
        "SELECTED_RESULT": "success",
    }
    assert (
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", step["run"]],
            env=env,
            capture_output=True,
        ).returncode
        == 0
    )


@pytest.mark.parametrize(
    "paths,expected_scope",
    [
        (("packages/export/tests/test_dpo.py",), "selected"),
        (("packages/export/sediment_export/dpo.py",), "full"),
        (("packages/export/tests/test_dpo.py", "pyproject.toml"), "full"),
        (("conftest.py",), "full"),
        (("packages/core/sediment_core/alembic/versions/0001_x.py",), "full"),
        (("schemas/fact/session.json",), "full"),
    ],
)
def test_pytest_selection_is_conservative(repository, paths, expected_scope):
    root, git, base = repository
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("changed\n")
        git("add", ".")
    git("commit", "-qm", "edit")
    # Seed selectable modules so HEAD resolves files for the selected path.
    assert scope.pytest_selection(root, "pull_request", base)[0] == expected_scope
    assert scope.pytest_selection(root, "push", base) == ("full", ())
