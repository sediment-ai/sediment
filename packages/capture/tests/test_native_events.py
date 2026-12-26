# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail-soft optional fields on native events keep the Fact."""

from __future__ import annotations

import pytest
from sediment_capture import validate_native_events

ORG = "acme"
OCCURRED = "2026-07-08T21:55:25+00:00"


def _decision(**overrides: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "developer_decision",
        "session_id": "sess",
        "agent_harness": "pi",
        "file_path": "a.py",
        "verdict_kind": "implicit_apply",
        "occurred_at": OCCURRED,
        "call_ref_kind": "tool_call",
        "call_ref_id": "call-1",
    }
    event.update(overrides)
    return event


def _observation(**overrides: object) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": "edit_observation",
        "session_id": "sess",
        "agent_harness": "claude-code",
        "file_path": "a.py",
        "call_ref_kind": "tool_call",
        "call_ref_id": "call-1",
        "operation": "replace",
        "applied_text": "x = 1",
        "observed_file_text": "x = 1",
        "occurred_at": OCCURRED,
    }
    event.update(overrides)
    return event


def test_blank_or_non_string_user_id_is_absent() -> None:
    result = validate_native_events(
        [
            _decision(user_id="   "),
            _decision(call_ref_kind="tool_call", call_ref_id="call-2", user_id=1),
        ],
        org_id=ORG,
    )
    assert not result.skips
    assert [decision.user_id for decision in result.decisions] == [None, None]


def test_padded_user_id_strips_to_the_identity() -> None:
    result = validate_native_events([_decision(user_id="  bob  ")], org_id=ORG)
    assert result.decisions[0].user_id == "bob"


def test_junk_counts_do_not_drop_the_text_pair() -> None:
    result = validate_native_events(
        [
            _observation(
                external_lines_added=True,
                external_lines_removed=-1,
            )
        ],
        org_id=ORG,
    )
    assert not result.skips
    observation = result.edit_observations[0]
    assert observation.applied_text == "x = 1"
    assert observation.external_lines_added is None
    assert observation.external_lines_removed is None
    assert observation.edit_part_index is None


@pytest.mark.parametrize("bad_index", ["0", -1, True])
def test_invalid_edit_part_index_is_skipped(bad_index: object) -> None:
    result = validate_native_events(
        [_observation(edit_part_index=bad_index)],
        org_id=ORG,
    )
    assert result.edit_observations == []
    assert result.skips["invalid_event"] == 1


def test_zero_count_is_kept() -> None:
    result = validate_native_events(
        [_observation(external_lines_added=0, external_lines_removed=0)],
        org_id=ORG,
    )
    observation = result.edit_observations[0]
    assert observation.external_lines_added == 0
    assert observation.external_lines_removed == 0
