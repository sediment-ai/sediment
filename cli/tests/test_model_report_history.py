# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run the verification entry point, including its failure and cleanup paths."""

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

SKILL = Path(__file__).resolve().parents[2] / ".skills/verify-sediment"
FEATURE = "model-report-history"


def run_proof(command, expected_exit):
    env = os.environ.copy()
    for name in (
        "DATABASE",
        "TEST_DATABASE",
        "MIGRATOR_DATABASE",
        "BOOTSTRAP_DATABASE",
    ):
        env[f"SEDIMENT_{name}_URL"] = "postgresql://canary:private@127.0.0.1:1/trap"
    env.update(PGHOSTADDR="192.0.2.1", SEDIMENT_OPERATOR_TOKEN="canary")
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=240
    )
    assert result.returncode == expected_exit, result.stderr
    evidence = Path(result.stdout.strip())
    manifest = json.loads((evidence / "manifest.json").read_text())
    assert manifest["exit_code"] == expected_exit
    assert not Path(manifest["home"]).exists()
    for key in ("postgres_pid", "server_pid"):
        with pytest.raises(ProcessLookupError):
            os.kill(manifest[key], 0)
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", manifest["port"])) != 0
    required = {"manifest.json", "commands.log", "assertions.json"}
    if manifest["feature"] == FEATURE:
        required.update(
            {"ingest-response.json", "facts.txt", "historical.json", "windowed.json"}
        )
    elif expected_exit == 0 or manifest["stage"] == "comparison":
        required.add("digests.json")
    assert {path.name for path in evidence.iterdir()} == required
    contents = "".join(path.read_text() for path in evidence.iterdir())
    for forbidden in (
        "postgresql",
        "canary",
        "Bearer ",
        "SEDIMENT_",
        "Implement control",
        "def target(",
        "completion_id",
        "prompt",
        "record_json",
    ):
        assert forbidden not in contents
    return evidence, manifest, json.loads((evidence / "assertions.json").read_text())


def test_model_report_history():
    command = [SKILL / "bin/prove", FEATURE]
    first, previous, _ = run_proof(command, 0)
    evidence, manifest, comparison = run_proof(command, 0)
    assert first != evidence
    assert previous["home"] != manifest["home"]
    assert previous["org"] != manifest["org"]
    assert (first / "assertions.json").read_bytes() == (
        evidence / "assertions.json"
    ).read_bytes()
    assert (
        manifest["revision"]
        == subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=SKILL, text=True
        ).strip()
    )
    fixture = (SKILL / f"fixtures/{FEATURE}.json").read_bytes()
    assert manifest["fixture_sha256"] == hashlib.sha256(fixture).hexdigest()
    assert manifest["stage"] == "complete"
    assert comparison["passed"]
    actual = comparison["actual"]
    assert actual == comparison["expected"]
    assert actual["ingest"] == json.loads(
        (evidence / "ingest-response.json").read_text()
    )
    assert actual["facts"] == {
        "developer_decisions": {"total": 1, "visible": 1},
        "inference_calls": {"total": 0, "visible": 0},
    }
    log = (evidence / "commands.log").read_text()
    report = f"sediment report model --org {manifest['org']} --json"
    assert f"{report}\nexit 0" in log
    assert f"{report} --since-days 1\nexit 0" in log
    assert actual["historical"]["abandonment"]["derivation_skipped"] == {
        "session_commit_unobserved": 1
    }
    assert actual["windowed"]["abandonment"]["derivation_skipped"] == {}
    for name in ("historical", "windowed"):
        assert actual[name]["rows"] == []
        assert json.loads((evidence / f"{name}.json").read_text()) == actual[name]


