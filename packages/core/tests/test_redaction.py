# SPDX-License-Identifier: AGPL-3.0-or-later
"""Basic credential redaction before facts reach PostgreSQL."""

from __future__ import annotations

import time
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import pytest
from sediment_core import (
    AgentHarness,
    CIOutcome,
    CIProvider,
    CIResult,
    EditObservation,
    ForgeProvider,
    GatewayProvider,
    InferenceCall,
    InferenceMessage,
    Push,
    REDACTION_MARKER,
    RejectedEdit,
    TransformationReason,
    ReasoningPart,
    TextPart,
    ToolCallPart,
    ToolCallResponsePart,
    redact_fact,
)


def _inference_call(
    *,
    input_text: str = "hello",
    output_text: str = "world",
    raw: dict | None = None,
    **over,
) -> InferenceCall:
    base = dict(
        org_id="acme",
        session_id="sess-1",
        user_id="dev-1",
        gateway_provider=GatewayProvider.LITELLM,
        model="model-1",
        input_messages=[
            InferenceMessage(role="user", parts=[TextPart(content=input_text)])
        ],
        output_messages=[
            InferenceMessage(role="assistant", parts=[TextPart(content=output_text)])
        ],
        model_call_id="model-call-1",
        raw={} if raw is None else raw,
    )
    base.update(over)
    return InferenceCall(**base)


def test_redacts_nested_structured_and_text_credentials() -> None:
    authorization = "authorization-token-1234567890"
    api_key = "provider-key-1234567890123456"
    bare_bearer = "bare-bearer-token-1234567890"
    provider_key = "sk-proj-abcdefghijklmnopqrstuvwxyz"
    fact = _inference_call(
        raw={
            "headers": {"Authorization": f"Bearer {authorization}"},
            "nested": [
                {"provider_api_key": api_key},
                f"Bearer {bare_bearer}",
                provider_key,
            ],
        }
    )

    redacted, counts = redact_fact(fact)

    assert redacted.raw == {
        "headers": {"Authorization": f"Bearer {REDACTION_MARKER}"},
        "nested": [
            {"provider_api_key": REDACTION_MARKER},
            f"Bearer {REDACTION_MARKER}",
            REDACTION_MARKER,
        ],
    }
    assert counts == Counter(
        {
            TransformationReason.STRUCTURED_CREDENTIAL: 2,
            TransformationReason.BEARER_TOKEN: 1,
            TransformationReason.PROVIDER_KEY: 1,
        }
    )


def test_redacts_inference_parts_without_changing_identity() -> None:
    labeled = "labeled-api-key-1234567890"
    authorization = "authorization-value-1234567890"
    tool_token = "tool-bearer-token-1234567890"
    identity = "sk-proj-identitymustnotchange"
    fact = _inference_call(
        session_id=identity,
        user_id=identity,
        model=identity,
        model_call_id=identity,
        input_text=f"api_key = '{labeled}'",
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    TextPart(content=f"Authorization: Bearer {authorization}"),
                    ToolCallPart(
                        id=identity,
                        name="Write",
                        arguments={"content": f"Bearer {tool_token}"},
                    ),
                ],
            )
        ],
    )

    redacted, counts = redact_fact(fact)

    assert redacted.input_messages[0].parts[0].content == (
        f"api_key = '{REDACTION_MARKER}'"
    )
    assert redacted.output_messages[0].parts[0].content == (
        f"Authorization: Bearer {REDACTION_MARKER}"
    )
    assert redacted.output_messages[0].parts[1].arguments == {
        "content": f"Bearer {REDACTION_MARKER}"
    }
    assert redacted.session_id == identity
    assert redacted.user_id == identity
    assert redacted.model == identity
    assert redacted.model_call_id == identity
    assert redacted.output_messages[0].parts[1].id == identity
    assert counts == Counter(
        {
            TransformationReason.API_KEY_ASSIGNMENT: 1,
            TransformationReason.AUTHORIZATION_HEADER: 1,
            TransformationReason.BEARER_TOKEN: 1,
        }
    )


def test_redacts_readable_reasoning_without_dropping_the_part() -> None:
    credential = "reasoning-token-1234567890"
    fact = _inference_call(
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[ReasoningPart(content=f"Authorization: Bearer {credential}")],
            )
        ]
    )

    redacted, counts = redact_fact(fact)

    assert redacted.output_messages[0].parts == [
        ReasoningPart(content=f"Authorization: Bearer {REDACTION_MARKER}")
    ]
    assert counts == Counter({TransformationReason.AUTHORIZATION_HEADER: 1})


