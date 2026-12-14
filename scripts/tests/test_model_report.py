# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for cli/sediment_cli/reports/model_report.py: the CLI wraps
``sediment_export.generate_model_report_result`` and
``sediment_export.generate_operational_model_report``.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sediment_cli.reports import model_report
from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    AgentHarness,
    DeveloperDecision,
    InteractionMode,
    FactStore,
    ForgeProvider,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    Push,
    TextPart,
    ToolCallPart,
    SessionCommitObservation,
)
from sediment_derive import MirrorManager, Provenance
from sediment_export import derive_model_report_attribution_share
from sediment_export.outcome_report import (
    CIGrain,
    ModelOutcomeReport,
    ModelOutcomeReportResult,
)
from sediment_export.significance import compare_models

ORG = "acme-corp"
REPO = "acme-corp/backend-service"
FIB = "def fibonacci(n):\n    return n if n <= 1 else fibonacci(n - 1)\n"
MODELS = ("claude-sonnet-5", "claude-opus-4-8")
COMPARE = ("--compare", *MODELS)


main = model_report.main


def test_bounded_model_report_sends_generation_error_to_stderr(
    monkeypatch, capsys
) -> None:
    from contextlib import contextmanager

    @contextmanager
    def store(*args, **kwargs):
        yield object()

    monkeypatch.setattr(model_report, "one_shot_fact_store", store)
    monkeypatch.setattr(model_report, "MirrorManager", lambda path: object())

    def fail(*args, **kwargs):
        raise ValueError("bounded evidence overflow")

    monkeypatch.setattr(model_report, "generate_operational_model_report", fail)

    assert main(["--org", ORG, "--json", "--since-days", "30"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "couldn't generate model report" in captured.err
    assert "bounded evidence overflow" in captured.err


def test_model_report_table_prints_fate_counts_and_global_skips_once(capsys) -> None:
    row = ModelOutcomeReport(
        model="model-a",
        since_days=None,
        completions=1,
        attributed_inference_calls=1,
        attribution_rate=1.0,
        attribution_rate_ci=(1.0, 1.0),
        ci_linked=0,
        ci_passed=0,
        ci_pass_rate=0.0,
        ci_pass_rate_ci=(0.0, 0.0),
        explicit_accepts=1,
        explicit_rejects=0,
        mean_similarity=1.0,
        provenance=Provenance(policy_version="2", quarantine_revision=4),
        grain=CIGrain.COMMIT,
        fates={"deleted": 2},
        explicit_accept_fates={"deleted": 1},
        fates_with_external_changes={"deleted": 1},
    )
    result = ModelOutcomeReportResult(
        rows=[row],
        stratification=[],
        fate_skipped={"invalid_score": 3},
        fate_provenance=Provenance(policy_version="1", quarantine_revision=4),
    )

    model_report._print_table(result.rows)
    model_report._print_fate_diagnostics(result)

    output = capsys.readouterr().out
    assert "fates: deleted=2" in output
    assert "human-explicit accept fates: deleted=1" in output
    assert "fates with external changes: deleted=1" in output
    assert output.count("Fate diagnostic") == 1
    assert "derivation_skipped: invalid_score=3" in output
    assert "provenance: policy_version=1 quarantine_revision=4" in output


def _report(database_url: str, mirror_path: str, *extra: str) -> int:
    return main(
        [
            "--org",
            ORG,
            "--database-url",
            database_url,
            "--mirror-path",
            mirror_path,
            *extra,
        ]
    )


def _empty_database(postgres_store_factory) -> str:
    database_url, _ = postgres_store_factory()
    return database_url


@pytest.mark.parametrize("window", [[], ["--since-days", "30"]])
def test_model_report_cli_keeps_uncommitted_direct_accept(
    postgres_store_factory, tmp_path, capsys, window
):
    database_url, store = postgres_store_factory()
    occurred = datetime.now(UTC) - timedelta(days=20)
    call = InferenceCall(
        org_id=ORG,
        session_id="direct",
        gateway_provider=GatewayProvider.LITELLM,
        model="model-a",
        input_messages=[],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[ToolCallPart(id="tool", name="Edit", arguments={})],
            )
        ],
        observed_at=occurred,
    )
    store.store_inference_call(call)
    store.store_decision(
        DeveloperDecision(
            org_id=ORG,
            session_id=call.session_id,
            call_id="tool",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="a.py",
            accepted=True,
            explicit=True,
            interaction_mode=InteractionMode.AGENT,
            occurred_at=occurred,
            captured_at=occurred,
        )
    )

    assert _report(database_url, str(tmp_path / "mirrors"), "--json", *window) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"][0]["explicit_accepts"] == 1
    assert payload["rows"][0]["ci_linked"] == 0
    assert payload["abandonment"]["negative_completions"] == 0


