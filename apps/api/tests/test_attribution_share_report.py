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
        session_commit_observation_attributed=3,
        token_similarity_attributed=1,
        unattributed=0,
        session_commit_observation_share=0.75,
        session_commit_observation_share_ci=(0.3, 0.95),
        provenance=Provenance(policy_version="1", quarantine_revision=0),
    )

    render(attribution_share_row_payload(row))
    output = capsys.readouterr().out
    assert "session_commit_observation_share: 0.75" in output
    assert "agent_plausible_commits: 4" in output
    assert "session_commit_observation_attributed: 3" in output


def test_text_distinguishes_same_label_lifetimes(capsys):
    rows = [
        RepoAttributionShare(
            org_id="acme",
            repo="acme/service",
            repository_identity=RepositoryIdentity("github", "github.com", identifier),
            window_start=datetime(2026, 8, 1, tzinfo=UTC),
            window_end=datetime(2026, 8, 8, tzinfo=UTC),
            agent_plausible_commits=1,
            session_commit_observation_attributed=1,
            token_similarity_attributed=0,
            unattributed=0,
            session_commit_observation_share=1.0,
            session_commit_observation_share_ci=(0.2, 1.0),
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


def test_report_selects_exact_window_and_repository_before_candidate_limit(
    postgres_store, ontology_facts, ontology_history, tmp_path
):
    from datetime import timedelta
    from sediment_core import InferenceCall, Push
    from sediment_derive import MirrorManager
    from sediment_export.outcome_report import derive_model_report_attribution_share
    from packages.export.tests.ontology_fixtures import START, CUTOFF, deliver

    mirrors = MirrorManager(tmp_path / "mirrors")
    deliver(postgres_store, mirrors, ontology_facts)
    original = next(
        f for f in ontology_facts if isinstance(f, Push) and f.org_id == "alpha"
    )
    same_name = original.model_copy(update={"push_id": "fork", "repository_id": "303"})
    deliver(postgres_store, mirrors, [same_name])
    decoy = next(
        f
        for f in ontology_facts
        if isinstance(f, InferenceCall) and f.org_id == "alpha"
    )
    postgres_store.store_inference_call(
        decoy.model_copy(
            update={
                "inference_call_id": "decoy",
                "session_id": "other",
                "model_call_id": "unrelated",
            }
        )
    )
    rows, _ = derive_model_report_attribution_share(
        postgres_store,
        mirrors,
        "alpha",
        1,
        now=CUTOFF,
        window=(START, CUTOFF),
        candidate_limit=2,
    )
    [row] = rows
    assert row.repository_identity.repository_id == "101"
    assert row.agent_plausible_commits == 2
    assert row.session_commit_observation_attributed >= 1
    assert (row.window_start, row.window_end) == (START, CUTOFF)
    excluded, _ = derive_model_report_attribution_share(
        postgres_store,
        mirrors,
        "alpha",
        1,
        now=CUTOFF,
        window=(START + timedelta(minutes=3), CUTOFF),
    )
    assert excluded == []