def test_cross_part_credential_propagation_is_recursive() -> None:
    credential = "secret-from-tool"
    call = _inference_call(
        input_messages=[
            InferenceMessage(
                role="tool",
                parts=[
                    ToolCallResponsePart(
                        id="tool-1", result={"nested": [{"api_key": credential}]}
                    )
                ],
            )
        ],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    TextPart(content=credential),
                    ToolCallPart(
                        id="tool-2",
                        name="write",
                        arguments={"nested": [credential]},
                    ),
                ],
            )
        ],
        raw={"echo": {"value": credential}},
    )

    redacted, counts = redact_fact(call)

    assert redacted.input_messages[0].parts[0].result == {
        "nested": [{"api_key": REDACTION_MARKER}]
    }
    assert redacted.output_messages[0].parts[0].content == REDACTION_MARKER
    assert redacted.output_messages[0].parts[1].arguments == {
        "nested": [REDACTION_MARKER]
    }
    assert redacted.raw == {"echo": {"value": REDACTION_MARKER}}
    assert counts == Counter({TransformationReason.STRUCTURED_CREDENTIAL: 4})


def test_redacts_applied_and_rejected_edit_text_without_changing_paths() -> None:
    at = datetime(2026, 8, 19, tzinfo=UTC)
    path = "sk-proj-pathmustnotchange"
    applied = EditObservation(
        org_id="acme",
        session_id="sess-1",
        user_id="dev-1",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path=path,
        call_ref_kind="tool_call",
        call_ref_id="call-1",
        operation="replace",
        applied_text="api_key='original-key-1234567890'",
        observed_file_text="Bearer final-token-1234567890",
        occurred_at=at,
    )
    rejected = RejectedEdit(
        org_id="acme",
        session_id="sess-1",
        user_id="dev-1",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path=path,
        call_ref_kind="tool_call",
        call_ref_id="call-2",
        operation="replace",
        proposed="sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        occurred_at=at,
    )

    redacted_applied, applied_counts = redact_fact(applied)
    redacted_rejected, rejected_counts = redact_fact(rejected)

    assert redacted_applied.applied_text == f"api_key='{REDACTION_MARKER}'"
    assert redacted_applied.observed_file_text == f"Bearer {REDACTION_MARKER}"
    assert redacted_applied.file_path == path
    assert applied_counts == Counter(
        {
            TransformationReason.API_KEY_ASSIGNMENT: 1,
            TransformationReason.BEARER_TOKEN: 1,
        }
    )
    assert redacted_rejected.proposed == REDACTION_MARKER
    assert redacted_rejected.file_path == path
    assert rejected_counts == Counter({TransformationReason.PROVIDER_KEY: 1})


def test_redacts_ci_reason_without_changing_run_identity() -> None:
    outcome = CIOutcome(
        org_id="acme",
        provider=CIProvider.JENKINS,
        run_id="sk-proj-runidentitymustnotchange",
        repo="acme/backend",
        repository_provider="github",
        repository_host="github.com",
        repository_id="42",
        commit_sha="a" * 40,
        branch="main",
        result=CIResult.ERROR,
        reason="Authorization: Bearer ci-reason-token-1234567890",
    )

    redacted, counts = redact_fact(outcome)

    assert redacted.reason == f"Authorization: Bearer {REDACTION_MARKER}"
    assert redacted.run_id == "sk-proj-runidentitymustnotchange"
    assert counts == Counter({TransformationReason.AUTHORIZATION_HEADER: 1})


def test_clamps_ci_reason_grown_past_max_length_by_redaction() -> None:
    reason = "a" * 4082 + '"api_key": "x"'
    assert len(reason) == 4096
    outcome = CIOutcome(
        org_id="acme",
        provider=CIProvider.GITHUB_ACTIONS,
        run_id="run-clamp",
        repo="acme/backend",
        repository_provider="github",
        repository_host="github.com",
        repository_id="42",
        commit_sha="a" * 40,
        branch="main",
        result=CIResult.FAILED,
        reason=reason,
    )

    redacted, counts = redact_fact(outcome)

    assert len(redacted.reason) <= 4096
    assert redacted.reason.endswith(REDACTION_MARKER)
    assert '"x"' not in redacted.reason
    assert counts == Counter({TransformationReason.STRUCTURED_CREDENTIAL: 1})
    assert redacted.run_id == "run-clamp"
    CIOutcome.model_validate(redacted.model_dump(mode="python"))
    re_redacted, second_counts = redact_fact(redacted)
    assert re_redacted.reason == redacted.reason
    assert second_counts == Counter()