# Real-git helpers, kept inline — same convention as test_attributed_completions.py.


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _work_repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    return work


def _commit(work: Path, message: str) -> str:
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", message)
    return _git(work, "rev-parse", "HEAD").strip()


def _make_remote(tmp_path: Path, work: Path) -> Path:
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(work, "push", "-q", str(remote), "refs/heads/*:refs/heads/*")
    return remote


def _store_push(
    store: FactStore, mirrors: MirrorManager, remote: Path, head: str
) -> None:
    push = Push(
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha=head,
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
    )
    mirrors.ensure(push)
    store.store_push(push)


def _store_inference_call(
    store: FactStore,
    session_id: str,
    model: str,
    call_id: str,
    text: str,
    *,
    observed_at: datetime | None = None,
) -> None:
    store.store_inference_call(
        InferenceCall(
            org_id=ORG,
            session_id=session_id,
            user_id="dev",
            gateway_provider=GatewayProvider.LITELLM,
            model=model,
            input_messages=[
                InferenceMessage(role="user", parts=[TextPart(content="write it")])
            ],
            output_messages=[
                InferenceMessage(role="assistant", parts=[TextPart(content=text)])
            ],
            input_tokens=10,
            output_tokens=20,
            duration_ms=50,
            model_call_id=call_id,
            observed_at=observed_at or datetime.now(UTC),
        )
    )


def _store_decision(
    store: FactStore, session_id: str, call_id: str, file_path: str, accepted: bool
) -> None:
    store.store_decision(
        DeveloperDecision(
            org_id=ORG,
            session_id=session_id,
            user_id="dev",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path=file_path,
            accepted=accepted,
            explicit=True,
            interaction_mode=InteractionMode.AGENT,
            call_id=call_id,
            occurred_at=datetime.now(UTC),
        )
    )


