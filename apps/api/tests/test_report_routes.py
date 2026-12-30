# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP contract checks for bounded operational reports."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    FactTable,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    Push,
    SessionCommitObservation,
    TextPart,
)
from sediment_derive import MirrorManager

_SCHEMAS = Path(__file__).resolve().parents[3] / "schemas/derived-artifacts"
_ROW_VALIDATOR = Draft202012Validator(
    json.loads((_SCHEMAS / "model-outcome-report/v1.json").read_text())
)
_COMPARISON_VALIDATOR = Draft202012Validator(
    json.loads((_SCHEMAS / "model-comparison/v1.json").read_text())
)


def _inference_call(call_id: str, *, model: str = "claude-sonnet-5") -> InferenceCall:
    return InferenceCall(
        inference_call_id=call_id,
        org_id="testorg",
        session_id=f"session-{call_id}",
        user_id="agent:api",
        gateway_provider=GatewayProvider.LITELLM,
        model_provider="anthropic",
        model=model,
        input_messages=[InferenceMessage(role="user", parts=[TextPart(content="hi")])],
        output_messages=[
            InferenceMessage(role="assistant", parts=[TextPart(content="hello")])
        ],
        observed_at=datetime(2026, 9, 1, 12, 0, tzinfo=UTC),
        captured_at=datetime(2026, 9, 1, 12, 0, tzinfo=UTC),
    )


def _params() -> dict[str, str]:
    return {
        "cohort_start": "2026-08-07T12:00:00Z",
        "cohort_end": "2026-09-06T12:00:00Z",
        "as_of": "2026-09-06T12:00:00Z",
    }


def _assert_report_validation_error(
    client,
    response,
    *,
    path: str = "/v1/reports/model-outcomes",
    field: str | None = None,
):
    assert response.status_code == 422
    spec = client.app.openapi()
    errors = spec["paths"][path]["get"]["responses"]["422"]
    schema = errors["content"]["application/json"]["schema"]
    Draft202012Validator({**schema, "components": spec["components"]}).validate(
        response.json()
    )
    loc = response.json()["detail"][0]["loc"]
    assert loc[0] == "query"
    if field is not None:
        assert loc[1] == field


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def _seed_commit_repo(
    tmp_path: Path, commits: list[list[tuple[str, str]]]
) -> tuple[Path, list[str]]:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    shas = []
    for index, files in enumerate(commits):
        for filename, content in files:
            (work / filename).write_text(content)
            _git(work, "add", filename)
        _git(work, "commit", "-m", f"commit {index}")
        shas.append(_git(work, "rev-parse", "HEAD"))
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(work), str(remote))
    return remote, shas


def _patch_report_service(monkeypatch, service_name: str, replacement) -> None:
    from sediment_api.services import operational_reports

    monkeypatch.setattr(operational_reports, service_name, replacement)


def test_empty_lifecycle_report_returns_versioned_scoped_envelope(
    client, monkeypatch, tmp_path
) -> None:
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    store = client.app.state.fact_store
    sessions_before = store.count_sessions("testorg")

    response = client.get(
        "/v1/reports/accepted-work-lifecycle",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 200
    assert "etag" not in response.headers
    payload = response.json()
    assert payload["schema_version"] == 1
    assert payload["scope"] == {
        "cohort_start": "2026-08-07T12:00:00Z",
        "cohort_end": "2026-09-06T12:00:00Z",
        "as_of": "2026-09-06T12:00:00Z",
        "max_inference_calls": 50_000,
    }
    assert payload["report"]["org_id"] == "testorg"
    assert payload["report"]["accepted_work"]["accepted_calls"] == 0
    assert payload["report"]["provenance"]["lifecycle"] == {
        "policy_version": "5",
        "quarantine_revision": 0,
        "policy_digest": None,
    }
    assert datetime.fromisoformat(payload["scope"]["as_of"]).tzinfo is UTC
    assert store.count_sessions("testorg") == sessions_before


def test_empty_model_report_returns_versioned_scoped_envelope(
    client, monkeypatch, tmp_path
) -> None:
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))

    first = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    second = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert first.status_code == 200
    assert second.content == first.content
    payload = first.json()
    assert payload["schema_version"] == 2
    assert payload["scope"]["max_inference_calls"] == 50_000
    assert payload["report"]["rows"] == []
    assert payload["report"]["fate_provenance"] == {
        "policy_version": "4",
        "quarantine_revision": 0,
        "policy_digest": None,
    }