def test_redaction_is_idempotent() -> None:
    fact = _inference_call(
        input_text="api_key='labeled-key-1234567890'",
        output_text="sk-proj-abcdefghijklmnopqrstuvwxyz",
        raw={
            "Authorization": "Bearer authorization-token-1234567890",
            "OPENAI-API-KEY": "provider-key-1234567890",
        },
    )

    redacted_once, first_counts = redact_fact(fact)
    redacted_twice, second_counts = redact_fact(redacted_once)

    assert redacted_twice == redacted_once
    assert first_counts == Counter(
        {
            TransformationReason.STRUCTURED_CREDENTIAL: 2,
            TransformationReason.PROVIDER_KEY: 1,
            TransformationReason.API_KEY_ASSIGNMENT: 1,
        }
    )
    assert second_counts == Counter()


def test_redaction_ignores_low_confidence_text() -> None:
    content = (
        "Bearer of bad news; Authorization: Bearer short; "
        "api_key='short'; sk-short; monkey=abcdefghijklmnopqrstuvwxyz; "
        'notapi_key=abcdefghijklmnopqrstuvwxyz; {"monkey":"short"}'
    )
    fact = _inference_call(
        input_text=content,
        output_text="abcdefghijklmnopqrstuvwxyz0123456789",
        raw={"turkey": "abcdefghijklmnopqrstuvwxyz0123456789"},
    )

    redacted, counts = redact_fact(fact)

    assert redacted == fact
    assert counts == Counter()


@pytest.mark.parametrize(
    ("content", "expected", "reason"),
    [
        (
            '{"api_key":"json-secret-1234567890"}',
            f'{{"api_key":"{REDACTION_MARKER}"}}',
            TransformationReason.STRUCTURED_CREDENTIAL,
        ),
        (
            '{"api_key":"short"}',
            f'{{"api_key":"{REDACTION_MARKER}"}}',
            TransformationReason.STRUCTURED_CREDENTIAL,
        ),
        (
            '"x-api-key": "header-secret-1234567890"',
            f'"x-api-key": "{REDACTION_MARKER}"',
            TransformationReason.STRUCTURED_CREDENTIAL,
        ),
        (
            "AZURE_OPENAI_API_KEY=azure-secret-1234567890",
            f"AZURE_OPENAI_API_KEY={REDACTION_MARKER}",
            TransformationReason.API_KEY_ASSIGNMENT,
        ),
        (
            "GOOGLE_GENERATIVE_AI_API_KEY='google-secret-1234567890'",
            f"GOOGLE_GENERATIVE_AI_API_KEY='{REDACTION_MARKER}'",
            TransformationReason.API_KEY_ASSIGNMENT,
        ),
    ],
)
def test_redacts_credential_assignments(
    content: str, expected: str, reason: TransformationReason
) -> None:
    redacted, counts = redact_fact(_inference_call(output_text=content))

    assert redacted.output_messages[0].parts[0].content == expected
    assert counts == Counter({reason: 1})


def test_redacts_quoted_json_authorization_with_spaces() -> None:
    fact = _inference_call(
        raw={
            "arguments": '{"authorization":"Digest username=\\"Mufasa\\", '
            'realm=\\"sediment-realm\\"",'
            '"proxy-authorization":"Digest abc 123"}'
        }
    )

    redacted, counts = redact_fact(fact)

    assert redacted.raw == {
        "arguments": f'{{"authorization":"{REDACTION_MARKER}",'
        f'"proxy-authorization":"{REDACTION_MARKER}"}}'
    }
    assert counts == Counter({TransformationReason.STRUCTURED_CREDENTIAL: 2})


