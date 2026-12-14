# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise workflow routing against Git histories and run the summary gates."""

import subprocess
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
        ("ci", "suite", "scope"),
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
    steps = jobs["suite"]["steps"]
    commands = [s.get("run", "") for s in steps]
    database = next(i for i, c in enumerate(commands) if "docker build --pull" in c)
    assert commands.index("uv run ruff check .") < database
    assert commands.index("uv run ruff format --check .") < database
    prose = next(s for s in steps if s.get("name") == "Check prose contracts")
    assert prose["if"] == "steps.scope.outputs.full == 'false'"
    for token in (
        "scripts/tests/test_check_docs.py",
        "cli/tests/test_pilot_enrollment.py",
        "test_release_rehearsal_block",
    ):
        assert token in prose["run"]
    for step in steps + jobs["compose-and-rehearsal"]["steps"]:
        if any(
            t in step.get("run", "")
            for t in (
                "docker build --pull",
                "sediment db upgrade",
                "test_pilot_compose.py",
                "scripts/release_rehearsal.py",
                "pytest -q -m",
                "pytest -q -n",
            )
        ):
            assert step["if"] == "steps.scope.outputs.full == 'true'"


@pytest.mark.parametrize(
    "name,job,selector",
    [
        ("ci", "test", None),
        ("security", "security", "SCANS"),
        ("shims", "shims", "SHIMS"),
    ],
)
def test_summary_rejects_failed_or_missing_work(name, job, selector):
    step = workflow(name)["jobs"][job]["steps"][-1]
    env = dict.fromkeys(step["env"], "success")
    if selector:
        env[selector] = "true"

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
        for state in ("failure", "cancelled", "skipped", ""):
            assert not passes(env | {key: state}), (key, state)
    if selector:
        first = "SOURCE_RESULT" if name == "security" else "SCOPE_RESULT"
        skipped = dict.fromkeys(env, "skipped") | {selector: "false", first: "success"}
        assert passes(skipped)
        assert not passes(skipped | {first: "failure"})