def test_model_report_comparison_separates_measured_zero_from_no_trials(
    client, monkeypatch, tmp_path
) -> None:
    from sediment_api.config import settings
    from sediment_export.outcome_report import ModelOutcomeReport
    from sediment_export.significance import ModelComparison
    from pydantic import TypeAdapter

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    store = client.app.state.fact_store
    store.store_inference_call(_inference_call("a", model="model-a"))
    store.store_inference_call(_inference_call("b", model="model-b"))

    def report(**models: str) -> dict:
        response = client.get(
            "/v1/reports/model-outcomes",
            params=_params() | models,
            headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
        )
        assert response.status_code == 200
        return response.json()["report"]

    assert "comparison" not in report()
    payload = report(model_a=" model-a ", model_b="model-b")
    for row in payload["rows"]:
        assert row["attribution_rate"] == 0.0
        assert row["attribution_rate_ci"][1] > 0.7
        assert row["attributed_commits"] == 0
        assert row["attribution_rate_ci_unavailable_reason"] is None
        assert row["ci_linked"] == 0
        assert row["ci_pass_rate"] is None
        assert row["ci_pass_rate_ci"] is None
        assert row["mean_similarity"] is None
        TypeAdapter(ModelOutcomeReport).validate_python(row)
        _ROW_VALIDATOR.validate(row)
    comparison = payload["comparison"]
    TypeAdapter(ModelComparison).validate_python(comparison)
    _COMPARISON_VALIDATOR.validate(comparison)
    assert comparison["model_a"] == "model-a"
    empty = {"commits_a": 0, "commits_b": 0, "shared_commits": 0}
    assert comparison["attributed_commits"] == comparison["ci_commits"] == empty
    attribution = comparison["attribution_rate"]
    assert (attribution["proportion_a"], attribution["p_value"]) == (0.0, None)
    assert attribution["insufficient_reason"] == "zero_standard_error"
    assert attribution["interval_unavailable_reason"] == "zero_standard_error"
    ci = comparison["ci_pass_rate"]
    assert ci["proportion_a"] is ci["p_value"] is ci["ci_low"] is None
    assert ci["insufficient_reason"] == "no_trials"
    assert ci["interval_unavailable_reason"] == "no_trials"
    assert ci["significant_at_alpha"] is False
    paired = comparison["ci_pass_rate_paired"]
    assert paired["insufficient_reason"] == "no_shared_commits"

    absent = report(model_a="model-a", model_b="absent")["comparison"]
    _COMPARISON_VALIDATOR.validate(absent)
    assert absent["attribution_rate"]["proportion_a"] == 0.0
    assert absent["attribution_rate"]["proportion_b"] is None


