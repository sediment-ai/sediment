# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the edit-retention join and fill seam."""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from sediment_core import (
    AgentHarness,
    CallRef,
    DeveloperDecision,
    EditObservation,
    FactTable,
    InteractionMode,
    VendorRetentionObservation,
)
from sediment_derive import Provenance, derive_fate_result, derive_fates
from sediment_derive.survival import (
    EditFate,
    EditRetention,
    Fate,
    FatePolicy,
    FateResult,
    derive_edit_retention,
    derive_edit_retention_result,
    external_lines_after,
    latest_snapshots,
)

from sediment_derive.survival_scoring import four_gram_containment

T0 = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)


def test_fate_contract_is_closed_and_frozen() -> None:
    fate = Fate(
        observation_id="observation-1",
        org_id="acme",
        agent_harness=AgentHarness.CLAUDE_CODE,
        session_id="sess-1",
        call_ref_kind="model_call",
        call_ref_id="toolu-1",
        score=0.5,
        fate=EditFate.PARTIALLY_MODIFIED,
        external_lines_added=None,
        external_lines_removed=None,
        provenance=Provenance(policy_version="1", quarantine_revision=0),
    )

    assert [item.value for item in EditFate] == [
        "deleted",
        "partially_modified",
        "unmodified",
    ]
    with pytest.raises(AttributeError):
        fate.score = 0.75  # type: ignore[misc]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"deleted_max": True}, "deleted_max must be a number"),
        ({"deleted_max": "0.1"}, "deleted_max must be a number"),
        ({"deleted_max": float("nan")}, "deleted_max must be finite"),
        ({"unmodified_min": float("inf")}, "unmodified_min must be finite"),
        ({"deleted_max": -0.01}, "deleted_max must be in [0.0, 1.0]"),
        ({"unmodified_min": 1.01}, "unmodified_min must be in [0.0, 1.0]"),
        (
            {"deleted_max": 0.9, "unmodified_min": 0.9},
            "deleted_max must be less than unmodified_min",
        ),
        ({"policy_version": ""}, "policy_version must be non-empty"),
        ({"policy_version": "  "}, "policy_version must be non-empty"),
    ],
)
def test_fate_policy_rejects_invalid_values(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(
        ValueError, match=message.replace("[", r"\[").replace("]", r"\]")
    ):
        FatePolicy(**overrides)


def test_fate_policy_defaults_are_versioned() -> None:
    assert FatePolicy() == FatePolicy(
        deleted_max=0.1,
        unmodified_min=0.9,
        policy_version="4",
    )


def test_fate_thresholds_are_inclusive_and_scores_are_clamped() -> None:
    observations = [
        _outcome(
            observation_id="o-low",
            call_ref_kind="model_call",
            call_ref_id="c-low",
            applied_text="-1",
        ),
        _outcome(
            observation_id="o-deleted",
            call_ref_kind="model_call",
            call_ref_id="c-deleted",
            applied_text="0.1",
        ),
        _outcome(
            observation_id="o-partial",
            call_ref_kind="model_call",
            call_ref_id="c-partial",
            applied_text="0.5",
        ),
        _outcome(
            observation_id="o-unmodified",
            call_ref_kind="model_call",
            call_ref_id="c-unmodified",
            applied_text="0.9",
        ),
        _outcome(
            observation_id="o-high",
            call_ref_kind="model_call",
            call_ref_id="c-high",
            applied_text="2",
        ),
    ]

    result = derive_fate_result(observations, lambda original, _final: float(original))

    assert [fate.call_ref_id for fate in result.fates] == [
        "c-deleted",
        "c-high",
        "c-low",
        "c-partial",
        "c-unmodified",
    ]
    assert {fate.observation_id: (fate.score, fate.fate) for fate in result.fates} == {
        "o-low": (0.0, EditFate.DELETED),
        "o-deleted": (0.1, EditFate.DELETED),
        "o-partial": (0.5, EditFate.PARTIALLY_MODIFIED),
        "o-unmodified": (0.9, EditFate.UNMODIFIED),
        "o-high": (1.0, EditFate.UNMODIFIED),
    }
    assert result.skipped == Counter()
    assert result.provenance == Provenance(policy_version="4", quarantine_revision=0)
    assert (
        derive_fates(observations, lambda original, _final: float(original))
        == result.fates
    )


def test_fate_carries_complete_external_line_tail_totals() -> None:
    observations = [
        _window("toolu-1", 0, 1, 2, observation_id="o-1"),
        _window("toolu-2", 1, 3, 4, observation_id="o-2"),
    ]

    result = derive_fate_result(observations, lambda _original, _final: 0.5)

    assert [
        (fate.call_ref_id, fate.external_lines_added, fate.external_lines_removed)
        for fate in result.fates
    ] == [("toolu-1", 4, 6), ("toolu-2", 3, 4)]


def test_fate_keeps_score_when_external_line_coverage_is_incomplete() -> None:
    observations = [
        _window("toolu-1", 0, 1, observation_id="o-1"),
        _window("toolu-2", 1, None, observation_id="o-2"),
    ]

    result = derive_fate_result(observations, lambda _original, _final: 0.5)

    assert len(result.fates) == 2
    assert all(fate.external_lines_added is None for fate in result.fates)
    assert all(fate.external_lines_removed is None for fate in result.fates)


@pytest.mark.parametrize("invalid", [True, "0.5", float("nan"), float("inf")])
def test_fate_invalid_scores_skip_and_log(
    invalid: object, caplog: pytest.LogCaptureFixture
) -> None:
    observation = _outcome(observation_id="observation-invalid")

    with caplog.at_level("WARNING", logger="sediment.derive.survival"):
        result = derive_fate_result(
            [observation],
            lambda _original, _final: invalid,  # type: ignore[return-value]
        )

    assert result.fates == []
    assert result.skipped == Counter({"invalid_score": 1})
    [record] = caplog.records
    assert record.org_id == "acme"  # type: ignore[attr-defined]
    assert record.observation_id == "observation-invalid"  # type: ignore[attr-defined]


def test_fate_scorer_error_skips_and_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = _outcome(
        observation_id="o-bad",
        call_ref_kind="model_call",
        call_ref_id="c-bad",
        applied_text="bad",
    )
    good = _outcome(
        observation_id="o-good",
        call_ref_kind="model_call",
        call_ref_id="c-good",
        applied_text="good",
    )

    def scorer(original: str, _final: str) -> float:
        if original == "bad":
            raise RuntimeError("scorer failed")
        return 1.0

    with caplog.at_level("WARNING", logger="sediment.derive.survival"):
        result = derive_fate_result([bad, good], scorer)

    assert [fate.observation_id for fate in result.fates] == ["o-good"]
    assert result.skipped == Counter({"scorer_error": 1})
    [record] = caplog.records
    assert record.org_id == "acme"  # type: ignore[attr-defined]
    assert record.observation_id == "o-bad"  # type: ignore[attr-defined]


def test_fate_is_repeatable_and_independent_of_fact_order() -> None:
    observations = [
        _window("toolu-2", 1, 2, observation_id="o-2", applied_text="0.5"),
        _window("toolu-1", 0, 1, observation_id="o-1", applied_text="0.1"),
        _window(
            "toolu-other",
            0,
            0,
            observation_id="o-other",
            session_id="sess-2",
            applied_text="0.9",
        ),
    ]

    def scorer(original: str, _final: str) -> float:
        return float(original)

    expected = derive_fate_result(observations, scorer, quarantine_revision=7)

    assert derive_fate_result(observations, scorer, quarantine_revision=7) == expected
    for seed in range(8):
        shuffled = list(observations)
        random.Random(seed).shuffle(shuffled)
        assert derive_fate_result(shuffled, scorer, quarantine_revision=7) == expected


def test_fate_result_defaults_to_an_empty_closed_tally() -> None:
    assert FateResult().skipped == Counter()


def _decision(**over) -> DeveloperDecision:
    base = dict(
        org_id="acme",
        session_id="sess-1",
        user_id="dev-1",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="app/math.py",
        verdict_kind="implicit_apply",
        interaction_mode=InteractionMode.AGENT,
        call_ref_kind="model_call",
        call_ref_id="toolu-1",
        occurred_at=T0,
    )
    base.update(over)
    return DeveloperDecision(**base)


def _vendor(**over) -> VendorRetentionObservation:
    base = dict(
        org_id="acme",
        session_id="sess-1",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="app/math.py",
        call_ref_kind="model_call",
        call_ref_id="toolu-1",
        metric_kind="four_gram_symmetric",
        score=0.4,
    )
    return VendorRetentionObservation(**{**base, **over})


@dataclass(frozen=True)
class _Scored:
    file_path: str | None
    edit_retention_score: float | None


def _scored(decisions, observations, scorer, vendor=()) -> list[_Scored]:
    before = [d.model_copy(deep=True) for d in decisions]
    result = derive_edit_retention_result(decisions, observations, scorer, vendor)
    retention = result.derived if observations else result.vendor
    assert decisions == before  # Facts never carry a score
    return [
        _Scored(
            d.file_path,
            retention[d.decision_id].edit_retention_score
            if d.decision_id in retention
            else None,
        )
        for d in decisions
    ]


_READING = f"sediment:read:v1:{'a' * 32}:2:present"


def _outcome(**over) -> EditObservation:
    base = dict(
        org_id="acme",
        session_id="sess-1",
        user_id="dev-1",
        agent_harness=AgentHarness.CLAUDE_CODE,
        file_path="app/math.py",
        call_ref_kind="model_call",
        call_ref_id="toolu-1",
        operation="replace",
        applied_text="a",
        observed_file_text="b",
        occurred_at=T0,
    )
    base.update(over)
    return EditObservation(**base)


def test_score_names_its_decision_and_its_evidence() -> None:
    decision, observation = _decision(), _outcome()
    retention = derive_edit_retention([decision], [observation], lambda o, f: 0.75)
    assert retention == {
        decision.decision_id: EditRetention(
            decision.decision_id,
            0.75,
            "edit_observation",
            (observation.observation_id,),
        )
    }


def test_equal_text_in_the_other_namespace_is_no_match() -> None:
    [same] = _scored(
        [_decision(call_ref_kind="tool_call", call_ref_id="toolu-1")],
        [_outcome()],
        lambda o, f: 0.5,
        [_vendor()],
    )
    assert same.edit_retention_score is None


def test_no_match_passes_through() -> None:
    [same] = _scored(
        [_decision(call_ref_kind="model_call", call_ref_id="toolu-other")],
        [_outcome()],
        lambda o, f: 0.5,
    )
    assert same.edit_retention_score is None
    # Path-less rejects (call_id present but no outcome — a rejected edit
    # never produces a pair) and keyless decisions both pass through.
    [keyless] = _scored(
        [_decision(call_ref_kind=None, call_ref_id=None)],
        [_outcome()],
        lambda o, f: 0.5,
    )
    assert keyless.edit_retention_score is None


def test_vendor_and_derived_scores_have_independent_evidence() -> None:
    decision, vendor = _decision(), _vendor(score=0.4)
    result = derive_edit_retention_result(
        [decision], [_outcome()], lambda o, f: 0.9, [vendor], quarantine_revision=7
    )
    assert result.provenance == Provenance("3", 7)
    assert result.derived[decision.decision_id].edit_retention_score == 0.9
    retention = result.vendor[decision.decision_id]
    assert retention.edit_retention_score == 0.4
    assert retention.retention_source == "vendor_retention"
    assert retention.observation_ids == (vendor.retention_observation_id,)


def test_vendor_windows_take_the_lowest_score() -> None:
    windows = [
        _vendor(score=score, observation_delay_ms=delay)
        for delay, score in ((0, 1.0), (5_000, 0.25), (30_000, 0.5))
    ]
    for order in (windows, windows[::-1]):
        [scored] = _scored([_decision()], [], lambda o, f: 1.0, order)
        assert scored.edit_retention_score == 0.25


def test_a_full_revert_outranks_overlapping_text() -> None:
    reverted = _vendor(metric_kind="no_revert", score=0.0)
    kept = _vendor(metric_kind="no_revert", score=1.0)
    overlap = _vendor(score=0.9)
    [scored] = _scored([_decision()], [], lambda o, f: 1.0, [overlap, reverted])
    assert scored.edit_retention_score == 0.0
    # Any other share isn't a graded overlap, so it adds nothing.
    [scored] = _scored([_decision()], [], lambda o, f: 1.0, [overlap, kept])
    assert scored.edit_retention_score == 0.9
    [scored] = _scored([_decision()], [_outcome()], lambda o, f: 0.6, [kept])
    assert scored.edit_retention_score == 0.6


def test_score_clamped_and_non_finite_skipped() -> None:
    [hi] = _scored([_decision()], [_outcome()], lambda o, f: 1.5)
    assert hi.edit_retention_score == 1.0
    [lo] = _scored([_decision()], [_outcome()], lambda o, f: -0.1)
    assert lo.edit_retention_score == 0.0
    [nan] = _scored([_decision()], [_outcome()], lambda o, f: float("nan"))
    assert nan.edit_retention_score is None


def test_scorer_contract_is_snippet_vs_whole_file() -> None:
    # Normative shape test: for Edit calls, original is only the new_string
    # snippet while final is the WHOLE file at session end. A containment
    # scorer handles that; a symmetric normalized distance scores a
    # perfectly-surviving snippet near zero — pinned here so the metric is
    # validated against the shape this seam actually produces.
    snippet = "def add(a, b):\n    return int(a) + int(b)\n"
    whole_file = ("# preamble\n" * 200) + snippet + ("# postamble\n" * 200)

    def containment(original: str, final: str) -> float:
        return 1.0 if original in final else 0.0

    def symmetric_distance(original: str, final: str) -> float:
        # Length-ratio floor of any normalized edit distance.
        return min(len(original), len(final)) / max(len(original), len(final))

    pair = _outcome(applied_text=snippet, observed_file_text=whole_file)
    [good] = _scored([_decision()], [pair], containment)
    assert good.edit_retention_score == 1.0  # the snippet survived verbatim
    [bad] = _scored([_decision()], [pair], symmetric_distance)
    assert bad.edit_retention_score < 0.05  # symmetric metric calls survival ~zero


def test_the_latest_dated_snapshot_decides() -> None:
    snapshots = [
        _outcome(observed_file_text="undated"),
        _outcome(observed_file_text="early", observed_at=T0),
        _outcome(observed_file_text="late", observed_at=T0 + timedelta(minutes=5)),
        # Another part of the same edit has its own latest observation.
        _outcome(observed_file_text="part", edit_part_index=1, observed_at=T0),
    ]
    for seed in range(6):
        random.Random(seed).shuffle(snapshots)
        kept = {item.observed_file_text for item in latest_snapshots(snapshots)}
        assert kept == {"late", "part"}
        assert len(derive_fates(snapshots, lambda o, f: 1.0)) == 2
    result = derive_edit_retention_result(
        [_decision()], snapshots, four_gram_containment
    )
    assert not result.derived
    assert result.skipped == {"incomplete_parts": 1}


def test_multi_file_codex_call_joins_each_file_independently() -> None:
    decisions = [
        _decision(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-multi",
            file_path="calc.py",
        ),
        _decision(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-multi",
            file_path="util.py",
        ),
    ]
    observations = [
        _outcome(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-multi",
            file_path="/tmp/project/calc.py",
            applied_text="calc",
            observed_file_text="calc kept",
        ),
        _outcome(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-multi",
            file_path="/tmp/project/util.py",
            applied_text="util",
            observed_file_text="gone",
        ),
    ]
    filled = _scored(
        decisions,
        observations,
        lambda applied, observed: 1.0 if applied in observed else 0.0,
    )
    assert {d.file_path: d.edit_retention_score for d in filled} == {
        "calc.py": 1.0,
        "util.py": 0.0,
    }


def test_single_file_codex_joins_despite_absolute_vs_relative_paths() -> None:
    [filled] = _scored(
        [
            _decision(
                agent_harness=AgentHarness.CODEX,
                call_ref_kind="model_call",
                call_ref_id="call-one",
                file_path="calc.py",
            )
        ],
        [
            _outcome(
                agent_harness=AgentHarness.CODEX,
                call_ref_kind="model_call",
                call_ref_id="call-one",
                file_path="/home/dev/project/calc.py",
                applied_text="body",
                observed_file_text="body kept",
            )
        ],
        lambda applied, observed: 1.0 if applied in observed else 0.0,
    )
    assert filled.edit_retention_score == 1.0


def test_lone_observation_does_not_join_unmatched_sibling_decision() -> None:
    # Decisions fan out for every V4A file (including deletes); observations
    # skip deletes. A lone authored observation must not poison the delete.
    decisions = [
        _decision(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-mixed",
            file_path="kept.py",
        ),
        _decision(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-mixed",
            file_path="gone.py",
        ),
    ]
    observations = [
        _outcome(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-mixed",
            file_path="/tmp/project/kept.py",
            applied_text="kept",
            observed_file_text="kept",
        )
    ]
    filled = _scored(decisions, observations, lambda applied, observed: 1.0)
    assert {d.file_path: d.edit_retention_score for d in filled} == {
        "kept.py": 1.0,
        "gone.py": None,
    }


def test_slash_normalized_paths_join_as_equal() -> None:
    [filled] = _scored(
        [
            _decision(
                agent_harness=AgentHarness.CODEX,
                call_ref_kind="model_call",
                call_ref_id="call-slash",
                file_path=r"src\util.py",
            )
        ],
        [
            _outcome(
                agent_harness=AgentHarness.CODEX,
                call_ref_kind="model_call",
                call_ref_id="call-slash",
                file_path="src/util.py",
                applied_text="util",
                observed_file_text="util",
            )
        ],
        lambda applied, observed: 1.0,
    )
    assert filled.edit_retention_score == 1.0


def test_same_basename_sibling_does_not_inherit_trailing_path_match() -> None:
    # Observation /tmp/project/src/util.py trailing-matches both src/util.py
    # and util.py; only the most specific sibling may take the score.
    decisions = [
        _decision(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-basename",
            file_path="src/util.py",
        ),
        _decision(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-basename",
            file_path="util.py",
        ),
    ]
    observations = [
        _outcome(
            agent_harness=AgentHarness.CODEX,
            call_ref_kind="model_call",
            call_ref_id="call-basename",
            file_path="/tmp/project/src/util.py",
            applied_text="util",
            observed_file_text="util",
        )
    ]
    filled = _scored(decisions, observations, lambda applied, observed: 1.0)
    assert {d.file_path: d.edit_retention_score for d in filled} == {
        "src/util.py": 1.0,
        "util.py": None,
    }


def test_scorer_receives_the_pair() -> None:
    seen: list[tuple[str, str]] = []

    def scorer(original: str, final: str) -> float:
        seen.append((original, final))
        return 1.0

    _scored(
        [_decision()], [_outcome(applied_text="orig", observed_file_text="fin")], scorer
    )
    assert seen == [("orig", "fin")]


# ── external_lines_after ──────────────────────────────────────────────────


def _window(call_id: str, minute: int, added: int | None, removed: int = 0, **over):
    """One edit's own window: counts for the span from this edit to the next
    agent edit of the same file (or to session end for the last)."""
    return _outcome(
        call_ref_kind=call_id and "model_call",
        call_ref_id=call_id,
        occurred_at=T0 + timedelta(minutes=minute),
        external_lines_added=added,
        external_lines_removed=None if added is None else removed,
        **over,
    )


def _key(call_id: str, file_path: str = "app/math.py") -> tuple:
    ref = CallRef("sess-1", "model_call", call_id)
    return ("acme", AgentHarness.CLAUDE_CODE, ref, file_path)


def test_each_edit_sums_the_windows_after_it() -> None:
    # A pair's survival is measured against session end, so what bears on it
    # is every window from that edit onward, not just its own.
    outcomes = [
        _window("toolu-1", 0, 1),
        _window("toolu-2", 1, 2),
        _window("toolu-3", 2, 4),
    ]
    totals = external_lines_after(outcomes)
    assert totals[_key("toolu-3")] == (4, 0)
    assert totals[_key("toolu-2")] == (6, 0)
    assert totals[_key("toolu-1")] == (7, 0)


def test_added_and_removed_accumulate_independently() -> None:
    outcomes = [_window("toolu-1", 0, 1, 5), _window("toolu-2", 1, 2, 3)]
    totals = external_lines_after(outcomes)
    assert totals[_key("toolu-2")] == (2, 3)
    assert totals[_key("toolu-1")] == (3, 8)


def test_files_do_not_bleed_into_each_other() -> None:
    outcomes = [
        _window("toolu-a", 0, 1, file_path="a.py"),
        _window("toolu-b", 1, 9, file_path="b.py"),
    ]
    totals = external_lines_after(outcomes)
    assert totals[_key("toolu-a", "a.py")] == (1, 0)
    assert totals[_key("toolu-b", "b.py")] == (9, 0)


def test_uncovered_window_omits_every_edit_before_it() -> None:
    # One unobserved window and the totals before it would understate by an
    # unknown amount — absent beats a wrong sum.
    outcomes = [
        _window("toolu-1", 0, 1),
        _window("toolu-2", 1, None),
        _window("toolu-3", 2, 4),
    ]
    totals = external_lines_after(outcomes)
    assert totals[_key("toolu-3")] == (4, 0)
    assert _key("toolu-2") not in totals
    assert _key("toolu-1") not in totals


def test_all_uncovered_yields_nothing() -> None:
    assert external_lines_after([_window("toolu-1", 0, None)]) == {}


def test_zero_windows_are_a_real_answer() -> None:
    # Nobody else touched the file — that is an observation, not a gap.
    totals = external_lines_after([_window("toolu-1", 0, 0)])
    assert totals[_key("toolu-1")] == (0, 0)


def test_same_facts_identical_output() -> None:
    outcomes = [_window("toolu-1", 0, 1), _window("toolu-2", 1, 2)]
    assert external_lines_after(outcomes) == external_lines_after(outcomes)


def test_shuffled_ingest_order_identical_output() -> None:
    # Non-negotiable rule 2: no derivation may depend on ingest order.
    outcomes = [
        _window("toolu-1", 0, 1),
        _window("toolu-2", 1, 2),
        _window("toolu-3", 2, 4),
        _window("toolu-4", 3, 8, file_path="other.py"),
    ]
    expected = external_lines_after(outcomes)
    assert _key("toolu-4", "other.py") in expected
    for seed in range(8):
        shuffled = list(outcomes)
        random.Random(seed).shuffle(shuffled)
        assert external_lines_after(shuffled) == expected


def test_simultaneous_edits_break_ties_on_call_id_not_input_order() -> None:
    # Equal occurred_at is real (a batched refire); the tiebreak must be a
    # fact field, so the two orderings cannot disagree.
    a = _window("toolu-a", 0, 1)
    b = _window("toolu-b", 0, 2)
    assert external_lines_after([a, b]) == external_lines_after([b, a])


def test_derive_edit_retention_averages_multiedit_parts() -> None:
    decisions = [
        _decision(call_ref_kind="model_call", call_ref_id="toolu-1", file_path="app.py")
    ]
    observations = [
        _outcome(
            call_ref_kind="model_call",
            call_ref_id="toolu-1",
            file_path="app.py",
            applied_text="A",
            observed_file_text="A",
            observed_at=T0,
            source_event_id=_READING,
            edit_part_index=0,
        ),
        _outcome(
            call_ref_kind="model_call",
            call_ref_id="toolu-1",
            file_path="app.py",
            applied_text="gone",
            observed_file_text="A",
            observed_at=T0,
            source_event_id=_READING,
            edit_part_index=1,
        ),
    ]
    filled = _scored(
        decisions,
        observations,
        lambda applied, observed: 1.0 if applied in observed else 0.0,
    )
    assert filled[0].edit_retention_score == 0.5


def test_derive_edit_retention_multiedit_order_independent() -> None:
    decisions = [
        _decision(call_ref_kind="model_call", call_ref_id="toolu-1", file_path="app.py")
    ]
    observations = [
        _outcome(
            call_ref_kind="model_call",
            call_ref_id="toolu-1",
            file_path="app.py",
            applied_text="A",
            observed_file_text="A",
            observed_at=T0,
            source_event_id=_READING,
            edit_part_index=1,
        ),
        _outcome(
            call_ref_kind="model_call",
            call_ref_id="toolu-1",
            file_path="app.py",
            applied_text="gone",
            observed_file_text="A",
            observed_at=T0,
            source_event_id=_READING,
            edit_part_index=0,
        ),
    ]
    forward = _scored(
        decisions,
        observations,
        lambda applied, observed: 1.0 if applied in observed else 0.0,
    )
    reverse = _scored(
        decisions,
        list(reversed(observations)),
        lambda applied, observed: 1.0 if applied in observed else 0.0,
    )
    assert forward[0].edit_retention_score == reverse[0].edit_retention_score == 0.5


def test_notebook_edit_does_not_hole_file_edit_windows() -> None:
    outcomes = [
        _window("toolu-write", 0, 1, 0, file_path="nb.ipynb", tool_name="Write"),
        _window(
            "toolu-nb",
            1,
            None,
            file_path="nb.ipynb",
            tool_name="NotebookEdit",
        ),
        _window("toolu-edit", 2, 2, 0, file_path="nb.ipynb", tool_name="Edit"),
    ]
    totals = external_lines_after(outcomes)
    assert totals[_key("toolu-write", "nb.ipynb")] == (3, 0)
    assert totals[_key("toolu-edit", "nb.ipynb")] == (2, 0)
    assert _key("toolu-nb", "nb.ipynb") not in totals


def test_multiedit_without_counts_breaks_prior_windows() -> None:
    outcomes = [
        _window("toolu-edit", 0, 1, 0, file_path="app.py", tool_name="Edit"),
        _window(
            "toolu-multi",
            1,
            None,
            file_path="app.py",
            tool_name="MultiEdit",
            edit_part_index=0,
        ),
        _window(
            "toolu-multi",
            1,
            None,
            file_path="app.py",
            tool_name="MultiEdit",
            edit_part_index=1,
        ),
        _window("toolu-write", 2, 3, 0, file_path="app.py", tool_name="Write"),
    ]
    totals = external_lines_after(outcomes)
    assert _key("toolu-edit", "app.py") not in totals
    assert totals[_key("toolu-write", "app.py")] == (3, 0)
    assert _key("toolu-multi", "app.py") not in totals


def test_uncovered_unnamed_part_breaks_prior_windows() -> None:
    outcomes = [
        _window("toolu-edit", 0, 1, 0, file_path="app.py"),
        _window("toolu-multi", 1, None, file_path="app.py", edit_part_index=0),
        _window("toolu-write", 2, 3, 0, file_path="app.py"),
    ]
    totals = external_lines_after(outcomes)
    assert _key("toolu-edit", "app.py") not in totals
    assert totals[_key("toolu-write", "app.py")] == (3, 0)


def test_edit_without_counts_still_holes_prior_windows() -> None:
    outcomes = [
        _window("toolu-1", 0, 1, file_path="app.py", tool_name="Edit"),
        _window("toolu-2", 1, None, file_path="app.py", tool_name="Edit"),
        _window("toolu-3", 2, 4, file_path="app.py", tool_name="Write"),
    ]
    totals = external_lines_after(outcomes)
    assert totals[_key("toolu-3", "app.py")] == (4, 0)
    assert _key("toolu-2", "app.py") not in totals
    assert _key("toolu-1", "app.py") not in totals


def test_external_lines_after_collapses_multiedit_parts() -> None:
    observations = [
        _window("toolu-1", 1, 1, 2, file_path="app.py", edit_part_index=0),
        _window("toolu-1", 1, 1, 2, file_path="app.py", edit_part_index=1),
        _window("toolu-2", 2, 3, 0, file_path="app.py"),
    ]
    totals = external_lines_after(observations)
    assert totals[_key("toolu-1", "app.py")] == (4, 2)
    assert totals[_key("toolu-2", "app.py")] == (3, 0)


def test_latest_snapshot_uses_the_instant_across_a_repeated_hour():
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/London")
    early = _outcome(
        observed_at=datetime(2026, 10, 25, 1, 50, tzinfo=zone, fold=0),
        observed_file_text="a",
    )
    late = _outcome(
        observed_at=datetime(2026, 10, 25, 1, 10, tzinfo=zone, fold=1),
        observed_file_text="b",
    )
    for snapshots in ([early, late], [late, early]):
        assert latest_snapshots(snapshots) == [late]
        [fate] = derive_fates(
            snapshots, lambda applied, observed: float(applied == observed)
        )
        assert fate.observation_id == late.observation_id
        assert fate.score == 0.0


def test_delete_operation_skips_instead_of_scoring_unmodified(caplog) -> None:
    from sediment_core import EditOperation

    deleted = _outcome(
        observation_id="obs-delete",
        operation=EditOperation.DELETE,
        applied_text="",
        removed_text="def keep(): return 1\n",
        observed_file_text="def keep(): return 1\n",
    )
    with caplog.at_level("WARNING", logger="sediment.derive.survival"):
        fate_result = derive_fate_result([deleted], four_gram_containment)
    assert fate_result.fates == []
    assert fate_result.skipped == Counter({"unknown_edit": 1})

    decision = _decision(verdict_kind="implicit_apply")
    assert derive_edit_retention([decision], [deleted], four_gram_containment) == {}


def test_external_lines_after_multipart_representative_is_order_independent() -> None:
    part0 = _window(
        "toolu-1", 0, 1, 2, observation_id="o-0", file_path="app.py", edit_part_index=0
    )
    part1 = _window(
        "toolu-1", 0, 5, 6, observation_id="o-1", file_path="app.py", edit_part_index=1
    )
    assert external_lines_after([part0, part1]) == external_lines_after([part1, part0])
    assert external_lines_after([part0, part1])[_key("toolu-1", "app.py")] == (1, 2)


def test_derive_edit_retention_skips_refused_decisions_and_bool_scores() -> None:
    obs = _outcome(observation_id="obs-1", applied_text="x", observed_file_text="x")
    refused = _decision(decision_id="d-refused", verdict_kind="explicit_reject")
    denied = _decision(decision_id="d-denied", verdict_kind="policy_deny")
    applied = _decision(decision_id="d-applied", verdict_kind="implicit_apply")

    retained = derive_edit_retention(
        [refused, denied, applied], [obs, obs], lambda _a, _b: 0.75
    )
    assert set(retained) == {"d-applied"}
    assert retained["d-applied"].observation_ids == ("obs-1",)
    assert derive_edit_retention([applied], [obs], lambda _a, _b: True) == {}


def _removed(**overrides):
    fields = dict(
        operation="delete",
        applied_text="",
        removed_text="old\n",
        context_before="start\n",
        context_after="end\n",
        context_coverage="complete",
        tool_name="Edit",
        observed_file_text="start\nend\n",
        observed_at=T0,
    )
    return _outcome(**{**fields, **overrides})


def test_visible_snapshots_replay_after_quarantine_and_release(postgres_store):
    decision = _decision()
    early = _removed(
        observation_id="early",
        captured_at=T0 + timedelta(minutes=3),
        raw={"tool_name": "NotebookEdit"},
        external_lines_added=2,
        external_lines_removed=1,
    )
    restored = _removed(
        observation_id="restored",
        captured_at=T0 + timedelta(minutes=2),
        observed_at=T0 + timedelta(minutes=1),
        observed_file_text="start\nold\nend\n",
        file_path=r"app\math.py",
        external_lines_added=4,
        external_lines_removed=3,
    )
    notebook = _window(
        "notebook",
        4,
        30,
        tool_name="NotebookEdit",
        raw={"tool_name": "Edit"},
        captured_at=T0 + timedelta(minutes=4),
    )
    for observation in (restored, early, notebook):
        assert postgres_store.store_edit_observation(observation)

    def check(expected_score, expected_ids, totals, cutoff=None):
        with postgres_store.read_snapshot() as snapshot:
            revision = snapshot.quarantine_revision("acme")
            for raw in (True, False):
                items = snapshot.read_edit_observations(
                    "acme", include_raw=raw, captured_through=cutoff
                )
                if not raw:
                    assert all(not item.raw for item in items)
                result = derive_edit_retention_result(
                    [decision],
                    reversed(items),
                    four_gram_containment,
                    quarantine_revision=revision,
                )
                assert result.provenance.quarantine_revision == revision
                if expected_score is None:
                    assert not result.derived
                    continue
                score = result.derived[decision.decision_id]
                assert score.observation_ids == expected_ids
                assert score.edit_retention_score == expected_score
                assert external_lines_after(items) == {_key("toolu-1"): totals}
                fates = derive_fates(items, four_gram_containment)
                [edit] = [item for item in fates if item.call_ref_id == "toolu-1"]
                assert (edit.score, edit.external_lines_added) == (
                    expected_score,
                    totals[0],
                )
        return revision

    check(None, (), (), T0)
    check(0.0, ("restored",), (4, 3), restored.captured_at)
    first = check(0.0, ("early", "restored"), (4, 3))
    postgres_store.quarantine_fact(
        "acme", FactTable.EDIT_OBSERVATIONS, "restored", reason="test"
    )
    hidden = check(1.0, ("early",), (2, 1))
    postgres_store.release_fact(
        "acme", FactTable.EDIT_OBSERVATIONS, "restored", reason="test"
    )
    assert first < hidden < check(0.0, ("early", "restored"), (4, 3))


def test_conflicting_latest_tie_blocks_partial_average_and_external_tail():
    first = _window("prior", -1, 3)
    a = _removed(
        edit_part_index=0,
        tool_name="MultiEdit",
        external_lines_added=2,
        external_lines_removed=1,
    )
    b = _removed(
        edit_part_index=0,
        tool_name="MultiEdit",
        external_lines_added=2,
        external_lines_removed=1,
        observed_file_text="start\nold\nend\n",
    )
    sibling = _window(
        "toolu-1",
        0,
        2,
        1,
        tool_name="MultiEdit",
        edit_part_index=1,
        observed_file_text="a",
    )
    later = _window("later", 2, 1)
    items = [first, a, b, sibling, later]
    decision = _decision()
    for order in (items, items[::-1]):
        result = derive_edit_retention_result([decision], order, four_gram_containment)
        assert result.skipped == {"ambiguous_snapshot": 1}
        assert not result.derived
        assert (
            derive_fate_result(order, four_gram_containment).skipped == result.skipped
        )
        assert external_lines_after(order) == {_key("later"): (1, 0)}
        assert set(
            next(
                p for p in result.snapshots if p.key.edit_part_index == 0
            ).observation_ids
        ) == {a.observation_id, b.observation_id}


def test_multiedit_uses_one_normalized_window_and_all_compatible_ids():
    decision = _decision(file_path="./app/math.py")
    a = _removed(
        tool_name="MultiEdit",
        edit_part_index=0,
        source_event_id=_READING,
        file_path=r"app\math.py",
        observation_id="a",
        external_lines_added=1,
        external_lines_removed=2,
    )
    b = a.model_copy(
        update={
            "observation_id": "b",
            "file_path": "/repo/app/math.py",
            "captured_at": T0,
            "raw": {"tool_name": "NotebookEdit"},
        }
    )
    other = _window(
        "toolu-1",
        0,
        1,
        2,
        edit_part_index=1,
        source_event_id=_READING,
        observed_at=T0,
        observed_file_text="start\nend\n",
        applied_text="gone",
        tool_name="MultiEdit",
        observation_id="c",
        file_path="./app//math.py",
    )
    later = _window("next", 3, 4, 5)
    items = [a, b, other, later]
    for order in (items, items[::-1]):
        [score] = derive_edit_retention(
            [decision], order, four_gram_containment
        ).values()
        assert score.edit_retention_score == 0.5
        assert score.observation_ids == ("a", "b", "c")
        assert external_lines_after(order)[_key("toolu-1", "/repo/app/math.py")] == (
            5,
            7,
        )
        assert len(latest_snapshots(order)) == 3


def test_unknown_part_and_ambiguous_path_never_supply_a_decision_score():
    first = _removed(edit_part_index=0)
    unknown = _removed(edit_part_index=1, context_coverage="partial")
    result = derive_edit_retention_result(
        [_decision()], [first, unknown], four_gram_containment
    )
    assert result.skipped == {"unknown_edit": 1}
    assert not result.derived
    files = [_removed(file_path=f"/{root}/app/math.py") for root in ("one", "two")]
    assert not derive_edit_retention([_decision()], files, four_gram_containment)


def test_raw_free_reads_preserve_snapshot_audit_scores_and_exclusions():
    decision = _decision()
    late = _removed(
        observation_id="late",
        raw={"tool_name": "NotebookEdit"},
        external_lines_added=1,
        external_lines_removed=2,
    )
    early = late.model_copy(
        update={
            "observation_id": "early",
            "observed_at": None,
            "observed_file_text": "start\nold\nend\n",
        }
    )
    notebook = _window(
        "nb", 1, 10, tool_name="NotebookEdit", raw={"tool_name": "Write"}
    )
    items = [early, notebook, late]
    stripped = [item.model_copy(update={"raw": {}}) for item in reversed(items)]
    result = derive_edit_retention_result([decision], items, four_gram_containment)
    assert result == derive_edit_retention_result(
        [decision], stripped, four_gram_containment
    )
    assert result.derived[decision.decision_id].edit_retention_score == 1.0
    [audit] = [
        part for part in result.snapshots if part.key.call_ref == decision.call_ref
    ]
    assert audit.observation_ids == ("early", "late")
    assert audit.selected_id == "late"
    assert derive_fate_result(items, four_gram_containment) == derive_fate_result(
        stripped, four_gram_containment
    )
    assert (
        external_lines_after(items)
        == external_lines_after(stripped)
        == {_key("toolu-1"): (1, 2)}
    )


def test_missing_first_multiedit_part_and_missing_snapshot_are_counted():
    decision = _decision()
    part = _removed(edit_part_index=1, tool_name="MultiEdit")
    result = derive_edit_retention_result([decision], [part], four_gram_containment)
    assert result.skipped == {"incomplete_parts": 1}
    assert not result.derived
    absent = derive_edit_retention_result([decision], [], four_gram_containment)
    assert absent.unmatched_decisions == 1
    assert not absent.derived


def test_unrelated_absolute_path_cannot_reattach_a_sibling_edit():
    root = _decision(file_path="util.py")
    nested = _decision(file_path="src/util.py")
    kept = _outcome(file_path="util.py", applied_text="kept", observed_file_text="kept")
    later = _outcome(call_ref_id="later", file_path="/repo/src/util.py")
    for order in ([kept], [kept, later], [later, kept]):
        scores = derive_edit_retention([root, nested], order, four_gram_containment)
        assert set(scores) == {root.decision_id}
        assert scores[root.decision_id].edit_retention_score == 1.0


def test_pi_parts_require_a_single_complete_visible_reading():
    decision = _decision(agent_harness=AgentHarness.PI)

    def part(index, event, minute, text):
        return _outcome(
            agent_harness=AgentHarness.PI,
            tool_name="edit",
            edit_part_index=index,
            applied_text=("first", "second")[index],
            source_event_id=event,
            observed_at=T0 + timedelta(minutes=minute),
            observed_file_text=text,
        )

    other = f"sediment:read:v1:{'b' * 32}:2:present"
    early = [part(i, _READING, 0, "second") for i in range(2)]
    late = [part(i, other, 1, "first") for i in range(2)]
    for items in (early, early + late, early + [part(0, other, 0, "second")]):
        for order in (items, items[::-1]):
            scores = derive_edit_retention([decision], order, four_gram_containment)
            assert scores[decision.decision_id].edit_retention_score == 0.5
    for items in (
        early[:1],
        early + late[:1],
        [early[0], part(1, other, 0, "second")],
        [early[0], part(1, _READING, 0, "first")],
        [early[0], part(1, _READING, 1, "second")],
        [part(i, None, 0, "first") for i in range(2)],
    ):
        for order in (items, items[::-1]):
            result = derive_edit_retention_result(
                [decision], order, four_gram_containment
            )
            assert not result.derived
            assert result.skipped == {"incomplete_parts": 1}