def _store_ci(store: FactStore, head: str, result: CIResult, run_url: str) -> None:
    store.store_ci_outcome(
        CIOutcome(
            org_id=ORG,
            provider=CIProvider.GITHUB_ACTIONS,
            run_id=run_url,
            repo=REPO,
            commit_sha=head,
            branch="main",
            result=result,
            run_url=run_url,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
    )


def _store_observed_edge(store: FactStore, session_id: str, commit_sha: str) -> None:
    store.store_session_commit_observation(
        SessionCommitObservation(
            org_id=ORG,
            repo=REPO,
            commit_sha=commit_sha,
            session_id=session_id,
            source_push_id=store.read_pushes(ORG)[0].push_id,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
    )


def _seed_one_full_attributed_completion(
    postgres_store_factory, tmp_path: Path
) -> tuple[str, str]:
    """Builds one notes-stamped commit + completion + explicit accept +
    passing CI, wired through a real store and real mirrors. Returns
    ``(database_url, mirror_path)``."""
    work = _work_repo(tmp_path)
    (work / "math_utils.py").write_text(FIB)
    head = _commit(work, "add fibonacci")
    remote = _make_remote(tmp_path, work)

    database_url, store = postgres_store_factory()
    mirror_path = str(tmp_path / "mirrors")
    _store_push(store, MirrorManager(mirror_path), remote, head)
    _store_inference_call(store, "sess-1", "claude-sonnet-5", "call-1", FIB)
    _store_decision(store, "sess-1", "call-1", "math_utils.py", accepted=True)
    _store_ci(store, head, CIResult.PASSED, "run/1")
    _store_observed_edge(store, "sess-1", head)
    return database_url, mirror_path


def _seed_jaccard_only_completion(
    postgres_store_factory,
    tmp_path: Path,
    *,
    observed_at: datetime,
) -> tuple[str, str, FactStore]:
    work = _work_repo(tmp_path)
    (work / "math_utils.py").write_text(FIB)
    head = _commit(work, "add fibonacci")
    remote = _make_remote(tmp_path, work)

    database_url, store = postgres_store_factory()
    mirror_path = str(tmp_path / "mirrors")
    _store_inference_call(
        store,
        "sess-1",
        "claude-sonnet-5",
        "call-1",
        FIB,
        observed_at=observed_at,
    )
    push = Push(
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha="0" * 40,
        after_sha=head,
        captured_at=observed_at + timedelta(minutes=1),
        repository_provider="github",
        repository_host="github.com",
        repository_id="101",
    )
    mirrors = MirrorManager(mirror_path)
    mirrors.ensure(push)
    store.store_push(push)
    return database_url, mirror_path, store


def test_json_output_reports_the_seeded_model(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_one_full_attributed_completion(
        postgres_store_factory, tmp_path
    )

    assert _report(database_url, mirror_path, "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    rows = payload["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert row["model"] == "claude-sonnet-5"
    assert row["completions"] == 1
    assert row["attributed_inference_calls"] == 1
    assert row["attribution_rate"] == 1.0
    assert row["attribution_rate_ci"][0] < 1.0
    assert row["attribution_rate_ci"][1] == 1.0
    assert "survival_rate" not in row
    assert "survival_rate_ci" not in row
    assert row["ci_linked"] == 1
    assert row["ci_passed"] == 1
    assert row["ci_pass_rate"] == 1.0
    assert row["ci_pass_rate_ci"][0] < 1.0
    assert row["ci_pass_rate_ci"][1] == 1.0
    assert row["explicit_accepts"] == 1
    assert row["explicit_rejects"] == 0
    funnel = payload["signal_funnel"]
    assert len(funnel) == 1
    assert funnel[0]["model"] == "claude-sonnet-5"
    assert funnel[0]["completions_total"] == 1
    assert funnel[0]["attributed"] == 1
    assert funnel[0]["ci_linked"] == 1
    assert funnel[0]["has_decision"] == 1
    assert funnel[0]["training_row_eligible"] == 1
    assert funnel[0]["training_row_eligible_retention_rate"] == 1.0
    assert payload["stratification"][0]["metric"] == "ci_pass_rate"
    assert payload["stratification"][0]["status"] == "not_enough_models"
    assert payload["stratification"][1]["metric"] == "attribution_rate"
    assert payload["stratification"][1]["status"] == "not_checkable"
    assert payload["abandonment"] == {
        "abandoned_sessions": 0,
        "grade_eligible_sessions": 0,
        "implicit_only_sessions": 0,
        "negative_completions": 0,
        "explicit_accepts_unjoined": 0,
        "derivation_skipped": {"reached_a_commit": 1},
        "provenance": {
            "policy_version": "6",
            "quarantine_revision": 0,
            "policy_digest": None,
        },
    }
    assert len(payload["attribution_share"]) == 1
    assert payload["attribution_share"][0]["repo"] == REPO
    assert payload["attribution_share"][0]["git_notes_share"] == 1.0
    assert payload["attribution_alerts"] == []
    assert row["fates"] == {}
    assert row["explicit_accept_fates"] == {}
    assert row["fates_with_external_changes"] == {}
    assert payload["fate_skipped"] == {}
    assert payload["fate_provenance"] == {
        "policy_version": "1",
        "quarantine_revision": 0,
        "policy_digest": None,
    }


def test_json_output_carries_zero_share_alert_for_jaccard_only_repo(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path, _ = _seed_jaccard_only_completion(
        postgres_store_factory,
        tmp_path,
        observed_at=datetime.now(UTC) - timedelta(minutes=2),
    )

    report_started_at = datetime.now(UTC)
    assert _report(database_url, mirror_path, "--since-days", "30", "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    [share] = payload["attribution_share"]
    assert share["repo"] == REPO
    assert share["agent_plausible_commits"] == 1
    assert share["git_notes_attributed"] == 0
    assert share["jaccard_attributed"] == 1
    window_start = datetime.fromisoformat(share["window_start"])
    window_end = datetime.fromisoformat(share["window_end"])
    assert report_started_at <= window_end <= datetime.now(UTC)
    assert window_end - window_start == timedelta(days=30)
    [alert] = payload["attribution_alerts"]
    assert alert["repo"] == REPO
    assert alert["kind"] == "zero_share_nonzero_activity"
    assert alert["baseline"] is None


def test_attribution_share_uses_the_model_report_window(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path, _ = _seed_jaccard_only_completion(
        postgres_store_factory,
        tmp_path,
        observed_at=datetime.now(UTC) - timedelta(days=40),
    )

    assert _report(database_url, mirror_path, "--since-days", "30", "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["attribution_share"] == []
    assert payload["attribution_alerts"] == []


def test_attribution_share_section_is_deterministic_for_fixed_now(
    tmp_path, postgres_store_factory
) -> None:
    now = datetime.now(UTC)
    _, mirror_path, store = _seed_jaccard_only_completion(
        postgres_store_factory,
        tmp_path,
        observed_at=now - timedelta(minutes=2),
    )
    mirrors = MirrorManager(mirror_path)

    first = derive_model_report_attribution_share(store, mirrors, ORG, 30, now=now)
    second = derive_model_report_attribution_share(store, mirrors, ORG, 30, now=now)

    assert second == first


def test_table_output_prints_a_header_and_the_model_row(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_one_full_attributed_completion(
        postgres_store_factory, tmp_path
    )

    assert _report(database_url, mirror_path) == 0

    out = capsys.readouterr().out
    assert "attribution share" in out
    assert (
        "100.0% of agent-plausible commits in this window carry a session stamp" in out
    )
    assert out.index("attribution share") < out.index("model")
    assert "model" in out and "attribution_rate" in out
    assert "survival" not in out
    assert "100.0% [" in out
    assert "claude-sonnet-5" in out
    assert "signal funnel" in out
    assert "training_eligible" in out
    assert "abandonment" in out
    assert "abandoned_sessions:        0" in out
    assert "grade_eligible_sessions:   0" in out
    assert "implicit_only_sessions:    0" in out
    assert "negative_completions:      0" in out
    assert "explicit_accepts_unjoined: 0" in out
    assert "derivation_skipped:       reached_a_commit=1" in out
    assert "provenance:                policy_version=6 quarantine_revision=0" in out
    assert "stratification" in out
    assert "ci_pass_rate: not_enough_models" in out


def test_empty_org_prints_no_data_and_exits_zero(
    tmp_path, postgres_store_factory, capsys
) -> None:
    assert (
        _report(_empty_database(postgres_store_factory), str(tmp_path / "mirrors")) == 0
    )
    assert "no data" in capsys.readouterr().out


def test_invalid_org_id_is_a_clean_error_not_a_traceback(
    tmp_path, postgres_store_factory, capsys
) -> None:
    code = main(
        [
            "--org",
            "not an org id!",
            "--database-url",
            _empty_database(postgres_store_factory),
            "--mirror-path",
            str(tmp_path / "mirrors"),
        ]
    )
    assert code == 2
    assert "error:" in capsys.readouterr().err


def _seed_two_models(postgres_store_factory, tmp_path: Path) -> tuple[str, str]:
    """Two models, one commit each, both notes-stamped and CI-linked: model
    A's commit passes CI, model B's fails — enough for a real (if tiny-n)
    two-proportion comparison, not just an insufficient-data one."""
    work = _work_repo(tmp_path)
    (work / "math_utils.py").write_text(FIB)
    head_a = _commit(work, "add fibonacci")

    (work / "other.py").write_text("x = 1\n")
    head_b = _commit(work, "add other")

    remote = _make_remote(tmp_path, work)

    database_url, store = postgres_store_factory()
    mirror_path = str(tmp_path / "mirrors")
    _store_push(store, MirrorManager(mirror_path), remote, head_b)

    _store_inference_call(store, "sess-a", "claude-sonnet-5", "call-a", FIB)
    _store_decision(store, "sess-a", "call-a", "math_utils.py", accepted=True)
    _store_ci(store, head_a, CIResult.PASSED, "run/a")
    _store_observed_edge(store, "sess-a", head_a)

    _store_inference_call(store, "sess-b", "claude-opus-4-8", "call-b", "x = 1\n")
    _store_decision(store, "sess-b", "call-b", "other.py", accepted=False)
    _store_ci(store, head_b, CIResult.FAILED, "run/b")
    _store_observed_edge(store, "sess-b", head_b)

    return database_url, mirror_path


def test_compare_prints_significance_section_alongside_the_table(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_two_models(postgres_store_factory, tmp_path)

    assert _report(database_url, mirror_path, *COMPARE) == 0

    out = capsys.readouterr().out
    # The existing descriptive table is untouched.
    assert "attribution" in out
    assert "claude-sonnet-5" in out
    assert "claude-opus-4-8" in out
    # The new significance section is appended.
    assert "compare: claude-sonnet-5 vs claude-opus-4-8" in out
    assert "ci_pass_rate" in out
    assert "attribution_rate" in out
    assert " h " in out
    assert "p_value" in out
    assert "multiple comparisons: raw alpha=0.05" in out
    assert "Bonferroni-adjusted threshold=0.0250" in out
    assert "repeated-testing caveat" in out


def test_compare_with_json_includes_comparison_object_without_breaking_rows(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_two_models(postgres_store_factory, tmp_path)

    assert _report(database_url, mirror_path, "--json", *COMPARE) == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "rows",
        "stratification",
        "signal_funnel",
        "abandonment",
        "attribution_share",
        "attribution_alerts",
        "fate_skipped",
        "fate_provenance",
        "repository_skipped",
        "ci_skipped",
        "comparison",
    }
    assert {row["model"] for row in payload["rows"]} == {
        "claude-sonnet-5",
        "claude-opus-4-8",
    }
    assert {row["model"] for row in payload["signal_funnel"]} == {
        "claude-sonnet-5",
        "claude-opus-4-8",
    }
    comparison = payload["comparison"]
    assert comparison["model_a"] == "claude-sonnet-5"
    assert comparison["model_b"] == "claude-opus-4-8"
    assert "ci_pass_rate" in comparison
    assert "attribution_rate" in comparison
    assert "p_value" in comparison["ci_pass_rate"]
    assert "cohens_h" in comparison["ci_pass_rate"]
    assert "significant_at_alpha" in comparison["ci_pass_rate"]
    assert "significant_after_bonferroni" in comparison["ci_pass_rate"]
    assert comparison["bonferroni_alpha"] == 0.025
    assert "insufficient_data" in comparison["ci_pass_rate"]


def test_compare_prints_raw_only_when_p_value_fails_bonferroni(
    capsys,
) -> None:
    report_a = ModelOutcomeReport(
        model="model-a",
        since_days=None,
        completions=100,
        attributed_inference_calls=33,
        attribution_rate=0.33,
        attribution_rate_ci=(0.0, 0.0),
        ci_linked=100,
        ci_passed=33,
        ci_pass_rate=0.33,
        ci_pass_rate_ci=(0.0, 0.0),
        explicit_accepts=0,
        explicit_rejects=0,
        mean_similarity=0.0,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        grain=CIGrain.COMMIT,
    )
    report_b = ModelOutcomeReport(
        model="model-b",
        since_days=None,
        completions=100,
        attributed_inference_calls=20,
        attribution_rate=0.20,
        attribution_rate_ci=(0.0, 0.0),
        ci_linked=100,
        ci_passed=20,
        ci_pass_rate=0.20,
        ci_pass_rate_ci=(0.0, 0.0),
        explicit_accepts=0,
        explicit_rejects=0,
        mean_similarity=0.0,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
        grain=CIGrain.COMMIT,
    )

    model_report._print_comparison(compare_models(report_a, report_b))

    out = capsys.readouterr().out
    assert "0.0373" in out
    assert "raw_only" in out
    assert "sig=raw_only clears only raw alpha" in out


def test_compare_against_a_model_with_no_data_is_insufficient_not_a_crash(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_one_full_attributed_completion(
        postgres_store_factory, tmp_path
    )

    assert (
        _report(
            database_url, mirror_path, "--compare", "claude-sonnet-5", "no-such-model"
        )
        == 0
    )

    out = capsys.readouterr().out
    assert "compare: claude-sonnet-5 vs no-such-model" in out
    assert "insufficient data" in out


def test_compare_without_the_flag_leaves_plain_output_unchanged(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_one_full_attributed_completion(
        postgres_store_factory, tmp_path
    )

    assert _report(database_url, mirror_path) == 0

    out = capsys.readouterr().out
    assert "compare:" not in out


@pytest.mark.parametrize(
    ("flags", "expected_error"),
    [
        pytest.param(["--since-days", "0"], "since-days", id="since-days-positive"),
        pytest.param(
            ["--compare", "same-model", "same-model"],
            "--compare requires two different model names",
            id="compare-needs-different-models",
        ),
    ],
)
def test_rejected_flag_combinations_exit_two(
    tmp_path, postgres_store_factory, capsys, flags, expected_error
) -> None:
    database_url = _empty_database(postgres_store_factory)

    assert _report(database_url, str(tmp_path / "mirrors"), *flags) == 2
    assert expected_error in capsys.readouterr().err