def test_model_report_route_comparison_disjoint_shared_and_repeated_commits(
    client, monkeypatch, tmp_path
) -> None:
    from sediment_api.config import settings

    mirror_path = tmp_path / "mirrors"
    monkeypatch.setattr(settings, "mirror_path", str(mirror_path))
    at = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    commits = [
        [("mod_a1.py", "def alpha_one(n):\n    return n * n + 1\n")],
        [("mod_a2.py", "def alpha_two(n):\n    return n * 3 + 2\n")],
        [("mod_b1.py", "def beta_one(n):\n    return n * 5 + 3\n")],
        [
            ("rep_1.py", "def repeat_first(items):\n    return len(items) + 10\n"),
            ("rep_2.py", "def repeat_second(values):\n    return sum(values) * 2\n"),
        ],
        [
            ("shared_1.py", "def shared_left(rows):\n    return sorted(rows)\n"),
            ("shared_2.py", "def shared_right(nums):\n    return max(nums)\n"),
        ],
    ]
    remote, shas = _seed_commit_repo(tmp_path, commits)
    store = client.app.state.fact_store
    mirrors = MirrorManager(str(mirror_path))
    for index, (before, after) in enumerate(
        [(None, shas[0]), (shas[0], shas[-1])], start=1
    ):
        push = Push(
            push_id=f"push-{index}",
            org_id="testorg",
            provider="github",
            repo="acme/app",
            clone_url=str(remote),
            ref="refs/heads/main",
            before_sha=before,
            after_sha=after,
            captured_at=at,
            repository_provider="github",
            repository_host="github.com",
            repository_id="101",
        )
        mirrors.ensure(push)
        store.store_push(push)

    def add_call(call_id: str, model: str, text: str, commit_sha: str) -> None:
        call = _inference_call(call_id, model=model).model_copy(
            update={
                "output_messages": [
                    InferenceMessage(role="assistant", parts=[TextPart(content=text)])
                ]
            }
        )
        store.store_inference_call(call)
        store.store_session_commit_observation(
            SessionCommitObservation(
                observation_id=f"obs-{call_id}",
                org_id="testorg",
                repo="acme/app",
                commit_sha=commit_sha,
                session_id=call.session_id,
                captured_at=at,
                repository_provider="github",
                repository_host="github.com",
                repository_id="101",
            )
        )

    def add_ci(commit_sha: str, result: CIResult, run_id: str) -> None:
        store.store_ci_outcome(
            CIOutcome(
                outcome_id=f"ci-{run_id}",
                org_id="testorg",
                provider=CIProvider.GITHUB_ACTIONS,
                repo="acme/app",
                commit_sha=commit_sha,
                branch="main",
                run_id=run_id,
                result=result,
                captured_at=at,
                repository_provider="github",
                repository_host="github.com",
                repository_id="101",
            )
        )

    # Disjoint models: model-a has 2 commits (1 pass, 1 fail), model-b has 1 commit (pass).
    add_call("a1", "model-a", commits[0][0][1], shas[0])
    add_call("a2", "model-a", commits[1][0][1], shas[1])
    add_call("b1", "model-b", commits[2][0][1], shas[2])
    add_ci(shas[0], CIResult.PASSED, "run-a1")
    add_ci(shas[1], CIResult.FAILED, "run-a2")
    add_ci(shas[2], CIResult.PASSED, "run-b1")
    # Repeated calls on one commit for model-rep.
    add_call("rep1", "model-rep", commits[3][0][1], shas[3])
    add_call("rep2", "model-rep", commits[3][1][1], shas[3])
    add_ci(shas[3], CIResult.PASSED, "run-rep")
    # Shared commit between model-s1 and model-s2.
    add_call("s1", "model-s1", commits[4][0][1], shas[4])
    add_call("s2", "model-s2", commits[4][1][1], shas[4])
    add_ci(shas[4], CIResult.FAILED, "run-shared")

    def get_report(model_a: str, model_b: str) -> dict:
        response = client.get(
            "/v1/reports/model-outcomes",
            params=_params() | {"model_a": model_a, "model_b": model_b},
            headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["schema_version"] == 2
        for row in body["report"]["rows"]:
            _ROW_VALIDATOR.validate(row)
        _COMPARISON_VALIDATOR.validate(body["report"]["comparison"])
        return body["report"]

    # 1. Valid disjoint comparison with non-null p-value and Wald interval.
    disjoint = get_report("model-a", "model-b")["comparison"]
    assert disjoint["ci_commits"] == {
        "commits_a": 2,
        "commits_b": 1,
        "shared_commits": 0,
    }
    ci = disjoint["ci_pass_rate"]
    assert ci["insufficient_data"] is False
    assert ci["insufficient_reason"] is None
    assert ci["p_value"] is not None
    assert ci["z_stat"] is not None
    assert ci["ci_low"] is not None and ci["ci_high"] is not None
    assert -1.0 <= ci["ci_low"] <= ci["difference"] <= ci["ci_high"] <= 1.0
    assert disjoint["ci_pass_rate_paired"]["insufficient_reason"] == "no_shared_commits"

    # 2. Repeated calls on one commit withhold row & comparison Attribution inference only.
    rep_report = get_report("model-rep", "model-b")
    rep_row = next(r for r in rep_report["rows"] if r["model"] == "model-rep")
    assert rep_row["attribution_rate_ci"] is None
    assert rep_row["attribution_rate_ci_unavailable_reason"] == "repeated_commit_calls"
    rep_cmp = rep_report["comparison"]
    assert rep_cmp["attribution_rate"]["insufficient_reason"] == "repeated_commit_calls"
    assert rep_cmp["attribution_rate"]["p_value"] is None
    assert rep_cmp["ci_pass_rate"]["insufficient_reason"] == "zero_standard_error"

    # 3. Shared commit declines independent tests and populates paired comparison.
    shared = get_report("model-s1", "model-s2")["comparison"]
    assert (
        shared["attributed_commits"]
        == shared["ci_commits"]
        == {
            "commits_a": 1,
            "commits_b": 1,
            "shared_commits": 1,
        }
    )
    assert shared["ci_pass_rate"]["insufficient_reason"] == "shared_commits"
    assert shared["attribution_rate"]["insufficient_reason"] == "shared_commits"
    assert shared["ci_pass_rate_paired"]["matched_commits"] == 1
    assert shared["ci_pass_rate_paired"]["insufficient_reason"] == "no_discordant_pairs"


@pytest.mark.parametrize(
    "models",
    [
        {"model_a": "model-a"},
        {"model_b": "model-b"},
        {"model_a": "same", "model_b": "same"},
        {"model_a": "", "model_b": "model-b"},
        {"model_a": " ", "model_b": "model-b"},
        {"model_a": "same", "model_b": " same "},
        {"model_a": "model-a", "model_b": "invalid\x00"},
    ],
)
def test_model_report_comparison_requires_two_model_names(client, models) -> None:
    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params() | models,
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    _assert_report_validation_error(client, response)


def test_model_report_route_keeps_uncommitted_direct_accept(
    client, monkeypatch, tmp_path
):
    from sediment_core import (
        AgentHarness,
        DeveloperDecision,
        InteractionMode,
        ToolCallPart,
    )
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    call = _inference_call("direct").model_copy(
        update={
            "output_messages": [
                InferenceMessage(
                    role="assistant",
                    parts=[ToolCallPart(id="tool", name="Edit", arguments={})],
                )
            ]
        }
    )
    store = client.app.state.fact_store
    store.store_inference_call(call)
    store.store_decision(
        DeveloperDecision(
            org_id=call.org_id,
            session_id=call.session_id,
            call_ref_kind="tool_call",
            call_ref_id="tool",
            agent_harness=AgentHarness.CLAUDE_CODE,
            file_path="a.py",
            verdict_kind="explicit_accept",
            interaction_mode=InteractionMode.AGENT,
            occurred_at=call.observed_at,
            captured_at=call.observed_at,
        )
    )

    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 200
    report = response.json()["report"]
    assert report["rows"][0]["explicit_accepts"] == 1
    assert report["rows"][0]["ci_linked"] == 0
    assert report["abandonment"]["negative_completions"] == 0
    assert report["abandonment"]["derivation_skipped"]["session_commit_unobserved"] == 1


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({}, None),
        (
            {
                "cohort_start": "2026-08-07T12:00:00",
                "cohort_end": "2026-09-06T12:00:00Z",
                "as_of": "2026-09-06T12:00:00Z",
            },
            "cohort_start",
        ),
        (
            {
                "cohort_start": "2026-09-06T12:00:00Z",
                "cohort_end": "2026-09-06T12:00:00Z",
                "as_of": "2026-09-06T12:00:00Z",
            },
            "cohort_start",
        ),
        (
            {
                "cohort_start": "2026-08-01T12:00:00Z",
                "cohort_end": "2026-09-06T12:00:00Z",
                "as_of": "2026-09-06T12:00:00Z",
            },
            "cohort_end",
        ),
        (
            {
                "cohort_start": "2026-08-07T12:00:00Z",
                "cohort_end": "2026-09-06T12:00:00Z",
                "as_of": "2026-09-05T12:00:00Z",
            },
            "as_of",
        ),
    ],
)
@pytest.mark.parametrize(
    "path",
    ["/v1/reports/model-outcomes", "/v1/reports/accepted-work-lifecycle"],
)
def test_report_scope_rejects_absent_naive_or_invalid_bounds(
    client, path, params, field
) -> None:
    response = client.get(
        path,
        params=params,
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    _assert_report_validation_error(client, response, path=path, field=field)


def test_report_scope_accepts_exactly_31_days(client, monkeypatch, tmp_path) -> None:
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    params = _params() | {"cohort_start": "2026-08-06T12:00:00Z"}

    response = client.get(
        "/v1/reports/model-outcomes",
        params=params,
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/v1/reports/model-outcomes",
        "/v1/reports/accepted-work-lifecycle",
    ],
)
def test_report_routes_require_bearer_auth(client, path) -> None:
    response = client.get(path, params=_params())

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("path", "service_name"),
    [
        ("/v1/reports/model-outcomes", "model_report_payload"),
        (
            "/v1/reports/accepted-work-lifecycle",
            "generate_lifecycle_report",
        ),
    ],
)
def test_report_overflow_returns_client_safe_conflict(
    client, monkeypatch, path, service_name
) -> None:
    from sediment_core import OperationalReportLimitExceeded

    def overflow(*args, **kwargs):
        raise OperationalReportLimitExceeded("composite filter exceeds 30000 keys")

    _patch_report_service(monkeypatch, service_name, overflow)

    response = client.get(
        path,
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "report evidence exceeds the fixed limit"}


