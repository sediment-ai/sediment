# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI tests for the shared model report generator."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sediment_cli.reports import _common, model_report
from sediment_core import (
    AgentHarness,
    CIOutcome,
    CIProvider,
    CIResult,
    DeveloperDecision,
    FactStore,
    ForgeProvider,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    InteractionMode,
    Push,
    SessionCommitObservation,
    TextPart,
    ToolCallPart,
)
from sediment_derive import MirrorManager, Provenance
from sediment_derive.ci_resolution import CIProvenance, CommitVerdictPolicy
from sediment_derive.repository_identity import (
    CommitKey,
    RepositoryIdentity,
    RepositoryKey,
)
from sediment_derive.stats import wilson_score_interval
from sediment_export import derive_model_report_attribution_share
from sediment_export.outcome_report import (
    CIGrain,
    ModelCommitEvidence,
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

    monkeypatch.setattr(_common, "one_shot_fact_store", store)
    monkeypatch.setattr(_common, "MirrorManager", lambda path: object())

    def fail(*args, **kwargs):
        raise ValueError("bounded evidence overflow")

    monkeypatch.setattr(model_report, "generate_model_report_result", fail)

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
        ci_pass_rate=None,
        ci_pass_rate_ci=None,
        explicit_accepts=1,
        explicit_rejects=0,
        mean_similarity=1.0,
        provenance=CIProvenance("7", 4, commit_verdict=CommitVerdictPolicy()),
        grain=CIGrain.COMMIT,
        fates={"deleted": 2},
        explicit_accept_fates={"deleted": 1},
        fates_with_external_changes={"deleted": 1},
    )
    result = ModelOutcomeReportResult(
        rows=[row],
        fate_skipped={"invalid_score": 3},
        fate_provenance=Provenance(policy_version="1", quarantine_revision=4),
    )

    _common.render(model_report.base_model_report_payload(result))
    output = capsys.readouterr().out
    assert "ci_pass_rate: None" in output
    assert "ci_pass_rate_ci: None" in output
    assert "deleted: 2" in output
    assert output.count("deleted: 1") == 2
    assert "explicit_accept_fates:" in output
    assert "fates_with_external_changes:" in output
    assert output.count("fate_skipped:") == 1
    assert "invalid_score: 3" in output
    assert "quarantine_revision: 4" in output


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
        captured_at=occurred,
    )
    store.store_inference_call(call)
    store.store_decision(
        DeveloperDecision(
            org_id=ORG,
            session_id=call.session_id,
            call_ref_kind="tool_call",
            call_ref_id="tool",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="a.py",
            verdict_kind="explicit_accept",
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
    store: FactStore,
    mirrors: MirrorManager,
    remote: Path,
    head: str,
    *,
    before_sha: str | None = None,
) -> None:
    push = Push(
        org_id=ORG,
        provider=ForgeProvider.GITHUB,
        repo=REPO,
        clone_url=str(remote),
        ref="refs/heads/main",
        before_sha=before_sha,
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
            captured_at=observed_at or datetime.now(UTC),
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
            verdict_kind=("explicit_accept" if accepted else "explicit_reject"),
            interaction_mode=InteractionMode.AGENT,
            call_ref_kind=call_id and "model_call",
            call_ref_id=call_id,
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
        before_sha=None,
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
    assert payload["abandonment"] == {
        "abandoned_sessions": 0,
        "grade_eligible_sessions": 0,
        "implicit_only_sessions": 0,
        "negative_completions": 0,
        "explicit_accepts_unjoined": 0,
        "derivation_skipped": {"reached_a_commit": 1},
        "provenance": {
            "policy_version": "7",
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
        "policy_version": "4",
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
    for field in (
        "attribution_share:",
        "git_notes_share: 1.0",
        "model: claude-sonnet-5",
        "attribution_rate: 1.0",
        "attribution_rate_ci:",
        "abandonment:",
        "abandoned_sessions: 0",
        "grade_eligible_sessions: 0",
        "implicit_only_sessions: 0",
        "negative_completions: 0",
        "explicit_accepts_unjoined: 0",
        "reached_a_commit: 1",
        "policy_version: 7",
        "quarantine_revision: 0",
    ):
        assert field in out


def test_terminal_model_summary_keeps_json_clean(
    tmp_path, postgres_store_factory, monkeypatch, capsys
):
    import sys

    database_url, mirror_path = _seed_one_full_attributed_completion(
        postgres_store_factory, tmp_path
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "120")
    assert _report(database_url, mirror_path) == 0
    summary = capsys.readouterr().out.split("Attributed/calls")[-1]
    assert "CI passed/trials" in summary and "1/1" in summary
    assert _report(database_url, mirror_path, "-j") == 0
    assert json.loads(capsys.readouterr().out)["rows"]


def test_empty_org_prints_no_data_and_exits_zero(
    tmp_path, postgres_store_factory, capsys
) -> None:
    assert (
        _report(_empty_database(postgres_store_factory), str(tmp_path / "mirrors")) == 0
    )
    output = capsys.readouterr().out
    assert "rows: []" in output and "No model rows" in output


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
    mirrors = MirrorManager(mirror_path)
    _store_push(store, mirrors, remote, head_a)
    _store_push(store, mirrors, remote, head_b, before_sha=head_a)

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
    for field in (
        "rows:",
        "comparison:",
        "model_a: claude-sonnet-5",
        "model_b: claude-opus-4-8",
        "attributed_commits:",
        "ci_commits:",
        "ci_pass_rate:",
        "ci_pass_rate_paired:",
        "matched_commits: 0",
        "insufficient_reason: no_shared_commits",
        "interval_unavailable_reason: zero_standard_error",
        "attribution_rate:",
        "cohens_h:",
        "p_value:",
        "alpha: 0.05",
        "bonferroni_alpha: 0.025",
    ):
        assert field in out


def test_compare_with_json_includes_comparison_object_without_breaking_rows(
    tmp_path, postgres_store_factory, capsys
) -> None:
    from jsonschema import Draft202012Validator

    database_url, mirror_path = _seed_two_models(postgres_store_factory, tmp_path)

    assert (
        _report(
            database_url,
            mirror_path,
            "--json",
            "--compare",
            f" {MODELS[0]} ",
            MODELS[1],
        )
        == 0
    )

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "rows",
        "abandonment",
        "attribution_share",
        "attribution_alerts",
        "fate_skipped",
        "fate_provenance",
        "repository_skipped",
        "ci_skipped",
        "comparison",
    }
    schemas = Path(__file__).resolve().parents[2] / "schemas/derived-artifacts"
    row_validator = Draft202012Validator(
        json.loads((schemas / "model-outcome-report/v1.json").read_text())
    )
    cmp_validator = Draft202012Validator(
        json.loads((schemas / "model-comparison/v1.json").read_text())
    )
    for row in payload["rows"]:
        row_validator.validate(row)
    assert {row["model"] for row in payload["rows"]} == {
        "claude-sonnet-5",
        "claude-opus-4-8",
    }
    comparison = payload["comparison"]
    cmp_validator.validate(comparison)
    assert comparison["model_a"] == "claude-sonnet-5"
    assert comparison["model_b"] == "claude-opus-4-8"
    assert comparison["bonferroni_alpha"] == 0.025
    assert (
        comparison["attributed_commits"]
        == comparison["ci_commits"]
        == {
            "commits_a": 1,
            "commits_b": 1,
            "shared_commits": 0,
        }
    )
    ci = comparison["ci_pass_rate"]
    assert ci["insufficient_data"] is False
    assert ci["p_value"] == pytest.approx(0.15729920705028513, rel=1e-9)
    assert ci["ci_low"] is ci["ci_high"] is None
    assert ci["interval_unavailable_reason"] == "zero_standard_error"
    assert ci["significant_at_alpha"] is False
    assert ci["significant_after_bonferroni"] is False
    assert (
        comparison["attribution_rate"]["insufficient_reason"] == "zero_standard_error"
    )
    assert (
        comparison["ci_pass_rate_paired"]["insufficient_reason"] == "no_shared_commits"
    )


def test_compare_prints_raw_only_when_p_value_fails_bonferroni(
    capsys,
) -> None:
    repo = RepositoryKey(ORG, RepositoryIdentity("github", "github.com", "101"))

    def arm(model, offset, passed):
        commits = [CommitKey(repo, f"{i + offset:040x}") for i in range(100)]
        row = ModelOutcomeReport(
            model=model,
            since_days=None,
            completions=100,
            attributed_inference_calls=100,
            attributed_commits=100,
            attribution_rate=1.0,
            attribution_rate_ci=wilson_score_interval(100, 100),
            ci_linked=100,
            ci_passed=passed,
            ci_pass_rate=passed / 100,
            ci_pass_rate_ci=wilson_score_interval(passed, 100),
            explicit_accepts=0,
            explicit_rejects=0,
            mean_similarity=1.0,
            provenance=CIProvenance("7", 0, commit_verdict=CommitVerdictPolicy()),
            grain=CIGrain.COMMIT,
        )
        evidence = ModelCommitEvidence(
            {key: frozenset({f"{model}-{i}"}) for i, key in enumerate(commits)},
            {key: i < passed for i, key in enumerate(commits)},
        )
        return row, evidence

    a, evidence_a = arm("model-a", 0, 33)
    b, evidence_b = arm("model-b", 100, 20)
    _common.render(asdict(compare_models(a, b, evidence_a, evidence_b)))
    out = capsys.readouterr().out
    assert "p_value: 0.037" in out
    assert "significant_at_alpha: True" in out
    assert "significant_after_bonferroni: False" in out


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
    assert "model_b: no-such-model" in out
    comparison = out.split("comparison:")[-1]
    assert "insufficient_data: True" in comparison
    assert "insufficient_reason: no_trials" in comparison
    assert "p_value: None" in comparison
    # The present model keeps its measured rate. The absent one has none.
    assert "proportion_a: 1.0" in comparison
    assert "proportion_b: None" in comparison
    assert "p_value: 0" not in comparison


def test_compare_on_a_shared_commit_reports_overlap_and_withholds_inference(
    tmp_path, postgres_store_factory, capsys
) -> None:
    work = _work_repo(tmp_path)
    texts = (FIB, "def total(rows):\n    return sum(row.amount for row in rows)\n")
    for index, text in enumerate(texts):
        (work / f"module_{index}.py").write_text(text)
    head = _commit(work, "add two modules")
    remote = _make_remote(tmp_path, work)
    database_url, store = postgres_store_factory()
    mirror_path = str(tmp_path / "mirrors")
    _store_push(store, MirrorManager(mirror_path), remote, head)
    for model, text in zip(MODELS, texts, strict=True):
        _store_inference_call(store, model, model, f"call-{model}", text)
        _store_observed_edge(store, model, head)
    _store_ci(store, head, CIResult.FAILED, "run/shared")

    assert _report(database_url, mirror_path, "--json", *COMPARE) == 0

    payload = json.loads(capsys.readouterr().out)
    # A measured zero keeps its denominator and interval.
    for row in payload["rows"]:
        assert (row["ci_linked"], row["ci_pass_rate"]) == (1, 0.0)
        assert row["ci_pass_rate_ci"][1] > 0.7
        assert row["attributed_commits"] == 1
    comparison = payload["comparison"]
    overlap = {"commits_a": 1, "commits_b": 1, "shared_commits": 1}
    assert comparison["attributed_commits"] == comparison["ci_commits"] == overlap
    for metric in ("ci_pass_rate", "attribution_rate"):
        assert comparison[metric]["insufficient_reason"] == "shared_commits"
        assert comparison[metric]["p_value"] is None
        assert comparison[metric]["ci_low"] is None
        assert comparison[metric]["difference"] == 0.0
        assert (comparison[metric]["n_a"], comparison[metric]["n_b"]) == (1, 1)
    paired = comparison["ci_pass_rate_paired"]
    assert (paired["grain"], paired["matched_commits"]) == ("commit", 1)
    assert paired["successes_neither"] == 1
    assert paired["insufficient_reason"] == "no_discordant_pairs"
    assert paired["p_value"] is None


def test_compare_without_the_flag_leaves_plain_output_unchanged(
    tmp_path, postgres_store_factory, capsys
) -> None:
    database_url, mirror_path = _seed_one_full_attributed_completion(
        postgres_store_factory, tmp_path
    )

    assert _report(database_url, mirror_path) == 0

    out = capsys.readouterr().out
    assert "comparison:" not in out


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


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (" ", "--compare requires valid model names"),
        ("a\x00", "--compare requires valid model names"),
        (" a ", "--compare requires two different model names"),
    ],
)
def test_invalid_compare_names_decline_before_reading_storage(capsys, name, expected):
    assert main(["--org", ORG, "--json", "--compare", "a", name]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert expected in output.err