def test_redacts_unterminated_quoted_values() -> None:
    fact = _inference_call(
        output_text="api_key='generic-secret-1234567890",
        raw={"arguments": '{"authorization":"Digest username=secret-value'},
    )

    redacted, counts = redact_fact(fact)
    redacted_twice, second_counts = redact_fact(redacted)

    assert redacted.output_messages[0].parts[0].content == (
        f"api_key='{REDACTION_MARKER}"
    )
    assert redacted.raw == {"arguments": f'{{"authorization":"{REDACTION_MARKER}'}
    assert counts == Counter(
        {
            TransformationReason.STRUCTURED_CREDENTIAL: 1,
            TransformationReason.API_KEY_ASSIGNMENT: 1,
        }
    )
    assert redacted_twice == redacted
    assert second_counts == Counter()


def test_redacts_quoted_backslash_run_in_linear_time() -> None:
    content = "'api_key':'" + "\\" * 36 + "\nx"
    fact = _inference_call(output_text=content)

    started = time.perf_counter()
    redacted, counts = redact_fact(fact)

    assert time.perf_counter() - started < 0.5
    assert redacted.output_messages[0].parts[0].content == (
        f"'api_key':'{REDACTION_MARKER}\nx"
    )
    assert counts == Counter({TransformationReason.STRUCTURED_CREDENTIAL: 1})


@pytest.mark.parametrize(
    "label",
    [
        "A_B_C_D_E_F_G_H_I_API_KEY",
        "A-B-C-D-E-F-G-H-I-API-KEY",
        "--api-key",
        "prefix--api-key",
        "a_" * 15_000 + "API_KEY",
    ],
)
@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_redacts_unbounded_api_key_labels(label: str, quote: str) -> None:
    prefix = f"{quote}{label}{quote}="
    fact = _inference_call(output_text=prefix + "synthetic0123456789")

    started = time.perf_counter()
    redacted, counts = redact_fact(fact)

    assert time.perf_counter() - started < 0.5
    assert redacted.output_messages[0].parts[0].content == prefix + REDACTION_MARKER
    assert counts == Counter({TransformationReason.API_KEY_ASSIGNMENT: 1})


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("ending", ["", "\\", "\\" * 37])
def test_redacts_truncated_quoted_credentials(quote: str, ending: str) -> None:
    prefix = f"{quote}authorization{quote}: {quote}"
    content = prefix + "synthetic\\" + quote + "secret" + ending + "\nnext line"
    fact = _inference_call(output_text=content)

    redacted, counts = redact_fact(fact)
    again, again_counts = redact_fact(redacted)

    assert redacted.output_messages[0].parts[0].content == (
        prefix + REDACTION_MARKER + "\nnext line"
    )
    assert counts == Counter({TransformationReason.STRUCTURED_CREDENTIAL: 1})
    assert again == redacted
    assert again_counts == Counter()


def test_redacts_hyphenated_label_run_in_linear_time() -> None:
    fact = _inference_call(output_text="a-" * 15_000)

    started = time.perf_counter()
    redacted, counts = redact_fact(fact)

    assert time.perf_counter() - started < 0.5
    assert redacted == fact
    assert counts == Counter()


def test_propagates_many_structured_credentials_in_linear_time() -> None:
    credentials = [f"secret-{index:06d}-abcdefgh" for index in range(1000)]
    fact = _inference_call(
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    ToolCallPart(
                        id=f"tool-{index}",
                        name="fetch",
                        arguments={"x_api_key": credential},
                    )
                    for index, credential in enumerate(credentials)
                ],
            )
        ],
        raw={"echoes": credentials},
    )

    started = time.perf_counter()
    redacted, counts = redact_fact(fact)

    assert time.perf_counter() - started < 0.5
    assert redacted.raw == {"echoes": [REDACTION_MARKER] * len(credentials)}
    assert counts == Counter(
        {TransformationReason.STRUCTURED_CREDENTIAL: 2 * len(credentials)}
    )


def test_known_credential_propagation_is_linear_in_fact_size() -> None:
    credentials = [f"shared-prefix-{index:06d}" for index in range(20_000)]
    # Lines that share every credential's prefix defeat a regex alternation.
    echo = "\n".join(
        f"shared-prefix-{index % 20_000:06d}-near-miss" for index in range(80_000)
    )
    nested: object = [{"api_key": credential} for credential in credentials]
    fact = _inference_call(
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    ToolCallPart(id="tool", name="fetch", arguments={"items": nested}),
                    TextPart(content=f"{echo}\n{credentials[-1]}\nlast"),
                ],
            )
        ],
    )

    started = time.perf_counter()
    redacted, counts = redact_fact(fact)

    assert time.perf_counter() - started < 1.5
    assert redacted.output_messages[0].parts[1].content == (
        f"{echo}\n{REDACTION_MARKER}\nlast"
    )
    assert counts == Counter(
        {TransformationReason.STRUCTURED_CREDENTIAL: len(credentials) + 1}
    )


