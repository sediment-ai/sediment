# SPDX-License-Identifier: AGPL-3.0-or-later

import click

from sediment_cli import capture, cli, ui


def test_doctor_display_preserves_plain_output_and_exit(monkeypatch, capsys):
    monkeypatch.setattr(capture, "_agents", lambda: ())
    monkeypatch.setattr(capture.git, "_git", lambda *_: None)
    monkeypatch.setattr(
        capture, "_doctor_log", lambda: ("info", "attribution log", "no misses")
    )
    monkeypatch.setattr(
        capture,
        "_doctor_server",
        lambda: ("FAIL", "server[http://localhost\x1b]", "ref\nused"),
    )
    monkeypatch.delenv("SEDIMENT_EVENTS_ENDPOINT", raising=False)
    monkeypatch.delenv("SEDIMENT_DELIVERY_DIR", raising=False)
    assert cli.main(["doctor"]) == 1
    plain = capsys.readouterr()
    assert plain.out == (
        "info  fleet template: init.templateDir unset\n"
        "info  attribution log: no misses\n"
        "FAIL  server[http://localhost]: refused\n"
        "info  capture endpoint: SEDIMENT_EVENTS_ENDPOINT is unset; hook delivery is disabled\n"
        "info  delivery: best_effort; buffering is disabled\n"
    )
    monkeypatch.setattr(ui, "on", lambda *args, **kwargs: True)
    monkeypatch.setenv("COLUMNS", "48")
    assert cli.main(["doctor"]) == 1
    styled = capsys.readouterr()
    assert plain.err == "\n1 check(s) failed.\n"
    assert styled.err == "\n  Failed checks  1\n"
    assert "✗ Server\n    http://localhost\n    refused" in styled.out
    assert "  Connection\n" in styled.out and "  Delivery\n" in styled.out
    assert max(map(len, styled.out.splitlines())) <= 48


def test_doctor_copyable_remedy(monkeypatch, tmp_path):
    monkeypatch.setattr(ui, "on", lambda *args, **kwargs: True)
    monkeypatch.setenv("HOME", str(tmp_path))
    detail = f"missing in {tmp_path}/.codex/hooks.json; run install"
    row = click.unstyle(capture._finding("FAIL", "codex hook", detail, ""))
    assert "✗ Codex hook" in row and "~/.codex/hooks.json" in row
    assert row.endswith("→ sediment install")


def test_server_command_and_urls_survive_narrow_terminal(monkeypatch):
    monkeypatch.setattr(ui, "on", lambda *args, **kwargs: True)
    monkeypatch.setenv("HOME", "/")
    monkeypatch.setenv("COLUMNS", "40")
    detail = (
        "upgrade with uv tool install --python 3.12 --upgrade 'sediment-cli==1.2.3'"
    )
    line = click.unstyle(
        capture._finding("info", "server[http://localhost]", detail, "")
    )
    assert detail in line and "http://localhost" in line
    assert "/v1/events" in capture._finding("info", "endpoint", "/v1/events", "")


def test_worker_recovery_command_stays_copyable(monkeypatch):
    monkeypatch.setattr(ui, "on", lambda *args, **kwargs: True)
    monkeypatch.setenv("COLUMNS", "80")
    detail = "worker is not running; supervise sediment delivery replay --watch"
    row = click.unstyle(capture._finding("FAIL", "delivery", detail, ""))
    assert row.endswith("→ sediment delivery replay --watch")
