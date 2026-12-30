# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for standalone survival scoring helpers."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import math
from pathlib import Path
from typing import Any

import pytest

from sediment_core import EditObservation
from sediment_capture import parse_otlp_logs
from sediment_derive.survival_scoring import (
    four_gram_containment,
    four_gram_survival,
    score_edit,
)


FIXTURES = Path(__file__).parents[2] / "capture" / "tests" / "fixtures" / "otlp"


def _fixture(agent: str, name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / agent / name).read_text())


def test_four_gram_identical_is_one() -> None:
    text = "def add(a, b):\n    return a + b\n"
    assert four_gram_survival(text, text) == 1.0


def test_four_gram_disjoint_is_zero() -> None:
    assert four_gram_survival("abcdef", "UVWXYZ") == 0.0


def test_four_gram_matches_copilot_helper_case() -> None:
    # Copilot's own EditSurvivalTracker test has "'hello'" -> "'Hello'"
    # scoring 0.5. This pins the raw character 4-gram multiset formula.
    # four_gram_survival is symmetric and deliberately not used for
    # Edit-shaped (snippet-vs-whole-file) pairs -- this test is scoped to
    # Copilot fidelity only, not a claim it's the right scorer for
    # EditObservation.
    assert four_gram_survival("'hello'", "'Hello'") == 0.5


def test_four_gram_matches_copilot_fixture_consumed_value() -> None:
    # The local Copilot OTLP fixture does not include original/final text, only
    # Copilot's already-computed survival_rate_four_gram=1. Match that
    # consumed value with an equivalent unchanged edit pair.
    capture = parse_otlp_logs(
        _fixture("copilot", "edit_survival.json"), org_id="acme-corp", client_id="dev"
    )
    [observation] = [
        item
        for item in capture.vendor_retention_observations
        if item.metric_kind == "four_gram_symmetric"
    ]
    original = "return render_report(rows)\n"
    assert observation.score == 1.0
    assert four_gram_survival(original, original) == observation.score


def test_empty_strings_are_full_survival() -> None:
    assert four_gram_survival("", "") == 1.0
    assert four_gram_containment("", "") == 1.0


def test_four_gram_survival_partial_score_stays_in_range() -> None:
    score = four_gram_survival("return user.email.lower()", "return email.lower()")
    assert 0.0 < score < 1.0
    assert math.isfinite(score)


# ── four_gram_containment: the recommended scorer for EditObservation ──────────


def test_containment_identical_is_one() -> None:
    text = "def add(a, b):\n    return a + b\n"
    assert four_gram_containment(text, text) == 1.0


def test_containment_disjoint_is_zero() -> None:
    assert four_gram_containment("abcdef", "UVWXYZ") == 0.0


def test_empty_write_with_new_content_is_no_longer_empty() -> None:
    assert four_gram_containment("", "anything at all") == 0.0


def test_containment_final_empty_is_zero_survival() -> None:
    # The file was deleted before session end -- a real zero-survival
    # observation, not a gap, unless original was also empty.
    assert four_gram_containment("some surviving text", "") == 0.0


def test_containment_short_strings_fall_back_to_substring_check() -> None:
    # Fewer than 4 characters can't form a single 4-gram; containment falls
    # back to an exact substring check instead of always returning 0.0.
    assert four_gram_containment("abc", "xxabcxx") == 1.0
    assert four_gram_containment("abc", "xxxxxxx") == 0.0


def test_snippet_surviving_intact_in_a_large_file_scores_near_one() -> None:
    # The regression this test exists to pin: the original recommendation
    # (four_gram_survival, symmetric) and the since-dropped
    # edit_distance_survival (also symmetric) both scored a 100%-intact
    # surviving snippet near zero once embedded in a much larger file --
    # the dominant real shape for Claude Code's Edit tool (`original` is
    # `new_string`, a snippet; `final` is the whole file at session end).
    snippet = "def compute_total(a, b):\n    return a + b\n" * 3
    big_file = "x" * 30_000 + snippet + "y" * 5_000

    containment_score = four_gram_containment(snippet, big_file)
    symmetric_score = four_gram_survival(snippet, big_file)

    assert containment_score > 0.99
    # The old, wrong answer for this exact case -- kept as an explicit
    # contrast so a future change can't quietly make this assertion vacuous.
    assert symmetric_score < 0.05