def test_missing_historical_count_fails():
    # Corrupt only the real historical CLI response, before the driver parses it.
    script = """
import json, runpy, subprocess, sys
original = subprocess.run
def missing_count(args, **kwargs):
    result = original(args, **kwargs)
    if args[1:3] == ["report", "model"] and "--since-days" not in args:
        payload = json.loads(result.stdout)
        del payload["abandonment"]["derivation_skipped"]["session_commit_unobserved"]
        result.stdout = json.dumps(payload)
    return result
subprocess.run = missing_count
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    _, manifest, comparison = run_proof(
        [
            sys.executable,
            "-c",
            script,
            SKILL / "bin/model_report_history.py",
            "test",
            port,
        ],
        1,
    )
    assert manifest["stage"] == "comparison"
    assert not comparison["passed"]
    assert comparison["actual"]["historical"]["abandonment"]["derivation_skipped"] == {}


@pytest.fixture
def driver(monkeypatch):
    monkeypatch.syspath_prepend(str(SKILL / "bin"))
    import model_report_history

    return model_report_history


def test_conflicting_rows_cannot_hide_a_model(driver):
    with pytest.raises(ValueError, match="duplicate JSON key"):
        driver.report_fields(
            '{"rows":[{}],"rows":[],"abandonment":{"derivation_skipped":{}}}'
        )


def test_invalid_health_version_fails(driver, tmp_path):
    credentials = tmp_path / "server.env"
    credentials.touch(mode=0o600)
    server = Mock()
    server.poll.return_value = None
    client = Mock()
    client.get.return_value = httpx.Response(
        200, json={"status": "ok", "version": True}
    )
    with pytest.raises(ValueError, match="unhealthy server"):
        driver.wait_ready(client, server, credentials)


def test_boolean_ingest_counts_cannot_pass(driver, tmp_path):
    credentials = tmp_path / "server.env"
    credentials.write_text("SEDIMENT_API_BEARER_TOKEN=canary")
    client = Mock()
    client.post.return_value = httpx.Response(
        200, json={"stored": True, "duplicates": False, "skipped": {}}
    )
    expected = {"stored": 1, "duplicates": 0, "skipped": {}}
    with pytest.raises(ValueError, match="unexpected ingest response"):
        driver.post_decision(client, credentials, b"{}", expected, io.StringIO())


def test_setup_failure_cannot_pass(driver, monkeypatch, capsys):
    def unavailable(home, password):
        raise RuntimeError("private setup diagnostic")

    monkeypatch.setattr(driver, "managed_postgres", unavailable)
    assert driver.main("test", "12345") == 1
    output = capsys.readouterr()
    assert "private setup diagnostic" not in output.err
    evidence = Path(output.out.strip())
    manifest = json.loads((evidence / "manifest.json").read_text())
    assert manifest["exit_code"] == 1
    assert manifest["stage"] == "setup"
    fixture = (SKILL / f"fixtures/{FEATURE}.json").read_bytes()
    assert manifest["fixture_sha256"] == hashlib.sha256(fixture).hexdigest()
    assert not Path(manifest["home"]).exists()
    assert not json.loads((evidence / "assertions.json").read_text())["passed"]


@pytest.mark.parametrize("feature", ["quarantine-visibility", "sft-export"])
def test_quarantine_proof(feature):
    evidence, manifest, comparison = run_proof([SKILL / "bin/prove", feature], 0)
    assert manifest["feature"] == feature
    assert manifest["stage"] == "complete"
    fixture = SKILL / f"fixtures/{feature}.json"
    assert (
        manifest["fixture_sha256"] == hashlib.sha256(fixture.read_bytes()).hexdigest()
    )
    assert comparison["passed"]
    actual = comparison["actual"]
    assert (
        actual
        == comparison["expected"]
        == json.loads((SKILL / f"fixtures/{feature}.expected.json").read_text())
    )
    digests = json.loads((evidence / "digests.json").read_text())
    members = digests["membership"]
    assert members[0] == members[-1] != members[-2]
    assert actual["members"][-2] == ["control"]
    log = (evidence / "commands.log").read_text()
    assert log.count("POST /ingest/gateway 200") == 2
    assert log.count("sediment quarantine-log --all") == len(members)
    if feature == "quarantine-visibility":
        assert members[0] == members[1]
        assert actual["visible"] == [2, 2, 1, 2]
        assert actual["actions"] == [[], [], ["quarantine"], ["quarantine", "release"]]
    else:
        assert actual["rows"] == [2, 1, 2]
        assert actual["revision"] == [0, 1, 2]
        assert digests["original"] == [digests["bundles"][0]] * 3
        assert len(set(digests["bundles"])) == 3
        assert len(set(digests["exports"])) == 3
        for i in range(3):
            assert f"sediment derive --out bundle-{i}\nexit 0" in log
            assert (
                f"sediment export sft --from bundle-{i} --recipe sft_curated --out export-{i}\nexit 0"
                in log
            )


@pytest.mark.parametrize(
    ("feature", "fault", "stage"),
    [
        ("quarantine-visibility", "visibility", "comparison"),
        ("sft-export", "live", "export"),
        ("sft-export", "late-missing", "integrity"),
        ("sft-export", "late-mutation", "integrity"),
        ("sft-export", "stale", "export"),
        ("sft-export", "missing", "export"),
        ("sft-export", "bundle", "export"),
    ],
)
def test_quarantine_corruption_fails(feature, fault, stage):
    # After release the first export has the right membership but stale provenance.
    script = """
