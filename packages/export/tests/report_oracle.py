# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reference rules for explicit decisions without commit observations.

One Fact gets one vote per alias. Resolve uniqueness across all candidates
before checking ownership. Only Rollouts start with a single Session.
Report windows restrict rows, never the alias search. History accounts for
every visible decision Session, bounded reports only for cohort Sessions.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sediment_core import DeveloperDecision, InferenceCall, ToolCallPart

AS_OF = datetime(2026, 10, 1, tzinfo=UTC)
END = AS_OF - timedelta(days=1)
START = END - timedelta(days=1)


def attachments(calls: list[InferenceCall], decisions: list[DeveloperDecision]):
    attached = {}
    skipped = Counter()
    for decision in sorted(decisions, key=lambda d: (d.occurred_at, d.decision_id)):
        key = decision.call_id
        if key is None:
            skipped["missing_decision_call_id"] += 1
            continue
        owners = [
            call
            for call in calls
            if call.model_call_id == key
            or any(
                isinstance(part, ToolCallPart) and part.id == key
                for message in call.output_messages
                for part in message.parts
            )
        ]
        if not owners:
            skipped["unmatched_decision_call_id"] += 1
        elif len(owners) != 1:
            skipped["ambiguous_decision_call_id"] += 1
        elif owners[0].org_id != decision.org_id:
            skipped["decision_org_mismatch"] += 1
        elif owners[0].session_id != decision.session_id:
            skipped["decision_session_mismatch"] += 1
        else:
            attached.setdefault(owners[0].inference_call_id, []).append(decision)
    return attached, skipped


@dataclass(frozen=True)
class Evidence:
    call_ids: list[str]
    rows: list[tuple[str, int, int, int]]
    session_skips: dict[str, int]


def report(calls, decisions, *, bounded: bool) -> Evidence:
    """Read visible Facts for acme. Each fixture call has its own model."""
    history = [c for c in calls if c.org_id == "acme" and c.observed_at <= AS_OF]
    cohort = [c for c in history if not bounded or START <= c.observed_at < END]
    sessions = {c.session_id for c in cohort}
    eligible = [
        d
        for d in decisions
        if d.org_id == "acme"
        and d.captured_at <= AS_OF
        and (not bounded or d.session_id in sessions)
    ]
    attached, _ = attachments(history, eligible)
    rows = []
    for call in cohort:
        votes = attached.get(call.inference_call_id, [])
        accepts = sum(d.accepted for d in votes)
        rows.append((call.model, 1, accepts, len(votes) - accepts))

    accepted = {d.session_id for d in eligible if d.accepted}
    skips = Counter(
        "session_commit_unobserved" if session in accepted else "no_accepted_decision"
        for session in {d.session_id for d in eligible}
    )
    return Evidence(
        sorted(c.inference_call_id for c in cohort), sorted(rows), dict(skips)
    )