def test_report_does_not_disguise_programming_value_error(client, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise ValueError("programming defect")

    _patch_report_service(monkeypatch, "model_report_payload", boom)
    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    assert response.status_code == 500
    assert response.json() == {"detail": "work failed"}


def test_report_awaits_child_work_to_completion(client, monkeypatch) -> None:
    import time

    def slow(*args, **kwargs):
        time.sleep(0.05)
        return {"rows": []}

    _patch_report_service(monkeypatch, "model_report_payload", slow)

    started = time.perf_counter()
    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert elapsed >= 0.04


def test_model_report_preserves_policy_and_writes_no_state(
    client, monkeypatch, tmp_path
) -> None:
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    store = client.app.state.fact_store
    store.store_inference_call(_inference_call("policy-call"))
    sessions_before = store.count_sessions("testorg")
    facts_before = store.count_facts(
        "testorg", FactTable.INFERENCE_CALLS, include_quarantined=True
    )

    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 200
    row = response.json()["report"]["rows"][0]
    assert row["model"] == "claude-sonnet-5"
    assert row["provenance"] == {
        "policy_version": "7",
        "commit_verdict": {"mode": "unanimous_only", "policy_version": "1"},
        "quarantine_revision": 0,
        "policy_digest": None,
    }
    assert store.count_sessions("testorg") == sessions_before
    assert (
        store.count_facts(
            "testorg", FactTable.INFERENCE_CALLS, include_quarantined=True
        )
        == facts_before
    )


def test_reports_exclude_quarantined_facts_and_stamp_revision(
    client, monkeypatch, tmp_path
) -> None:
    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    store = client.app.state.fact_store
    call = _inference_call("quarantined-call")
    store.store_inference_call(call)
    store.quarantine_fact(
        "testorg",
        FactTable.INFERENCE_CALLS,
        call.inference_call_id,
        reason="operator review",
    )
    revision = store.quarantine_revision("testorg")

    model = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    lifecycle = client.get(
        "/v1/reports/accepted-work-lifecycle",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert model.status_code == lifecycle.status_code == 200
    assert model.json()["report"]["rows"] == []
    assert model.json()["report"]["fate_provenance"]["quarantine_revision"] == revision
    lifecycle_provenance = lifecycle.json()["report"]["provenance"]
    assert {item["quarantine_revision"] for item in lifecycle_provenance.values()} == {
        revision
    }


@pytest.mark.parametrize(
    "error_type",
    ["OperationalError", "DisconnectionError", "InterfaceError", "TimeoutError"],
)
def test_report_database_unavailability_uses_the_sanitized_shared_503(
    client, monkeypatch, error_type
) -> None:
    from sqlalchemy import exc as sa_exc

    error_cls = getattr(sa_exc, error_type)

    def fail(*args, **kwargs):
        raise error_cls(
            "private-statement",
            {"token": "private-token"},
            RuntimeError("private-driver-detail"),
        )

    _patch_report_service(monkeypatch, "model_report_payload", fail)

    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": {
            "code": "database_unavailable",
            "message": "PostgreSQL fact store unavailable",
        }
    }
    assert "private" not in response.text


