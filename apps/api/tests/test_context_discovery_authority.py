# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded Session grants preserve credential and singleton contracts."""

import json

import pytest
from pydantic import SecretStr, ValidationError

from sediment_api.config import settings
from sediment_api.routers import query

from test_retrieval_authority import TOKEN, configured


def plural(**values):
    return configured(
        retrieval_session_id=None,
        retrieval_session_ids=values.pop(
            "retrieval_session_ids", ["second", " first "]
        ),
        **values,
    )


def test_plural_grant_normalizes_and_preserves_bounded_set():
    config = plural()
    assert config.retrieval_session_ids == ["second", "first"]
    assert config.context_session_ids == ("first", "second")
    assert configured().context_session_ids == ("source-session",)
    assert (
        configured(retrieval_token=None, retrieval_session_id=None).context_session_ids
        == ()
    )
    assert (
        len(
            plural(
                retrieval_session_ids=[f"s-{i}" for i in range(32)]
            ).context_session_ids
        )
        == 32
    )


@pytest.mark.parametrize(
    "value",
    [
        [],
        ["same", " same "],
        [""],
        ["  "],
        [None],
        [1],
        [True],
        ["bad\x00id"],
        ["bad\ud800id"],
        [f"s-{i}" for i in range(33)],
        {},
        "null",
        "[bad-json",
        '["sentinel-private-id"]' + " " * 16384,
        ["sentinel-private-id" * 1000],
    ],
)
def test_invalid_plural_grant_fails_without_echo(value):
    with pytest.raises(ValidationError) as failure:
        plural(retrieval_session_ids=value)
    assert "sentinel-private-id" not in str(failure.value)
    assert TOKEN not in str(failure.value)


@pytest.mark.parametrize(
    "values",
    [
        {"retrieval_session_ids": ["other"]},
        {
            "retrieval_session_id": None,
            "retrieval_session_ids": ["other"],
            "retrieval_token": None,
        },
        {"retrieval_session_id": None, "retrieval_session_ids": None},
    ],
)
def test_grant_requires_exactly_one_source_setting_and_token(values):
    with pytest.raises(ValidationError):
        configured(**values)


def test_plural_json_environment_limit_precedes_decode(monkeypatch):
    monkeypatch.setenv("SEDIMENT_RETRIEVAL_SESSION_IDS", '[" padded "]')
    assert configured(retrieval_session_id=None).context_session_ids == ("padded",)
    exact = '["' + "x" * (16384 - 4) + '"]'
    assert len(exact.encode()) == 16384
    assert len(plural(retrieval_session_ids=exact).context_session_ids) == 1
    with pytest.raises(ValidationError):
        plural(retrieval_session_ids=exact + " ")
    # Bound UTF-8 bytes, including whitespace the JSON decoder would discard.
    with pytest.raises(ValidationError):
        plural(retrieval_session_ids='["' + "é" * 8191 + '"]')


@pytest.mark.parametrize(
    "token",
    [
        "short",
        "operator-test-token-long-enough",
        "capture-test-token-long-enough",
        "legacy-test-token-long-enough",
        "webhook-test-token-long-enough",
    ],
)
@pytest.mark.parametrize("dev_mode", [True, False])
def test_plural_retains_strong_distinct_retrieval_secret(token, dev_mode):
    with pytest.raises(ValidationError):
        plural(retrieval_token=token, dev_mode=dev_mode)


@pytest.fixture
def plural_credential(monkeypatch):
    monkeypatch.setattr(settings, "retrieval_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "retrieval_session_id", None)
    monkeypatch.setattr(settings, "retrieval_session_ids", ["second", "first"])


def test_plural_identity_is_sorted_without_singleton_default(client, plural_credential):
    response = client.get("/v1/me", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json() == {
        "org_id": settings.org_id,
        "version": __import__("sediment_api").__version__,
        "authority": "retrieval",
        "client_id": "retrieval",
        "source_session_ids": ["first", "second"],
    }


@pytest.mark.parametrize("ids", [["first"], ["second", "first"]])
def test_plural_never_gives_legacy_route_a_default(
    client, plural_credential, monkeypatch, ids
):
    monkeypatch.setattr(settings, "retrieval_session_ids", ids)
    for token in (TOKEN, settings.operator_token.get_secret_value()):
        response = client.post(
            "/query/context",
            headers={"Authorization": f"Bearer {token}"},
            json={"schema_version": 1, "query": "goal"},
        )
        assert response.status_code == 404


@pytest.mark.parametrize("mode", ["plural", "single", "disabled"])
def test_worker_grant_uses_validated_settings_not_ambient_environment(
    monkeypatch, mode
):
    from fastapi import HTTPException

    class NoStorage:
        def read_snapshot(self):
            pytest.fail("unauthorized worker opened storage")

    monkeypatch.setenv("SEDIMENT_RETRIEVAL_SESSION_IDS", '["ambient-untrusted"]')
    monkeypatch.setenv("SEDIMENT_RETRIEVAL_SESSION_ID", "ambient-untrusted")
    monkeypatch.setenv("SEDIMENT_RETRIEVAL_TOKEN", "ambient-untrusted")
    monkeypatch.setattr(
        settings, "retrieval_token", None if mode == "disabled" else SecretStr(TOKEN)
    )
    monkeypatch.setattr(
        settings, "retrieval_session_id", "single" if mode == "single" else None
    )
    monkeypatch.setattr(
        settings,
        "retrieval_session_ids",
        ["second", "first"] if mode == "plural" else None,
    )
    selection = query.ContextSelectedRequest(
        schema_version=1, session_id="ambient-untrusted", query="goal"
    )
    with pytest.raises(HTTPException) as failure:
        query._run_context_retrieve(
            NoStorage(), selection, session_id=selection.session_id, scoped=True
        )
    assert failure.value.status_code == (404 if mode == "disabled" else 403)
    assert "ambient-untrusted" not in str(failure.value.detail)


def test_plural_grant_keeps_valid_utf8_ids_inside_setting_bound():
    ids = ["é" * 8000]
    config = plural(retrieval_session_ids=ids)
    serialized = json.dumps(
        config.retrieval_session_ids, ensure_ascii=False, separators=(",", ":")
    )
    assert plural(retrieval_session_ids=serialized).context_session_ids == tuple(ids)


def test_identical_out_of_scope_calls_leave_discovery_bytes_unchanged(
    client, plural_credential
):
    from test_evidence_query import _call

    store = client.app.state.fact_store
    store.store_inference_call(_call("allowed", session="first"))

    def discover(token):
        response = client.post(
            "/query/context/discover",
            headers={"Authorization": f"Bearer {token}"},
            json={"schema_version": 1, "query": "goal"},
        )
        assert response.status_code == 200
        return response.content

    expected = discover(TOKEN)
    assert json.loads(expected)["coverage"]["found_sessions"] == 1
    store.store_inference_call(_call("outside", session="third"))
    store.store_inference_call(_call("foreign", session="first", org="foreign"))
    store.store_inference_call(_call("foreign-only", session="second", org="foreign"))
    assert (
        discover(TOKEN)
        == discover(settings.operator_token.get_secret_value())
        == expected
    )