import runpy, shutil, subprocess, sys
from pathlib import Path
original = subprocess.run
fault = sys.argv.pop(1)
def corrupt(args, **kwargs):
    if fault == "live" and args[1:3] == ["export", "sft"]:
        # Simulate ignoring the bundle and taking the real direct export path.
        index = args.index("--from")
        args = args[:index] + args[index+2:]
    result = original(args, **kwargs)
    if args[1:2] == ["release"] and result.returncode == 0:
        home = Path(kwargs["cwd"])
        if fault == "late-missing":
            (home / "export-1").rename(home / "moved-export")
        if fault == "late-mutation":
            (home / "bundle-1" / "rollouts.jsonl").write_bytes(b"")

    if args[1:2] == ["facts"] and fault == "visibility":
        result.stdout = "\\n".join("inference_calls 2 2" if line.split()[:1] == ["inference_calls"] else line for line in result.stdout.splitlines())
    if args[1:3] == ["export", "sft"] and result.returncode == 0:
        home = Path(kwargs["cwd"])
        out = home / args[-1]
        if fault == "bundle" and out.name == "export-1":
            (home / "bundle-1" / "rollouts.jsonl").unlink()
        if fault == "missing" and out.name == "export-1":
            next(out.glob("*.jsonl")).unlink()
        if fault == "stale" and out.name == "export-2":
            shutil.rmtree(out)
            shutil.copytree(home / "export-0", out)
    return result
subprocess.run = corrupt
sys.argv.pop(0)
sys.path.insert(0,str(Path(sys.argv[0]).parent))
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    evidence, manifest, comparison = run_proof(
        [
            sys.executable,
            "-c",
            script,
            fault,
            SKILL / "bin/quarantine.py",
            "test",
            port,
            feature,
        ],
        1,
    )
    assert manifest["stage"] == stage
    assert not comparison["passed"]
    if fault == "visibility":
        assert comparison["actual"]["visible"] == [2, 2, 2, 2]
    else:
        expected_rows = {
            "live": [],
            "stale": [2, 1],
            "late-missing": [2, 1, 2],
            "late-mutation": [2, 1, 2],
        }
        assert comparison["actual"]["rows"] == expected_rows.get(fault, [2])
        if fault == "live":
            log = (evidence / "commands.log").read_text()
            assert "export-0\nexit 0" not in log
            assert "export-0\nexit " in log
        assert "sediment server exit" in (evidence / "commands.log").read_text()