def test_report_rejects_a_serialized_response_over_64_mib(client, monkeypatch) -> None:
    from sediment_api.routers import reports

    assert reports._MAX_REPORT_RESPONSE_BYTES == 64 * 1024 * 1024
    _patch_report_service(
        monkeypatch,
        "model_report_payload",
        lambda *args, **kwargs: {"rows": [{"model": "x" * 256}]},
    )
    monkeypatch.setattr(reports, "_MAX_REPORT_RESPONSE_BYTES", 128)

    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "report response exceeds the fixed limit"}


def test_representative_bounded_payload_meets_regression_ceilings(
    client, monkeypatch, tmp_path
) -> None:
    import time

    from sediment_api.config import settings

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    store = client.app.state.fact_store
    for index in range(250):
        store.store_inference_call(
            _inference_call(f"bounded-{index:04d}", model=f"model-{index:04d}")
        )

    started = time.perf_counter()
    response = client.get(
        "/v1/reports/model-outcomes",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert len(response.json()["report"]["rows"]) == 250
    # This guards a representative 250-model payload. It doesn't claim to
    # benchmark the maximum 50,000-call cohort or a 64 MiB response.
    assert elapsed < 10.0
    assert len(response.content) < 64 * 1024 * 1024


def test_lifecycle_route_rejects_invalid_nested_count(client, monkeypatch, tmp_path):
    from dataclasses import replace
    from sediment_api.config import settings
    from sediment_api.services import operational_reports

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "mirrors"))
    generate = operational_reports.generate_accepted_work_lifecycle_report

    def invalid_report(*args, **kwargs):
        report = generate(*args, **kwargs)
        return replace(
            report, accepted_work=replace(report.accepted_work, accepted_calls="12")
        )

    _patch_report_service(
        monkeypatch, "generate_accepted_work_lifecycle_report", invalid_report
    )
    response = client.get(
        "/v1/reports/accepted-work-lifecycle",
        params=_params(),
        headers={"Authorization": "Bearer test-operator-token-3a7e-2f6c"},
    )
    assert response.status_code == 500
    assert response.json() == {"detail": "work failed"}