@pytest.mark.parametrize("source", ["raw", "tool"])
@pytest.mark.parametrize(
    ("credential", "propagates"),
    [
        ("}", False),
        ("test", False),
        ("EMPTY", False),
        ("1234567", False),
        ("Not-Needed", False),
        ("Bearer test", False),
        ("12345678", True),
        ("Bearer synthetic-example-value", True),
    ],
)
def test_only_a_distinctive_credential_propagates(
    source: str, credential: str, propagates: bool
) -> None:
    line = credential.removeprefix("Bearer ")
    content = f"before\n{line}\nafter"
    settings = {"api_key": credential}
    parts = [TextPart(content=content)]
    if source == "tool":
        parts.append(ToolCallPart(id="t", name="run", arguments=settings))
    fact = InferenceCall(
        org_id="acme",
        session_id="session",
        gateway_provider="litellm",
        input_messages=[],
        output_messages=[InferenceMessage(role="assistant", parts=parts)],
        raw=settings if source == "raw" else {},
    )
    clean, _ = redact_fact(fact)
    [message] = clean.output_messages
    # The field itself is always redacted.
    field = clean.raw if source == "raw" else message.parts[1].arguments
    assert field["api_key"] != credential
    assert REDACTION_MARKER in field["api_key"]
    expected = content.replace(line, REDACTION_MARKER) if propagates else content
    assert message.parts[0].content == expected


def test_credential_with_a_line_break_is_redacted_but_does_not_propagate() -> None:
    credential = "first-line-secret\nsecond-line-secret"
    redacted, counts = redact_fact(
        _inference_call(
            output_messages=[
                InferenceMessage(
                    role="assistant",
                    parts=[
                        ToolCallPart(
                            id="tool", name="fetch", arguments={"api_key": credential}
                        ),
                        TextPart(content=credential),
                    ],
                )
            ],
        )
    )

    call, text = redacted.output_messages[0].parts
    assert call.arguments == {"api_key": REDACTION_MARKER}
    assert text.content == credential
    assert counts == Counter({TransformationReason.STRUCTURED_CREDENTIAL: 1})


def _push(clone_url: str) -> Push:
    return Push(
        org_id="acme",
        provider=ForgeProvider.GITHUB,
        repository_provider=ForgeProvider.GITHUB,
        repository_host="github.com",
        repository_id="101",
        repo="acme/repo",
        clone_url=clone_url,
        ref="refs/heads/main",
        before_sha="a" * 40,
        after_sha="b" * 40,
    )


@pytest.mark.parametrize("scheme", ["http", "https", "ssh", "git", "SSH", "git+ssh"])
@pytest.mark.parametrize(
    "userinfo",
    [
        "x-access-token:synthetic-password",
        "user:p@synthetic-password",
        "user:p@@synthetic-password",
        "user:p%40synthetic-password",
        "synthetic-token",
        ":synthetic-password",
    ],
)
def test_redacts_push_clone_url_credentials(scheme: str, userinfo: str) -> None:
    suffix = "github.com/acme/repo.git"
    push = _push(f"{scheme}://{userinfo}@{suffix}")

    redacted, counts = redact_fact(push)
    again, again_counts = redact_fact(redacted)

    marker = quote(REDACTION_MARKER, safe="")
    assert redacted.clone_url == f"{scheme}://{marker}@{suffix}"
    assert urlsplit(redacted.clone_url).hostname == "github.com"
    changed = {"clone_url", "ingest_transformations"}
    assert redacted.model_dump(exclude=changed) == push.model_dump(exclude=changed)
    [audit] = redacted.ingest_transformations
    assert audit.model_dump(mode="json") == {
        "location": "/clone_url",
        "operation": "redacted",
        "reason": "url_credentials",
        "count": 1,
    }
    assert push.clone_url == f"{scheme}://{userinfo}@{suffix}"
    assert counts == Counter({TransformationReason.URL_CREDENTIALS: 1})
    assert again == redacted
    assert again_counts == Counter()


