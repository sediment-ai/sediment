# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI boundary checks for the JSON-only lifecycle report."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _Report:
    org_id: str


def test_lifecycle_report_prints_one_json_object(monkeypatch, capsys) -> None:
    @contextmanager
    def store(*args, **kwargs):
        yield SimpleNamespace()

    monkeypatch.setattr(_common, "one_shot_fact_store", store)
    monkeypatch.setattr(_common, "MirrorManager", lambda path: object())
    report = _Report("acme")
    monkeypatch.setattr(
        lifecycle_report,
        "generate_accepted_work_lifecycle_report",
        lambda *args, **kwargs: report,
    )

    assert lifecycle_report.main(["--org", "acme", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.out == '{"org_id": "acme"}\n'
    assert captured.err == ""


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
