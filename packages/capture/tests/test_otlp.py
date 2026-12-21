# SPDX-License-Identifier: AGPL-3.0-or-later
"""OTLP log-record → DeveloperDecision translation.

Driven by committed sanitized wire captures from Copilot, Claude Code,
and Codex. HTTP receiver tests live with the ingest app.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from sediment_capture import parse_otlp_decisions
from sediment_core import AgentHarness, InteractionMode

FIXTURES = Path(__file__).parent / "fixtures" / "otlp"
ORG = "acme-corp"


def _fixture(agent: str, name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / agent / name).read_text())


def _translate(payload: dict[str, Any]) -> list:
    return parse_otlp_decisions(payload, org_id=ORG)


def _capture(payload):
    import sediment_capture

    assert callable(getattr(sediment_capture, "parse_otlp_logs", None))
    return sediment_capture.parse_otlp_logs(payload, org_id=ORG)


def _fact_values(facts):
    return [
        fact.model_dump(
            exclude={
                "decision_id",
                "observation_id",
                "rejection_id",
                "retry_linkage_id",
                "captured_at",
            }
        )
        for fact in facts
    ]


@pytest.mark.parametrize(
    "payload,containers,received,malformed",
    [
        ({}, 0, 0, 0),
        ({"resourceLogs": []}, 0, 0, 0),
        ({"resourceLogs": None}, 1, 0, 0),
        ({"resourceLogs": {}}, 1, 0, 0),
        ({"resourceLogs": [None, [], {}]}, 2, 0, 0),
        ({"resourceLogs": [{"scopeLogs": None}]}, 1, 0, 0),
        ({"resourceLogs": [{"scopeLogs": [None, {}, []]}]}, 2, 0, 0),
        ({"resourceLogs": [{"scopeLogs": [{"logRecords": None}]}]}, 1, 0, 0),
        ({"resourceLogs": [{"scopeLogs": [{"logRecords": {}}]}]}, 1, 0, 0),
        (
            {"resourceLogs": [{"scopeLogs": [{"logRecords": [None, [], 1, {}]}]}]},
            0,
            4,
            3,
        ),
    ],
)
def test_capture_counts_only_enumerable_records(
    payload, containers, received, malformed
):
    from copy import deepcopy

    before = deepcopy(payload)
    result = _capture(payload)
    assert result.records_received == received
    assert result.records_malformed == malformed
    assert result.records_translated == 0
    assert result.records_untranslated == received - malformed
    assert result.malformed_containers == containers
    assert result.decisions == []
    assert payload == before


def test_capture_counts_duplicate_positions_once_and_preserves_decisions():
    record = _fixture("claude_code", "tool_decision_accept_user.json")["resourceLogs"][
        0
    ]["scopeLogs"][0]["logRecords"][0]
    payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            record,
                            record,
                            {"body": []},
                            None,
                        ]
                    }
                ]
            }
        ]
    }
    result = _capture(payload)
    assert (
        result.records_received,
        result.records_translated,
        result.records_untranslated,
        result.records_malformed,
    ) == (4, 2, 1, 1)
    assert _fact_values(result.decisions) == _fact_values(
        parse_otlp_decisions(payload, org_id=ORG)
    )


@pytest.mark.parametrize("reverse_resources", [False, True])
def test_capture_preserves_all_native_sources_context_order_and_diagnostics(
    reverse_resources, caplog
):
    from copy import deepcopy

    resources = [
        resource
        for path in sorted(FIXTURES.rglob("*.json"))
        for resource in json.loads(path.read_text())["resourceLogs"]
    ]
    if reverse_resources:
        resources.reverse()
    # Keep result context across all scopes and resources. Malformed entries
    # do not renumber the object-only positions reported by existing parsers.
    resources.insert(0, {"scopeLogs": [{"logRecords": [None, {"body": []}]}]})
    resources.extend([None, {"scopeLogs": [None, {"logRecords": None}]}])
    payload = {"resourceLogs": resources}
    before = deepcopy(payload)
    caplog.set_level("INFO", logger="sediment.capture.otlp")
    legacy = _translate(payload)
    legacy_logs = [
        (r.message, getattr(r, "record_position", None)) for r in caplog.records
    ]
    caplog.clear()
    result = _capture(payload)
    assert _fact_values(result.decisions) == _fact_values(legacy)
    assert {fact.agent_harness for fact in result.decisions} >= {
        AgentHarness.CLAUDE_CODE,
        AgentHarness.CODEX,
        AgentHarness.COPILOT,
    }
    assert [
        (r.message, getattr(r, "record_position", None)) for r in caplog.records
    ] == legacy_logs
    assert result.records_translated > 0
    assert result.records_untranslated > 0
    assert result.records_malformed == 1
    assert result.malformed_containers == 3
    assert (
        result.records_received
        == result.records_translated
        + result.records_untranslated
        + result.records_malformed
    )
    assert payload == before


def test_capture_counts_one_record_once_when_two_translators_emit():
    # External vendor translators self-filter independently; retain that
    # behavior for records carrying both a Claude Code body and a Copilot event.
    record = _fixture("claude_code", "tool_decision_accept_user.json")["resourceLogs"][
        0
    ]["scopeLogs"][0]["logRecords"][0]
    record["attributes"].extend(
        _otlp_attrs(
            {
                "event.name": "copilot_chat.inline.done",
                "accepted": True,
                "request_id": "copilot-call",
                "copilot_chat.file.relative_path": "a.py",
            }
        )
    )
    payload = {
        "resourceLogs": [
            {
                "resource": {"attributes": _otlp_attrs({"session.id": "sess-1"})},
                "scopeLogs": [{"logRecords": [record]}],
            }
        ]
    }
    result = _capture(payload)
    assert len(result.decisions) == 2
    assert result.records_received == result.records_translated == 1
    assert result.records_untranslated == result.records_malformed == 0


def test_capture_counts_codex_partial_fanout_as_one_translated_record(caplog):
    patch = "*** Begin Patch\n*** Add File: invalid\x00.py\n+x\n*** Add File: valid.py\n+y\n*** End Patch"
    decision = _cx_record(
        **{
            "event.name": "codex.tool_decision",
            "call_id": "patch",
            "tool_name": "apply_patch",
            "decision": "approved",
            "source": "user",
        }
    )
    result = _cx_record(
        **{
            "event.name": "codex.tool_result",
            "call_id": "patch",
            "arguments": patch,
        }
    )
    capture = _capture(_cx_batch(None, {}, decision, result))
    assert [fact.file_path for fact in capture.decisions] == ["valid.py"]
    assert (
        capture.records_received,
        capture.records_translated,
        capture.records_untranslated,
        capture.records_malformed,
    ) == (4, 1, 2, 1)
    [invalid] = [r for r in caplog.records if r.message == "otlp_record_invalid"]
    assert invalid.record_position == 1


def _otlp_attrs(mapping: dict[str, object]) -> list[dict[str, Any]]:
    """OTLP AnyValue-encode a flat mapping (strings and bools cover the tests)."""
    return [
        {
            "key": k,
            "value": {"boolValue": v}
            if isinstance(v, bool)
            else {"stringValue": str(v)},
        }
        for k, v in mapping.items()
    ]


def _cx_record(**attrs: object) -> dict[str, Any]:
    """A Codex log record: identity on the record, timeUnixNano='0' like the
    wire. conversation.id defaults on so synthetic batches carry the (now
    mandatory) session identity unless a test removes it."""
    attrs.setdefault("conversation.id", "conv-1")
    return {
        "timeUnixNano": "0",
        "observedTimeUnixNano": "1783542925478460000",
        "attributes": _otlp_attrs(attrs),
    }


def _cx_batch(*records: dict, resource: dict | None = None) -> dict[str, Any]:
    """A Codex OTLP/JSON batch with resource identity from OTEL_RESOURCE_ATTRIBUTES."""
    res_attrs = resource or {"user.id": "developer-1", "org.id": "resource-org"}
    return {
        "resourceLogs": [
            {
                "resource": {"attributes": _otlp_attrs(res_attrs)},
                "scopeLogs": [{"logRecords": list(records)}],
            }
        ]
    }


def _logs(resource: dict[str, object] | None = None, **attrs: object) -> dict[str, Any]:
    """A one-record OTLP/JSON logs payload (Copilot-shaped: session on the
    resource) with the given record attributes."""
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _otlp_attrs(resource or {"session.id": "sess-1"})
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": "1782578510649000000",
                                "attributes": _otlp_attrs(attrs),
                            }
                        ]
                    }
                ],
            }
        ]
    }


def _typed_value(value: object) -> dict[str, Any]:
    """OTLP AnyValue-encode a value preserving its numeric/bool type — unlike
    ``_otlp_attrs``, which stringifies everything but bools. Needed for
    survival_rate_four_gram/time_delay_ms, which are wire-numeric (the
    fixture carries them as intValue) and must round-trip as such."""
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": value}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _logs_typed(
    resource: dict[str, object] | None = None, **attrs: object
) -> dict[str, Any]:
    """Like ``_logs``, but record attribute values keep their Python type
    (int/float/bool/str) instead of being stringified."""
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": _otlp_attrs(resource or {"session.id": "sess-1"})
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": "1782578510649000000",
                                "attributes": [
                                    {"key": k, "value": _typed_value(v)}
                                    for k, v in attrs.items()
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }


def test_translate_edit_feedback_reject() -> None:
    [d] = _translate(_fixture("copilot", "edit_feedback_reject_agent.json"))
    assert d.agent_harness is AgentHarness.COPILOT
    assert d.org_id == ORG  # the parameter — payload org attrs are not tenancy
    assert d.accepted is False
    assert d.explicit is True
    assert d.interaction_mode is InteractionMode.AGENT
    assert d.file_path == "example.md"
    assert d.session_id == "00000000-0000-0000-0000-000000000000"  # resource
    assert d.commit_sha == "0" * 40
    assert d.call_id == "11111111-1111-1111-1111-111111111111"
    assert d.occurred_at.year >= 2026  # mapped from timeUnixNano, not ingest


def test_translate_inline_done_accept() -> None:
    decisions = _translate(_fixture("copilot", "inline_done_accept.json"))
    done = [d for d in decisions if d.interaction_mode is InteractionMode.INLINE]
    assert len(done) == 1
    assert done[0].accepted is True
    assert done[0].explicit is True
    assert done[0].call_id is None  # inline.done carries no call_id


def test_translate_edit_survival_implicit_accept() -> None:
    decisions = _translate(_fixture("copilot", "edit_survival.json"))
    surv = [d for d in decisions if not d.explicit]
    assert surv
    assert all(d.accepted is True for d in surv)  # no_revert > 0
    assert all(d.interaction_mode is InteractionMode.AGENT for d in surv)


def test_translate_edit_survival_populates_graded_fields() -> None:
    # The graded survival_rate_four_gram / time_delay_ms fields ride
    # alongside the existing accepted=rate>0 boolean, not replacing it.
    [d] = _translate(_fixture("copilot", "edit_survival.json"))
    assert d.accepted is True
    assert d.edit_retention_score == 1.0  # fixture's survival_rate_four_gram=1
    assert d.observation_delay_ms == 0  # fixture's time_delay_ms=0
    assert d.call_id == "11111111-1111-1111-1111-111111111111"  # request_id
    assert d.commit_sha == "0" * 40


def test_translate_edit_survival_zero_rate_is_not_none() -> None:
    # rate=0 is a present, meaningful value (implicit reject) — must be
    # stored as 0.0, never coerced to None (which means "no survival data").
    payload = _logs_typed(
        **{
            "event.name": "copilot_chat.edit.survival",
            "edit_source": "apply_patch",
            "survival_rate_no_revert": 0,
            "survival_rate_four_gram": 0,
            "time_delay_ms": 5000,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    [d] = _translate(payload)
    assert d.accepted is False
    assert d.edit_retention_score == 0.0
    assert d.observation_delay_ms == 5000


def test_translate_non_survival_events_leave_graded_fields_none() -> None:
    # Events other than copilot_chat.edit.survival never populate the graded
    # fields, even if a same-named attribute were somehow present.
    [d] = _translate(_fixture("copilot", "edit_feedback_reject_agent.json"))
    assert d.edit_retention_score is None
    assert d.observation_delay_ms is None


def test_translate_survival_malformed_four_gram_rate_skipped() -> None:
    # A non-numeric survival_rate_four_gram must degrade both graded fields
    # to None rather than raising or guessing; the flattened accepted
    # boolean (from survival_rate_no_revert) is unaffected.
    payload = _logs_typed(
        **{
            "event.name": "copilot_chat.edit.survival",
            "edit_source": "apply_patch",
            "survival_rate_no_revert": 1,
            "survival_rate_four_gram": "not-a-number",
            "time_delay_ms": 5000,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    [d] = _translate(payload)
    assert d.accepted is True
    assert d.edit_retention_score is None
    assert d.observation_delay_ms is None


def test_translate_survival_hostile_rate_degrades_both_fields() -> None:
    # json.loads accepts NaN/Infinity literals, and [0, 1] is the rate's
    # documented domain: every hostile rate must degrade to (None, None) —
    # never raise out of the translator (one bad record must not sink the
    # batch) and never reach the model/bind as a nonsense preference.
    for rate in [float("nan"), float("inf"), float("-inf"), 1.5, -0.1, 10**400]:
        payload = _logs_typed(
            **{
                "event.name": "copilot_chat.edit.survival",
                "edit_source": "apply_patch",
                "survival_rate_no_revert": 1,
                "survival_rate_four_gram": rate,
                "time_delay_ms": 5000,
                "copilot_chat.file.relative_path": "a.py",
            }
        )
        [d] = _translate(payload)
        assert d.accepted is True
        assert d.edit_retention_score is None
        assert d.observation_delay_ms is None


def test_translate_survival_hostile_window_keeps_rate_drops_window() -> None:
    # A malformed window drops only the window (documented behavior) — and
    # "malformed" includes non-finite floats and ints that would overflow
    # PostgreSQL BIGINT at bind time (a 500 after the response path
    # already committed earlier decisions in the batch).
    for window in [float("nan"), float("inf"), -1, 2**63, 10**25, 10**400]:
        payload = _logs_typed(
            **{
                "event.name": "copilot_chat.edit.survival",
                "edit_source": "apply_patch",
                "survival_rate_no_revert": 1,
                "survival_rate_four_gram": 1,
                "time_delay_ms": window,
                "copilot_chat.file.relative_path": "a.py",
            }
        )
        [d] = _translate(payload)
        assert d.edit_retention_score == 1.0
        assert d.observation_delay_ms is None


def test_translate_ignores_unknown_events() -> None:
    payload = _logs(**{"event.name": "gen_ai.tool.call"})
    assert _translate(payload) == []


def test_translate_tolerates_malformed_structure() -> None:
    # Junk at every level (non-dict entries, missing keys, non-list attributes)
    # must not raise — bad parts are skipped, good decisions still extracted.
    good = _fixture("copilot", "edit_feedback_reject_agent.json")["resourceLogs"][0]
    payload = {
        "resourceLogs": [
            "not-a-dict",
            {"resource": "nope", "scopeLogs": "nope"},
            {
                "scopeLogs": [
                    "junk",
                    {
                        "logRecords": [
                            "junk",
                            {"attributes": "not-a-list"},
                            # unhashable crafted key must not raise TypeError
                            {"attributes": [{"key": ["not", "a", "str"]}]},
                        ]
                    },
                ]
            },
            good,  # one valid record mixed in
        ]
    }
    decisions = _translate(payload)
    assert len(decisions) == 1
    assert decisions[0].file_path == "example.md"


def test_translate_skips_record_without_file_path() -> None:
    # No file path → skipped (junk file_path="" would weaken the dedup key).
    payload = _logs(**{"event.name": "copilot_chat.inline.done", "accepted": True})
    assert _translate(payload) == []


def test_translate_skips_saved_outcome() -> None:
    # "saved" is neither accept nor reject — must not be stored as a reject.
    payload = _logs(
        **{
            "event.name": "copilot_chat.edit.feedback",
            "outcome": "saved",
            "edit_surface": "agent",
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    assert _translate(payload) == []


def test_translate_skips_inline_survival() -> None:
    # Survival is the implicit backstop for agent (apply_patch) edits only;
    # inline_chat survival would double-count with inline.done.
    payload = _logs(
        **{
            "event.name": "copilot_chat.edit.survival",
            "edit_source": "inline_chat",
            "survival_rate_no_revert": "1",
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    assert _translate(payload) == []


def test_translate_inline_done_non_bool_accepted_skipped() -> None:
    # A stringy "false" must not be coerced to True — require a real bool.
    payload = _logs(
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": "false",
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    assert _translate(payload) == []


def test_translate_survival_non_numeric_rate_skipped() -> None:
    # A non-numeric survival rate must be skipped, not raise TypeError.
    payload = _logs(
        **{
            "event.name": "copilot_chat.edit.survival",
            "edit_source": "apply_patch",
            "survival_rate_no_revert": "not-a-number",
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    assert _translate(payload) == []


def test_translate_missing_time_skipped() -> None:
    # occurred_at is required and maps from timeUnixNano only — a record with
    # no event time is skipped, never backfilled from ingest time.
    payload = _logs(
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    del payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["timeUnixNano"]
    assert _translate(payload) == []


def test_translate_missing_session_skipped() -> None:
    # Placeholder session ids are banned (ADR 0002): no session.id → skipped,
    # not stored as "unknown".
    payload = _logs(
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    payload["resourceLogs"][0]["resource"]["attributes"] = []
    assert _translate(payload) == []


def test_translate_zero_time_skipped() -> None:
    # timeUnixNano="0" is proto3 "unset" — must be skipped, never stored as
    # the 1970 epoch (occurred_at is part of the dedup key).
    payload = _logs(
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["timeUnixNano"] = "0"
    assert _translate(payload) == []
    # bool is an int subclass: a crafted `true` must not become epoch+1ns.
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["timeUnixNano"] = True
    assert _translate(payload) == []


def test_translate_overflow_time_does_not_sink_batch() -> None:
    # A crafted out-of-range timeUnixNano raises OverflowError inside
    # fromtimestamp — that record is skipped; the rest of the batch survives.
    bad = _logs(
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    bad_resource = bad["resourceLogs"][0]
    bad_resource["scopeLogs"][0]["logRecords"][0]["timeUnixNano"] = "9" * 30
    good = _fixture("copilot", "edit_feedback_reject_agent.json")["resourceLogs"][0]
    decisions = _translate({"resourceLogs": [bad_resource, good]})
    assert len(decisions) == 1
    assert decisions[0].file_path == "example.md"


def test_translate_infinite_time_does_not_sink_batch() -> None:
    # json.loads decodes 1e999 to float('inf'); int(float('inf')) raises
    # OverflowError in _occurred_at's int(...) coercion. That must skip the
    # record, not escape and 500 the whole batch.
    bad = _logs(
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    bad["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["timeUnixNano"] = float(
        "inf"
    )
    good = _fixture("copilot", "edit_feedback_reject_agent.json")["resourceLogs"][0]
    decisions = _translate({"resourceLogs": [bad["resourceLogs"][0], good]})
    assert len(decisions) == 1
    assert decisions[0].file_path == "example.md"


def test_translate_out_of_range_intvalue_does_not_sink_batch() -> None:
    # json.loads decodes 1e999 to float('inf'); _scalar's int(float('inf'))
    # raises OverflowError, which must degrade the attribute, not escape and
    # 500 the whole batch.
    payload = _logs(
        resource={"session.id": "sess-1"},
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        },
    )
    record = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    record["attributes"].append({"key": "junk", "value": {"intValue": float("inf")}})
    [d] = _translate(payload)
    assert d.accepted is True


def test_translate_non_string_user_id_degrades_to_absent() -> None:
    # user.id as intValue (junk type) must degrade to None, not drop the
    # decision via a ValidationError or invent a shared identity.
    payload = _logs(
        resource={"session.id": "sess-1"},
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        },
    )
    payload["resourceLogs"][0]["resource"]["attributes"].append(
        {"key": "user.id", "value": {"intValue": "12345"}}
    )
    [d] = _translate(payload)
    assert d.user_id is None
    assert d.accepted is True


def test_whitespace_user_id_degrades_to_absent() -> None:
    # A whitespace-only user.id must degrade to None (the field is optional),
    # never reach NonEmptyId and sink the whole decision record.
    payload = _logs(
        resource={"session.id": "sess-1", "user.id": "   "},
        **{
            "event.name": "copilot_chat.inline.done",
            "accepted": True,
            "copilot_chat.file.relative_path": "a.py",
        },
    )
    [d] = _translate(payload)
    assert d.user_id is None
    assert d.accepted is True


def test_cc_accept_config_auto_applied() -> None:
    # allowedTools/acceptEdits auto-apply: accepted but NOT an explicit human
    # decision. file_path joined from tool_result via tool_use_id.
    [d] = _translate(_fixture("claude_code", "tool_decision_accept_config.json"))
    assert d.agent_harness is AgentHarness.CLAUDE_CODE
    assert d.interaction_mode is InteractionMode.AGENT
    assert d.org_id == ORG
    assert d.accepted is True
    assert d.explicit is False  # source=config
    assert d.file_path == "/home/dev/project/hello.txt"
    assert d.session_id == "11111111-1111-1111-1111-111111111111"
    assert d.user_id == "spike-dev"  # resource user.id beats the install hash
    assert d.call_id == "toolu_0000000000000001"
    assert d.commit_sha is None
    assert d.occurred_at.year >= 2026
    assert d.raw["decision"] is not None and d.raw["result"] is not None


@pytest.mark.parametrize(
    "fixture_name",
    ["tool_decision_acceptedits_edit.json", "tool_decision_reject_user.json"],
)
def test_cc_raw_removes_account_identity_without_changing_evidence(
    fixture_name: str,
) -> None:
    from copy import deepcopy

    # The wire captures have no account identity. Add synthetic attributes in
    # memory to cover logged-in clients without rewriting the frozen fixtures.
    payload = _fixture("claude_code", fixture_name)
    records = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    for record in records:
        record["attributes"].extend([None, {"key": [], "value": {}}])
    expected = _fact_values(_translate(payload))
    for record in records:
        record["attributes"].extend(
            [
                {"key": "user.email", "value": {"stringValue": "account@example.test"}},
                {"key": "user.account_id", "value": {"stringValue": "account-123"}},
                {
                    "key": "user.account_uuid",
                    "value": {"stringValue": "22222222-2222-4222-8222-222222222222"},
                },
                # Remove every occurrence, even when its value is malformed.
                {"key": "user.email", "value": ["duplicate@example.test"]},
            ]
        )
    before = deepcopy(payload)

    [decision] = _translate(payload)

    assert "account@example.test" not in decision.model_dump_json()
    assert "account-123" not in decision.model_dump_json()
    assert "22222222-2222-4222-8222-222222222222" not in decision.model_dump_json()
    assert "duplicate@example.test" not in decision.model_dump_json()
    assert _fact_values([decision]) == expected
    assert decision.user_id == "spike-dev"
    assert payload == before


def test_cc_whitespace_user_id_degrades_to_absent() -> None:
    # Both user.id sources whitespace-only: the decision survives with an
    # absent user_id, never dropped by NonEmptyId stripping to "".
    payload = _fixture("claude_code", "tool_decision_accept_config.json")
    for attr in payload["resourceLogs"][0]["resource"]["attributes"]:
        if attr["key"] == "user.id":
            attr["value"]["stringValue"] = "   "
    for record in payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]:
        for attr in record["attributes"]:
            if attr["key"] == "user.id":
                attr["value"]["stringValue"] = "   "
    [d] = _translate(payload)
    assert d.accepted is True
    assert d.user_id is None


def test_cc_accept_user_explicit() -> None:
    [d] = _translate(_fixture("claude_code", "tool_decision_accept_user.json"))
    assert d.accepted is True
    assert d.explicit is True  # source=user_temporary
    assert d.file_path == "/home/dev/project/approved.txt"


def test_cc_reject_has_no_file_path() -> None:
    # A rejected tool call emits NO tool_result (wire-verified), so the reject
    # is stored call-level with file_path="" — never dropped, never fanned out.
    [d] = _translate(_fixture("claude_code", "tool_decision_reject_user.json"))
    assert d.accepted is False
    assert d.explicit is True  # source=user_reject
    assert d.file_path == ""
    assert d.call_id == "toolu_0000000000000001"  # keeps the dedup key precise
    assert d.raw["result"] is None


def test_cc_unknown_source_is_implicit_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A source outside both vocabularies (auto mode may add one) stays
    # fail-safe implicit — never a fabricated human gesture — but leaves a
    # trail so the new wire value is noticed, not silently absorbed.
    payload = _fixture("claude_code", "tool_decision_accept_config.json")
    for record in payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]:
        if record["body"]["stringValue"] == "claude_code.tool_decision":
            for attr in record["attributes"]:
                if attr["key"] == "source":
                    attr["value"] = {"stringValue": "auto"}
    with caplog.at_level(logging.WARNING):
        [d] = _translate(payload)
    assert d.accepted is True
    assert d.explicit is False
    [warning] = [r for r in caplog.records if r.message == "otlp_record_unknown_source"]
    assert warning.decision_source == "auto"


def test_cc_known_sources_do_not_log_unknown_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        for name in (
            "tool_decision_accept_config.json",
            "tool_decision_accept_user.json",
            "tool_decision_reject_user.json",
        ):
            _translate(_fixture("claude_code", name))
    assert not [r for r in caplog.records if r.message == "otlp_record_unknown_source"]


def test_cc_unknown_decision_is_skipped_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An unrecognized decision verdict (auto mode may introduce one)
    # cannot map to the accepted bool — the record is skipped, never guessed —
    # but leaves a trail so the new wire value is noticed, not silently lost.
    payload = _fixture("claude_code", "tool_decision_accept_config.json")
    for record in payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]:
        if record["body"]["stringValue"] == "claude_code.tool_decision":
            for attr in record["attributes"]:
                if attr["key"] == "decision":
                    attr["value"] = {"stringValue": "ask"}
    with caplog.at_level(logging.WARNING):
        assert _translate(payload) == []
    [warning] = [
        r for r in caplog.records if r.message == "otlp_record_unknown_decision"
    ]
    assert warning.decision == "ask"


def test_cc_edit_tool_filter() -> None:
    # Fixture carries a Read tool_result (orphan) plus an Edit decision+result:
    # only the Edit becomes a decision; Read never does.
    [d] = _translate(_fixture("claude_code", "tool_decision_acceptedits_edit.json"))
    assert d.raw["decision"] is not None
    assert d.file_path == "/home/dev/project/target.txt"
    assert d.accepted is True
    assert d.explicit is False  # acceptEdits auto-apply → source=config


def test_cc_truncated_tool_input_still_yields_path() -> None:
    # OTEL_LOG_TOOL_DETAILS truncates long values in-place ("…[N chars]") but
    # the serialized tool_input stays valid JSON and file_path survives.
    [d] = _translate(_fixture("claude_code", "tool_result_truncated_input.json"))
    assert d.file_path == "/home/dev/project/big.txt"
    assert d.accepted is True


def test_cc_decision_without_in_batch_result() -> None:
    # Decision and result can straddle an export batch (wire-verified): the
    # accept is still stored, with file_path degraded to "" — never guessed.
    payload = _fixture("claude_code", "tool_decision_accept_config.json")
    records = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"] = [
        r for r in records if r["body"]["stringValue"] != "claude_code.tool_result"
    ]
    [d] = _translate(payload)
    assert d.accepted is True
    assert d.file_path == ""


def test_cc_missing_session_skipped() -> None:
    # session.id is record-scope on this wire; with it stripped (and none on
    # the resource) the decision is a capture bug — skipped, no placeholder.
    payload = _fixture("claude_code", "tool_decision_reject_user.json")
    record = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    record["attributes"] = [a for a in record["attributes"] if a["key"] != "session.id"]
    assert _translate(payload) == []


def test_cc_missing_time_skipped() -> None:
    payload = _fixture("claude_code", "tool_decision_reject_user.json")
    del payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["timeUnixNano"]
    assert _translate(payload) == []


def test_cc_ignores_bare_tool_decision_event_name() -> None:
    # The namespaced discriminator is the record BODY; a record with only the
    # bare event.name attribute (a future non-Claude agent) must not match.
    payload = _fixture("claude_code", "tool_decision_reject_user.json")
    record = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    record["body"] = {"stringValue": "codex.tool_decision"}
    assert _translate(payload) == []


# A V4A apply_patch diff touching two files (the format Codex puts in
# tool_result.arguments; verified single-file against the real capture).
_V4A_TWO_FILES = (
    "*** Begin Patch\n"
    "*** Update File: calc.py\n"
    "@@\n def add(a, b):\n     return a + b\n"
    "+\n+def multiply(a, b):\n+    return a * b\n"
    "*** Add File: util.py\n+def noop():\n+    return None\n"
    "*** End Patch\n"
)


def test_cx_accept_real_capture() -> None:
    # Sanitized live capture (Codex 0.142.5, full-auto): apply_patch auto-approved
    # by policy → accepted, but NOT an explicit human review (source=Config).
    [d] = _translate(_fixture("codex", "accept_apply_patch.json"))
    assert d.agent_harness is AgentHarness.CODEX
    assert d.interaction_mode is InteractionMode.AGENT
    assert d.accepted is True
    assert d.explicit is False  # source=Config (capitalized on the wire)
    assert d.file_path == "calc.py"
    assert d.session_id == "01900000-0000-7000-8000-000000000001"  # conversation.id
    assert d.user_id == "developer-1"  # resource user.id (OTEL_RESOURCE_ATTRIBUTES)
    assert d.org_id == ORG  # the parameter, NOT the resource org.id attribute
    assert d.call_id is not None and d.call_id.startswith("call_")
    assert d.commit_sha is None
    # timeUnixNano is "0" on the wire; occurred_at must come from
    # observedTimeUnixNano, NOT collapse to the 1970 epoch.
    assert d.occurred_at.year >= 2026


def test_cx_whitespace_user_id_degrades_to_absent() -> None:
    payload = _fixture("codex", "accept_apply_patch.json")
    for attr in payload["resourceLogs"][0]["resource"]["attributes"]:
        if attr["key"] == "user.id":
            attr["value"]["stringValue"] = "   "
    [d] = _translate(payload)
    assert d.accepted is True
    assert d.user_id is None


def test_cx_raw_does_not_persist_developer_pii() -> None:
    # Codex privacy boundary: user.email / user.account_id are
    # not stored. The fixture carries both on every record; the serialized
    # decision (raw included) must contain neither.
    [d] = _translate(_fixture("codex", "accept_apply_patch.json"))
    dumped = d.model_dump_json()
    assert "dev@example.com" not in dumped
    assert "user.email" not in dumped
    assert "user.account_id" not in dumped
    # ...while the useful audit fields survive in raw.
    assert d.raw["decision"]["tool_name"] == "apply_patch"


def test_cx_explicit_when_source_user() -> None:
    # Sanitized live capture: a prompt-reviewed approval (developer was shown the
    # diff and approved it) arrives as decision=approved, source=User → explicit
    # human accept. (Wire-capitalized "User"; the translator compares case-folded.)
    [d] = _translate(_fixture("codex", "accept_user_explicit.json"))
    assert d.agent_harness is AgentHarness.CODEX
    assert d.accepted is True
    assert d.explicit is True  # source=User, unlike the source=Config auto-apply
    assert d.file_path == "calc.py"


def test_cx_unknown_decision_is_skipped_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A verdict outside the closed accept/reject vocabulary (upstream
    # ReviewDecision has non-terminal variants like "timed_out" that reach the
    # wire in auto-review mode) cannot map to the accepted bool — the
    # record is skipped, never guessed — but leaves a trail instead of
    # vanishing silently.
    payload = _fixture("codex", "accept_apply_patch.json")
    for record in payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]:
        attrs = record["attributes"]
        name = next(
            a["value"]["stringValue"] for a in attrs if a["key"] == "event.name"
        )
        if name != "codex.tool_decision":
            continue
        for attr in attrs:
            if attr["key"] == "decision":
                attr["value"] = {"stringValue": "timed_out"}
    with caplog.at_level(logging.WARNING):
        assert _translate(payload) == []
    [warning] = [
        r for r in caplog.records if r.message == "otlp_record_unknown_decision"
    ]
    assert warning.decision == "timed_out"


def test_cx_one_decision_per_patched_file() -> None:
    # One apply_patch touching N files → N decisions, one per file.
    batch = _cx_batch(
        _cx_record(
            **{
                "event.name": "codex.tool_decision",
                "tool_name": "apply_patch",
                "call_id": "call_multi",
                "decision": "approved",
                "source": "Config",
            }
        ),
        _cx_record(
            **{
                "event.name": "codex.tool_result",
                "tool_name": "apply_patch",
                "call_id": "call_multi",
                "arguments": _V4A_TWO_FILES,
            }
        ),
    )
    decisions = _translate(batch)
    assert {d.file_path for d in decisions} == {"calc.py", "util.py"}
    assert all(d.accepted and d.call_id == "call_multi" for d in decisions)


def test_cx_shell_wrapped_apply_patch_is_an_edit_decision() -> None:
    # Some OpenAI-compatible providers expose apply_patch through exec_command.
    # Codex still emits its native decision/result pair with the patch in the
    # result arguments. Preserve the edit decision and its call-id join.
    command = (
        "apply_patch <<'PATCH'\n"
        "*** Begin Patch\n"
        "*** Update File: calc.py\n"
        "@@\n"
        "-    return a - b\n"
        "+    return a + b\n"
        "*** End Patch\n"
        "PATCH"
    )
    batch = _cx_batch(
        _cx_record(
            **{
                "event.name": "codex.tool_decision",
                "tool_name": "exec_command",
                "call_id": "call_shell_patch",
                "decision": "approved",
                "source": "User",
            }
        ),
        _cx_record(
            **{
                "event.name": "codex.tool_result",
                "tool_name": "exec_command",
                "call_id": "call_shell_patch",
                "arguments": json.dumps({"cmd": command}),
            }
        ),
    )

    [decision] = _translate(batch)
    assert decision.accepted is True
    assert decision.explicit is True
    assert decision.file_path == "calc.py"
    assert decision.call_id == "call_shell_patch"


def test_cx_v4a_context_line_is_not_a_file_marker() -> None:
    # V4A body lines are prefixed (space for context, +/- for edits); a
    # context line quoting a marker must not fabricate a phantom file
    # decision — markers only count at column 0.
    diff = (
        "*** Begin Patch\n"
        "*** Update File: calc.py\n"
        "@@\n"
        " *** Update File: phantom.py\n"  # context line inside the patched file
        "+real added line\n"
        "*** End Patch\n"
    )
    batch = _cx_batch(
        _cx_record(
            **{
                "event.name": "codex.tool_decision",
                "tool_name": "apply_patch",
                "call_id": "call_ctx",
                "decision": "approved",
                "source": "Config",
            }
        ),
        _cx_record(
            **{
                "event.name": "codex.tool_result",
                "tool_name": "apply_patch",
                "call_id": "call_ctx",
                "arguments": diff,
            }
        ),
    )
    decisions = _translate(batch)
    assert {d.file_path for d in decisions} == {"calc.py"}


def test_cx_reject_degrades_to_empty_path() -> None:
    # The supported interactive patch-approval UI
    # has no plain deny (its only reject option interrupts the turn), so an
    # interactive reject emits NO tool_decision — this branch does not fire for
    # interactive use. The denied/abort emit path exists upstream (permission-
    # request hooks / policy / automated reviewer resolve to
    # ReviewDecision::Denied|Abort, lowercased on the wire), so the branch is
    # kept: a denied decision with no diff is stored call-level with
    # file_path="" (not dropped) — the reject convention shared with Claude
    # Code. The payload here is synthetic because the interactive wire never
    # produces one.
    batch = _cx_batch(
        _cx_record(
            **{
                "event.name": "codex.tool_decision",
                "tool_name": "apply_patch",
                "call_id": "call_deny",
                "decision": "denied",
                "source": "User",
                "conversation.id": "conv-2",
            }
        )
    )
    [d] = _translate(batch)
    assert d.accepted is False
    assert d.explicit is True  # source=User
    assert d.file_path == ""
    assert d.call_id == "call_deny"  # keeps the dedup key precise
    assert d.session_id == "conv-2"
    # _cx_batch's resource carries org.id="resource-org": tenancy must be the
    # parameter, never the payload attribute (the real-capture fixture can't
    # prove this — its org.id happens to equal ORG).
    assert d.org_id == ORG


def test_cx_ignores_non_patch_tools() -> None:
    # exec_command (a shell read Codex auto-approves) is not an edit — no decision.
    batch = _cx_batch(
        _cx_record(
            **{
                "event.name": "codex.tool_decision",
                "tool_name": "exec_command",
                "call_id": "call_read",
                "decision": "approved",
                "source": "Config",
            }
        ),
        _cx_record(
            **{
                "event.name": "codex.tool_result",
                "tool_name": "exec_command",
                "call_id": "call_read",
                "arguments": '{"cmd":"sed -n 1,120p calc.py"}',
            }
        ),
    )
    assert _translate(batch) == []


def test_cx_decision_without_in_batch_result() -> None:
    # If a decision's result lands in another export batch, the accept is still
    # stored with file_path degraded to "" (mirrors the Claude Code path).
    batch = _cx_batch(
        _cx_record(
            **{
                "event.name": "codex.tool_decision",
                "tool_name": "apply_patch",
                "call_id": "call_lonely",
                "decision": "approved",
                "source": "Config",
            }
        )
    )
    [d] = _translate(batch)
    assert d.accepted is True
    assert d.file_path == ""


def test_cx_zero_time_without_observed_skipped() -> None:
    # timeUnixNano="0" with no observedTimeUnixNano fallback: no real event
    # time exists — the record is skipped, never stamped with ingest time or
    # the 1970 epoch.
    record = _cx_record(
        **{
            "event.name": "codex.tool_decision",
            "tool_name": "apply_patch",
            "call_id": "call_no_time",
            "decision": "approved",
            "source": "Config",
        }
    )
    del record["observedTimeUnixNano"]
    assert _translate(_cx_batch(record)) == []
    # Same when the fallback itself is "0": still no real event time.
    record["observedTimeUnixNano"] = "0"
    assert _translate(_cx_batch(record)) == []


def test_cx_missing_conversation_id_skipped() -> None:
    # No conversation.id on record or resource → no real session id → skipped
    # (ADR 0002), not stored under a placeholder.
    record = _cx_record(
        **{
            "event.name": "codex.tool_decision",
            "tool_name": "apply_patch",
            "call_id": "call_no_conv",
            "decision": "approved",
            "source": "Config",
        }
    )
    record["attributes"] = [
        a for a in record["attributes"] if a["key"] != "conversation.id"
    ]
    assert _translate(_cx_batch(record)) == []


def test_store_roundtrip_and_redelivery_collapse(postgres_store) -> None:
    # A translated decision persists; re-translating the same batch (an
    # at-least-once redelivery) collapses on uq_decisions_natural — the whole
    # point of mapping occurred_at from the record, not ingest time.
    store = postgres_store
    [first] = _translate(_fixture("claude_code", "tool_decision_accept_user.json"))
    [redelivered] = _translate(
        _fixture("claude_code", "tool_decision_accept_user.json")
    )
    assert store.store_decision(first) is True
    assert store.store_decision(redelivered) is False
    [read] = store.read_decisions(ORG)
    assert read.file_path == first.file_path
    assert read.occurred_at == first.occurred_at
    assert read.session_id == first.session_id


def test_store_empty_path_reject_collapses_via_call_id(postgres_store) -> None:
    # The call-level reject (file_path="") still dedups: call_id
    # (= tool_use_id) is in the natural key.
    store = postgres_store
    [first] = _translate(_fixture("claude_code", "tool_decision_reject_user.json"))
    [redelivered] = _translate(
        _fixture("claude_code", "tool_decision_reject_user.json")
    )
    assert store.store_decision(first) is True
    assert store.store_decision(redelivered) is False


def test_whitespace_request_id_degrades_to_keyless_decision() -> None:
    payload = _logs_typed(
        **{
            "event.name": "copilot_chat.edit.feedback",
            "outcome": "accepted",
            "edit_surface": "agent",
            "request_id": "   ",
            "copilot_chat.file.relative_path": "a.py",
        }
    )
    [d] = _translate(payload)
    assert d.accepted is True
    assert d.call_id is None


def test_first_party_sediment_otlp_records_stay_untranslated() -> None:
    records = [
        {
            "body": {"stringValue": body},
            "timeUnixNano": "1783542925478460000",
            "attributes": _otlp_attrs(
                {
                    "agent": "pi",
                    "session.id": "sess-1",
                    "tool_use_id": "call-1",
                    "decision": "accept",
                    "explicit": False,
                    "file_path": "/repo/a.py",
                    "applied_text": "x = 1",
                    "observed_file_text": "x = 1",
                    "proposed": "x = 2",
                    "tool_name": "Edit",
                    "rejected_call_id": "call-1",
                    "accepted_call_id": "call-2",
                }
            ),
        }
        for body in (
            "sediment.tool_decision",
            "sediment.edit_observation",
            "sediment.rejected_edit",
            "sediment.retry_linkage",
        )
    ]
    result = _capture({"resourceLogs": [{"scopeLogs": [{"logRecords": records}]}]})
    assert result.decisions == []
    assert (
        result.records_received,
        result.records_translated,
        result.records_untranslated,
        result.records_malformed,
    ) == (4, 0, 4, 0)


def _cx_shell_patch_command(diff: str = _V4A_TWO_FILES) -> str:
    return f"apply_patch <<'PATCH'\n{diff}PATCH"


def _cx_shell_decision(
    *,
    session_id: str = "conv-1",
    call_id: str = "call_shell_1",
    decision: str = "approved",
    source: str = "User",
    observed_ns: str = "1783542925478460000",
    extra: dict[str, object] | None = None,
) -> dict[str, Any]:
    attrs: dict[str, object] = {
        "event.name": "codex.tool_decision",
        "tool_name": "exec_command",
        "conversation.id": session_id,
        "call_id": call_id,
        "decision": decision,
        "source": source,
        "user.email": "dev@example.com",
        "user.account_id": "acct-secret",
    }
    if extra:
        attrs.update(extra)
    record = _cx_record(**attrs)
    record["observedTimeUnixNano"] = observed_ns
    return record


def _cx_shell_result(
    command: str,
    *,
    session_id: str = "conv-1",
    call_id: str = "call_shell_1",
    observed_ns: str = "1783542930999000000",
) -> dict[str, Any]:
    record = _cx_record(
        **{
            "event.name": "codex.tool_result",
            "tool_name": "exec_command",
            "conversation.id": session_id,
            "call_id": call_id,
            "arguments": json.dumps({"cmd": command}),
            "user.email": "dev@example.com",
            "user.account_id": "acct-secret",
        }
    )
    record["observedTimeUnixNano"] = observed_ns
    return record


@pytest.mark.parametrize("decision_first", [True, False])
@pytest.mark.parametrize(
    ("verdict", "source", "expected_accepted", "expected_explicit"),
    [
        ("approved", "User", True, True),
        ("approved_for_session", "Config", True, False),
        ("denied", "User", False, True),
        ("abort", "Config", False, False),
    ],
)
def test_cx_shell_patch_correlates_across_batches_in_either_order(
    decision_first: bool,
    verdict: str,
    source: str,
    expected_accepted: bool,
    expected_explicit: bool,
) -> None:
    from sediment_capture import CodexShellPatchCorrelator, parse_otlp_logs

    decision_rec = _cx_shell_decision(
        decision=verdict, source=source, observed_ns="1783542925478460000"
    )
    result_rec = _cx_shell_result(
        _cx_shell_patch_command(), observed_ns="1783542935999000000"
    )
    single_batch = parse_otlp_logs(
        _cx_batch(decision_rec, result_rec), org_id=ORG
    ).decisions

    correlator = CodexShellPatchCorrelator()
    first_payload = _cx_batch(decision_rec if decision_first else result_rec)
    second_payload = _cx_batch(result_rec if decision_first else decision_rec)

    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        first = parse_otlp_logs(
            first_payload, org_id=ORG, codex_shell_patch_batch=batch
        )
    assert first.decisions == []
    assert (
        first.records_received,
        first.records_translated,
        first.records_untranslated,
    ) == (1, 0, 1)
    assert len(correlator) == 1

    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        second = parse_otlp_logs(
            second_payload, org_id=ORG, codex_shell_patch_batch=batch
        )
    assert len(correlator) == 0
    assert (
        second.records_received,
        second.records_translated,
        second.records_untranslated,
    ) == (1, 1, 0)
    assert _fact_values(second.decisions) == _fact_values(single_batch)
    assert [d.file_path for d in second.decisions] == ["calc.py", "util.py"]
    assert all(d.accepted is expected_accepted for d in second.decisions)
    assert all(d.explicit is expected_explicit for d in second.decisions)
    assert all(d.occurred_at == single_batch[0].occurred_at for d in second.decisions)
    for d in second.decisions:
        dumped = d.model_dump_json()
        assert "dev@example.com" not in dumped
        assert "acct-secret" not in dumped


def test_cx_shell_patch_isolates_sessions_and_credentials() -> None:
    from sediment_capture import CodexShellPatchCorrelator, parse_otlp_logs

    # In-batch Session isolation: different conversation.id must not pair.
    in_batch = _translate(
        _cx_batch(
            _cx_shell_decision(session_id="conv-a", call_id="shared-call"),
            _cx_shell_result(
                _cx_shell_patch_command(), session_id="conv-b", call_id="shared-call"
            ),
        )
    )
    assert in_batch == []

    # Cross-batch Session isolation.
    correlator = CodexShellPatchCorrelator()
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        assert (
            parse_otlp_logs(
                _cx_batch(
                    _cx_shell_decision(session_id="conv-a", call_id="shared-call")
                ),
                org_id=ORG,
                codex_shell_patch_batch=batch,
            ).decisions
            == []
        )
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        assert (
            parse_otlp_logs(
                _cx_batch(
                    _cx_shell_result(
                        _cx_shell_patch_command(),
                        session_id="conv-b",
                        call_id="shared-call",
                    )
                ),
                org_id=ORG,
                codex_shell_patch_batch=batch,
            ).decisions
            == []
        )

    # Cross-batch credential isolation: different client_id or authority must not pair.
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-b")) as batch:
        assert (
            parse_otlp_logs(
                _cx_batch(
                    _cx_shell_result(
                        _cx_shell_patch_command(),
                        session_id="conv-a",
                        call_id="shared-call",
                    )
                ),
                org_id=ORG,
                codex_shell_patch_batch=batch,
            ).decisions
            == []
        )
    with correlator.batch(org_id=ORG, credential=("operator", "operator")) as batch:
        assert (
            parse_otlp_logs(
                _cx_batch(
                    _cx_shell_result(
                        _cx_shell_patch_command(),
                        session_id="conv-a",
                        call_id="shared-call",
                    )
                ),
                org_id=ORG,
                codex_shell_patch_batch=batch,
            ).decisions
            == []
        )


@pytest.mark.parametrize(
    "command",
    [
        "sed -n 1,120p calc.py",
        "echo apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: a.py\n*** End Patch\nPATCH",
        "apply_patch <<'PATCH' && ls\n*** Begin Patch\n*** Update File: a.py\n*** End Patch\nPATCH",
        "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: a.py\n*** End Patch\nPATCH\necho done",
        "apply_patch <<'EOF'\nnot a v4a patch\nEOF",
    ],
)
def test_cx_shell_non_edit_commands_kept_out_and_evict_pending_decision(
    command: str,
) -> None:
    from sediment_capture import CodexShellPatchCorrelator, parse_otlp_logs

    # Single-batch rejects non-edit commands.
    assert (
        _translate(
            _cx_batch(
                _cx_shell_decision(call_id="call_non_edit"),
                _cx_shell_result(command, call_id="call_non_edit"),
            )
        )
        == []
    )

    # Split decision -> non-edit result evicts the pending decision immediately.
    correlator = CodexShellPatchCorrelator()
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        parse_otlp_logs(
            _cx_batch(_cx_shell_decision(call_id="call_non_edit")),
            org_id=ORG,
            codex_shell_patch_batch=batch,
        )
    assert len(correlator) == 1
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        res = parse_otlp_logs(
            _cx_batch(_cx_shell_result(command, call_id="call_non_edit")),
            org_id=ORG,
            codex_shell_patch_batch=batch,
        )
    assert res.decisions == []
    assert len(correlator) == 0


def test_cx_shell_patch_correlator_ttl_capacity_and_rollback() -> None:
    from sediment_capture import CodexShellPatchCorrelator, parse_otlp_logs

    now = [100.0]
    correlator = CodexShellPatchCorrelator(
        ttl_seconds=60.0, max_entries=2, clock=lambda: now[0]
    )

    # TTL expiration prevents stale pairing.
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        parse_otlp_logs(
            _cx_batch(_cx_shell_decision(call_id="expired")),
            org_id=ORG,
            codex_shell_patch_batch=batch,
        )
    now[0] = 161.0
    assert len(correlator) == 0
    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        res = parse_otlp_logs(
            _cx_batch(_cx_shell_result(_cx_shell_patch_command(), call_id="expired")),
            org_id=ORG,
            codex_shell_patch_batch=batch,
        )
    assert res.decisions == []

    # Capacity cap evicts oldest entry.
    now[0] = 300.0
    for cid in ("c1", "c2", "c3"):
        with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
            parse_otlp_logs(
                _cx_batch(_cx_shell_decision(call_id=cid)),
                org_id=ORG,
                codex_shell_patch_batch=batch,
            )
    assert len(correlator) == 2

    # Rollback on storage error restores consumed decision so retry succeeds.
    with pytest.raises(RuntimeError, match="storage down"):
        with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
            res = parse_otlp_logs(
                _cx_batch(_cx_shell_result(_cx_shell_patch_command(), call_id="c3")),
                org_id=ORG,
                codex_shell_patch_batch=batch,
            )
            assert len(res.decisions) == 2
            raise RuntimeError("storage down")

    with correlator.batch(org_id=ORG, credential=("ingest", "dev-a")) as batch:
        retried = parse_otlp_logs(
            _cx_batch(_cx_shell_result(_cx_shell_patch_command(), call_id="c3")),
            org_id=ORG,
            codex_shell_patch_batch=batch,
        )
    assert [d.file_path for d in retried.decisions] == ["calc.py", "util.py"]