def test_partially_rewritten_snippet_in_a_large_file_scores_proportionally() -> None:
    original_snippet = "def compute_total(a, b):\n    return a + b\n"
    # Roughly the first half of the snippet's characters survive verbatim
    # (contiguous, so its interior 4-grams still match); the rest is
    # rewritten. Hand-verified: scores 0.846, clearly below the full-survival
    # ~1.0 case and clearly above the fully-deleted ~0.0 case, not pinned to
    # either extreme.
    surviving_half = "def compute_total(a, b):\n"
    rewritten_half = "    return subtract(a, b)\n"
    big_file = "x" * 30_000 + surviving_half + rewritten_half + "y" * 5_000

    score = four_gram_containment(original_snippet, big_file)
    assert 0.7 < score < 0.95


def test_snippet_fully_deleted_from_a_still_large_file_scores_near_zero() -> None:
    snippet = "def compute_total(a, b):\n    return a + b\n"
    big_file_without_snippet = "x" * 30_000 + "y" * 5_000
    assert four_gram_containment(snippet, big_file_without_snippet) < 0.05


def test_containment_final_has_extra_copies_does_not_overcredit() -> None:
    # A gram appearing more times in `final` than in `original` must not
    # inflate the score past what `original` actually contributed.
    original = "abcdabcd"  # gram "abcd" appears twice
    final = "abcdabcdabcdabcdabcd"  # same gram appears five times
    assert four_gram_containment(original, final) == 1.0


def _deletion(**overrides) -> EditObservation:
    fields = dict(
        org_id="acme",
        session_id="s",
        agent_harness="claude-code",
        call_ref_kind="tool_call",
        call_ref_id="edit",
        file_path="a",
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        operation="delete",
        tool_name="Edit",
        applied_text="",
        removed_text="repeat\n",
        context_before="repeat\nstart\n",
        context_after="end\n",
        context_coverage="complete",
        observed_file_text="repeat\nstart\nend\n",
    )
    return EditObservation(**{**fields, **overrides})


@pytest.mark.parametrize(
    ("observed", "expected"),
    [
        ("repeat\nstart\nend\n", 1.0),
        ("repeat\nstart\nrepeat\nend\n", 0.0),
        ("new\nrepeat\nstart\nend\nmore\n", 1.0),
        ("repeat\nstart\nrepeat\nend\nmore\n", 0.0),
        ("repeat\nstart\nother\nend\n", None),
        ("repeat\nstart\nend\n" * 2, None),
        ("repeat\nstart\nend\nrepeat\nstart\nrepeat\nend\n", None),
        ("", None),
    ],
)
def test_deletion_uses_only_the_identified_site(observed, expected):
    assert (
        score_edit(_deletion(observed_file_text=observed), four_gram_containment)
        == expected
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"context_coverage": "unknown", "context_before": None, "context_after": None},
        {"context_coverage": "partial", "context_before": None},
        {"context_coverage": "partial"},
        {"removed_text": None},
        {"removed_text": ""},
        {"applied_text": "contradiction"},
        {"operation": "replace"},
    ],
)
def test_missing_or_truncated_deletion_evidence_is_unknown(changes):
    assert score_edit(_deletion(**changes), four_gram_containment) is None


@pytest.mark.parametrize(
    ("observed", "expected"), [("", 1.0), ("repeat\n", 0.0), ("new", None)]
)
def test_whole_span_deletion_has_two_known_file_edges(observed, expected):
    item = _deletion(context_before="", context_after="", observed_file_text=observed)
    assert score_edit(item, four_gram_containment) == expected


@pytest.mark.parametrize(("observed", "expected"), [("", 1.0), ("new", 0.0)])
@pytest.mark.parametrize(("agent", "tool"), [("claude-code", "Write"), ("pi", "write")])
def test_empty_write_is_a_whole_file_observation(observed, expected, agent, tool):
    item = _deletion(
        operation="create",
        tool_name=tool,
        agent_harness=agent,
        source_event_id=f"sediment:read:v1:{'a' * 32}:1:present",
        observed_at=datetime(2026, 1, 2, tzinfo=UTC),
        removed_text=None,
        context_coverage="unknown",
        context_before=None,
        context_after=None,
        observed_file_text=observed,
    )
    assert score_edit(item, four_gram_containment) == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"source_event_id": None},
        {"source_event_id": "sediment:read:v1:bad:1:present"},
        {"source_event_id": f"sediment:read:v1:{'a' * 32}:1:missing"},
        {"source_event_id": f"sediment:read:v1:{'a' * 32}:2:present"},
        {"observed_at": None},
        {"agent_harness": "pi"},
    ],
)
def test_missing_or_unproven_empty_file_is_not_retained(changes):
    fields = dict(
        operation="create",
        tool_name="Write",
        removed_text=None,
        observed_at=datetime(2026, 1, 2, tzinfo=UTC),
        observed_file_text="",
        source_event_id=f"sediment:read:v1:{'a' * 32}:1:present",
    )
    assert score_edit(_deletion(**{**fields, **changes}), four_gram_containment) is None
