# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run the verification entry point, including its failure and cleanup paths."""

import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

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
    assert {path.name for path in evidence.iterdir()} == {
        "manifest.json",
        "ingest-response.json",
        "commands.log",
        "facts.txt",
        "historical.json",
        "windowed.json",
        "assertions.json",
    }
    contents = "".join(path.read_text() for path in evidence.iterdir())
    for forbidden in ("postgresql", "canary", "Bearer ", "SEDIMENT_"):
        assert forbidden not in contents
    return evidence, manifest, json.loads((evidence / "assertions.json").read_text())


def test_model_report_history():
    evidence, manifest, comparison = run_proof([SKILL / "bin/prove", FEATURE], 0)
    fixture = (SKILL / f"fixtures/{FEATURE}.json").read_bytes()
    assert manifest["fixture_sha256"] == hashlib.sha256(fixture).hexdigest()
    assert manifest["stage"] == "complete"
    assert comparison["passed"]
    actual = comparison["actual"]
    assert actual == comparison["expected"]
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


def test_setup_failure_cannot_pass(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SKILL / "bin"))
    import model_report_history as driver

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
    assert not Path(manifest["home"]).exists()
    assert not json.loads((evidence / "assertions.json").read_text())["passed"]