def test_clone_url_redaction_preserves_ipv6_port_path_query_and_fragment() -> None:
    suffix = "[2001:db8::1]:2222/acme/repo@revision.git?contact=a@b#owner@host"
    push = _push(f"ssh://user:p@synthetic-password@{suffix}")

    redacted, counts = redact_fact(push)

    assert redacted.clone_url == f"ssh://{quote(REDACTION_MARKER, safe='')}@{suffix}"
    parsed = urlsplit(redacted.clone_url)
    assert (parsed.hostname, parsed.port) == ("2001:db8::1", 2222)
    assert counts == Counter({TransformationReason.URL_CREDENTIALS: 1})


@pytest.mark.parametrize("prefix", ["\x1bhttps://", "\x01 \tssh://", "ht\ntps\t:/\r/"])
def test_redacts_clone_url_as_recognized_by_urlsplit(prefix: str) -> None:
    suffix = "forge.example:2222/acme/repo.git#keep\tthis"
    push = _push(f"{prefix}dev:synthetic-password@{suffix}")
    parsed = urlsplit(push.clone_url)
    assert parsed.password == "synthetic-password"

    redacted, counts = redact_fact(push)

    assert redacted.clone_url == f"{prefix}{quote(REDACTION_MARKER, safe='')}@{suffix}"
    assert urlsplit(redacted.clone_url) == parsed._replace(
        netloc=f"{quote(REDACTION_MARKER, safe='')}@forge.example:2222"
    )
    assert counts == Counter({TransformationReason.URL_CREDENTIALS: 1})
    assert redact_fact(redacted) == (redacted, Counter())


def test_redacts_nested_clone_urls_without_redacting_unrelated_at_signs() -> None:
    outer = "user:outer"
    nested = "dev:p@synthetic-password"
    push = _push(
        f"https://{outer}@forge.example/repo@revision.git?contact=a@b"
        f"&next=https://{nested}@other.example:443/repo"
        "#fallback=ssh://git@[2001:db8::1]/repo"
    )
    redacted, counts = redact_fact(push)

    marker = quote(REDACTION_MARKER, safe="")
    assert redacted.clone_url == (
        f"https://{marker}@forge.example/repo@revision.git?contact=a@b"
        f"&next=https://{marker}@other.example:443/repo"
        f"#fallback=ssh://{marker}@[2001:db8::1]/repo"
    )
    assert counts == Counter({TransformationReason.URL_CREDENTIALS: 3})
    assert redact_fact(redacted) == (redacted, Counter())


@pytest.mark.parametrize(
    "clone_url",
    [
        "https://github.com/acme/repo.git",
        "ssh://[2001:db8::1]:2222/acme/repo.git",
        "https://github.com/acme/repo@revision.git",
        "https://github.com?contact=user@host",
        "https://github.com#contact=user@host",
        "https://github.com/acme/repo.git?next=ssh://host/repo@tag",
        "git@github.com:acme/repo.git",
        "/tmp/acme/repo@revision.git",
        "file:///tmp/acme/repo.git",
        "not-a-url",
    ],
)
def test_clone_url_without_userinfo_is_unchanged(clone_url: str) -> None:
    push = _push(clone_url)

    redacted, counts = redact_fact(push)

    assert redacted == push
    assert counts == Counter()


def test_sender_redaction_leaves_an_audited_change() -> None:
    # A sender that redacts before it buffers sends the marker and no audit.
    fact = _inference_call(
        input_messages=[
            InferenceMessage(role="user", parts=[TextPart(content="untouched")]),
            InferenceMessage(
                role="user",
                parts=[TextPart(content=f"key {REDACTION_MARKER} {REDACTION_MARKER}")],
            ),
        ],
        output_messages=[
            InferenceMessage(
                role="assistant",
                parts=[
                    ToolCallPart(
                        id="t", name="Write", arguments={"a": [REDACTION_MARKER]}
                    )
                ],
            )
        ],
        raw={"echo": REDACTION_MARKER},
    )
    redacted, _ = redact_fact(fact)
    assert redacted.input_messages == fact.input_messages
    assert [(e.location, e.count) for e in redacted.ingest_transformations] == [
        ("/input_messages/1/parts/0/content", 2),
        ("/output_messages/0/parts/0/arguments", 1),
    ]
    again, counts = redact_fact(redacted)
    assert again == redacted
    assert not counts
