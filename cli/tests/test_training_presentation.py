# SPDX-License-Identifier: AGPL-3.0-or-later
from sediment_cli import store, ui


def test_training_summary_preserves_plain_output(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "pairs.jsonl"

    def summary():
        store._rows("pairs projected", 1234, {"no_evidence": 12})
        store._summary(
            dataset_diagnostics={"rows_by_split": {"train": 1234}}, excluded={}
        )
        store._print_written({str(path): 1234})
        return capsys.readouterr().out

    assert summary() == (
        "pairs projected: 1234  skipped: {'no_evidence': 12}\n"
        "dataset diagnostics: {'rows_by_split': {'train': 1234}}\n"
        "excluded: {}\n"
        f"wrote {path} (1234 rows)\n"
    )
    monkeypatch.setattr(ui, "on", lambda stream=None: True)
    styled = summary()
    assert "{" not in styled
    assert "no_evidence" in styled and "train" in styled
    assert "None" in styled and "~/pairs.jsonl" in styled
    assert styled.count("1,234") == 3