def test_model_outcomes_missing_mirrors_returns_409_on_candidate_limits(
    client, monkeypatch, tmp_path
) -> None:
    from datetime import timedelta

    from sediment_api.config import settings
    from sediment_api.services import operational_reports
    from sediment_core import ForgeProvider, Push
    from sediment_core import store as store_module

    monkeypatch.setattr(settings, "mirror_path", str(tmp_path / "empty-mirrors"))
    store = client.app.state.fact_store
    push_time = datetime(2026, 9, 1, 12, 10, tzinfo=UTC)
    store.store_push(
        Push(
            org_id="testorg",
            provider=ForgeProvider.GITHUB,
            repo="testorg/service",
            repository_provider=ForgeProvider.GITHUB,
            repository_host="github.com",
            repository_id="9001",
            clone_url="https://github.com/testorg/service.git",
            ref="refs/heads/main",
            before_sha=None,
            after_sha="a" * 40,
            captured_at=push_time,
        )
    )
    for index in range(2):
        call = _inference_call(f"limit-{index}").model_copy(
            update={
                "observed_at": push_time - timedelta(minutes=5 - index),
                "captured_at": push_time - timedelta(minutes=5 - index),
            }
        )
        store.store_inference_call(call)

    headers = {"Authorization": "Bearer test-operator-token-3a7e-2f6c"}

    # Exact-limit succeeds with HTTP 200.
    monkeypatch.setattr(operational_reports, "_SUPPORTING_FACT_LIMIT", 2)
    ok = client.get("/v1/reports/model-outcomes", params=_params(), headers=headers)
    assert ok.status_code == 200

    # Over row limit returns HTTP 409 even when mirrors are absent.
    monkeypatch.setattr(operational_reports, "_SUPPORTING_FACT_LIMIT", 1)
    over_rows = client.get(
        "/v1/reports/model-outcomes", params=_params(), headers=headers
    )
    assert over_rows.status_code == 409
    assert over_rows.json() == {"detail": "report evidence exceeds the fixed limit"}

    # Over byte budget returns HTTP 409 even when mirrors are absent.
    monkeypatch.setattr(operational_reports, "_SUPPORTING_FACT_LIMIT", 10)
    monkeypatch.setattr(store_module, "INFERENCE_PROJECTION_BYTES_LIMIT", 10)
    over_bytes = client.get(
        "/v1/reports/model-outcomes", params=_params(), headers=headers
    )
    assert over_bytes.status_code == 409
    assert over_bytes.json() == {"detail": "report evidence exceeds the fixed limit"}
