# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator rendering tests for the canonical attribution-share contract."""

from datetime import UTC, datetime

from sediment_cli.reports._common import render
from sediment_derive import Provenance, RepositoryIdentity
from sediment_derive.attribution_share import RepoAttributionShare
from sediment_export.outcome_report import attribution_share_row_payload


def test_text_report_renders_canonical_git_notes_fields(capsys) -> None:
    row = RepoAttributionShare(
        org_id="acme",
        repo="acme/service",
        repository_identity=RepositoryIdentity("github", "github.com", "101"),
        window_start=datetime(2026, 8, 1, tzinfo=UTC),
        window_end=datetime(2026, 8, 8, tzinfo=UTC),
        agent_plausible_commits=4,
        git_notes_attributed=3,
        jaccard_attributed=1,
        unattributed=0,
        git_notes_share=0.75,
        git_notes_share_ci=(0.3, 0.95),
        provenance=Provenance(policy_version="1", quarantine_revision=0),
    )

    render(attribution_share_row_payload(row))
    output = capsys.readouterr().out
    assert "git_notes_share: 0.75" in output
    assert "agent_plausible_commits: 4" in output
    assert "git_notes_attributed: 3" in output


def test_text_distinguishes_same_label_lifetimes(capsys):
    rows = [
        RepoAttributionShare(
            org_id="acme",
            repo="acme/service",
            repository_identity=RepositoryIdentity("github", "github.com", identifier),
            window_start=datetime(2026, 8, 1, tzinfo=UTC),
            window_end=datetime(2026, 8, 8, tzinfo=UTC),
            agent_plausible_commits=1,
            git_notes_attributed=1,
            jaccard_attributed=0,
            unattributed=0,
            git_notes_share=1.0,
            git_notes_share_ci=(0.2, 1.0),
            provenance=Provenance("test", 0),
        )
        for identifier in ("101", "202")
    ]
    render([attribution_share_row_payload(row) for row in rows])
    rendered = capsys.readouterr().out
    assert rendered.count("acme/service") == 2
    assert all(
        f"repository_id: {identifier}" in rendered for identifier in ("101", "202")
    )
