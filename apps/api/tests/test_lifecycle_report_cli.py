# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI boundary checks for the JSON-only lifecycle report."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sediment_cli.reports import _common, lifecycle_report


def test_lifecycle_report_requires_json() -> None:
    import click

    with pytest.raises(click.MissingParameter) as exc_info:
        lifecycle_report.command.make_context("lifecycle", ["--org", "acme"])
    assert exc_info.value.exit_code == 2


def test_lifecycle_report_accepts_json() -> None:
    args = lifecycle_report.command.make_context(
        "lifecycle", ["--org", "acme", "--json"]
    )
    assert args.params["org"] == "acme"
    assert args.params["as_json"] is True


def test_lifecycle_report_prints_one_json_object(
    postgres_database_url, tmp_path, capsys
) -> None:
    args = [
        "--org",
        "acme",
        "--json",
        "--database-url",
        postgres_database_url,
        "--mirror-path",
        str(tmp_path / "mirrors"),
    ]
    assert lifecycle_report.main(args) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["org_id"] == "acme"
    assert payload["policy"]["policy_version"] == "3"
    assert payload["accepted_work"]["accepted_calls"] == 0
    assert captured.out == json.dumps(payload, sort_keys=True) + "\n"
    assert captured.err == ""


def test_lifecycle_cli_rejects_invalid_payload_without_echoing_values(
    postgres_database_url, tmp_path, monkeypatch, capsys
) -> None:
    generate = lifecycle_report.generate_accepted_work_lifecycle_report

    def malformed(*args):
        report = generate(*args)
        return replace(report, stratum_skips={"private-value": 1})

    monkeypatch.setattr(
        lifecycle_report, "generate_accepted_work_lifecycle_report", malformed
    )
    args = [
        "--org",
        "acme",
        "--json",
        "--database-url",
        postgres_database_url,
        "--mirror-path",
        str(tmp_path / "mirrors"),
    ]
    assert lifecycle_report.main(args) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        captured.err
        == "error: couldn't generate lifecycle report: invalid lifecycle report\n"
    )


def test_lifecycle_report_sends_generation_error_to_stderr(monkeypatch, capsys) -> None:
    @contextmanager
    def store(*args, **kwargs):
        yield SimpleNamespace()

    monkeypatch.setattr(_common, "one_shot_fact_store", store)
    monkeypatch.setattr(_common, "MirrorManager", lambda path: object())

    def fail(*args, **kwargs):
        raise ValueError("broken evidence")

    monkeypatch.setattr(
        lifecycle_report, "generate_accepted_work_lifecycle_report", fail
    )

    assert lifecycle_report.main(["--org", "acme", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "broken evidence" in captured.err
