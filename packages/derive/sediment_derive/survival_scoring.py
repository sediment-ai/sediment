# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Edit retention scorers for comparing applied edit text with a later observation.

**Two shapes, one valid scorer for each.**
``EditObservation``'s ``(applied_text, observed_file_text)`` pairs come in two shapes:
``Write`` pairs are whole-file-vs-whole-file, but Claude Code's dominant tool
call, ``Edit``, produces a **snippet-vs-whole-file** pair — ``applied_text``
is the small edited region (``new_string``), and ``observed_file_text`` is the
entire file at session end. A *symmetric* similarity score (one that normalizes by the
combined size of both strings) is structurally wrong for that shape: a
snippet that survives 100% intact inside a large file still scores near zero,
because the file's unrelated bulk swamps the denominator. The original
recommendation (``four_gram_survival``, below) was benchmarked only on
whole-file-vs-whole-file synthetic cases and never caught this.

``four_gram_containment`` is the scorer this module actually recommends for
``EditObservation``'s scorer seam — a *directional* score answering "what
fraction of ``applied_text`` remained inside ``observed_file_text``," invariant
to how much unrelated content the observed file carries. ``four_gram_survival`` (Copilot's own
``compute4GramTextSimilarity``, symmetric multiset overlap) is kept only for
cross-harness fidelity reference against Copilot's real signal — do not use it
to score an ``Edit`` pair.

``edit_distance_survival`` (normalized Levenshtein, also symmetric, also
broken on the snippet-vs-file shape) was dropped rather than restated as a
containment variant: a containment-shaped edit-distance needs windowed or
banded alignment to stay performant, and this scorer runs server-side, at
derive time, over the org's *entire* history — a full DP over two 256 KiB
strings (the size cap) is ~7*10^10 cells, infeasible. ``four_gram_containment``
is linear in the combined length of both strings.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable

from sediment_core import (
    AgentHarness,
    EditContextCoverage,
    EditObservation,
    EditOperation,
)


_FOUR_GRAM_SIZE = 4
RETENTION_SCORER_VERSION = "3"


def reading_evidence(item: EditObservation) -> tuple[int, bool] | None:
    """Return declared part count and file presence for a dated client reading."""
    if item.observed_at is None or not item.source_event_id:
        return None
    match = re.fullmatch(
        r"sediment:read:v1:[0-9a-f]{32}:([1-9][0-9]{0,18}):(present|missing)",
        item.source_event_id,
    )
    if not match:
        return None
    return int(match[1]), match[2] == "present"


def _deletion_score(item: EditObservation) -> float | None:
    """Compare the two possible states at one known site, including file edges."""
    before, after, removed = item.context_before, item.context_after, item.removed_text
    if (
        item.applied_text
        or not removed
        or item.context_coverage is not EditContextCoverage.COMPLETE
        or before is None
        or after is None
    ):
        return None

    observed = item.observed_file_text
    retained = before + after
    restored = before + removed + after
    # Complete context can prove the entire state, even for a whole-file removal.
    if observed == retained:
        return 1.0
    if observed == restored:
        return 0.0

    # Unrelated additions outside the anchors are harmless. An empty side
    # denotes a file edge, never a wildcard. Count overlapping sites too.
    if not before or not after:
        return None
    matches = []
    for state, score in ((retained, 1.0), (restored, 0.0)):
        start = observed.find(state)
        if start != -1:
            if observed.find(state, start + 1) != -1:
                return None
            matches.append(score)
    return matches[0] if len(matches) == 1 else None


def score_edit(
    item: EditObservation, scorer: Callable[[str, str], float]
) -> float | None:
    """Score one snapshot. Unknown evidence cannot contribute a part score."""
    if any(
        change.location != "/raw" and not change.location.startswith("/raw/")
        for change in item.ingest_transformations
    ):
        return None
    if item.operation is EditOperation.DELETE:
        return _deletion_score(item)
    if not item.applied_text:
        if (item.agent_harness, item.tool_name) not in (
            (AgentHarness.CLAUDE_CODE, "Write"),
            (AgentHarness.PI, "write"),
        ) or item.operation not in (EditOperation.REPLACE, EditOperation.CREATE):
            return None
        if item.observed_file_text:
            return 0.0
        # Older clients represented both absent and empty files as "".
        return 1.0 if reading_evidence(item) == (1, True) else None
    return scorer(item.applied_text, item.observed_file_text)


def four_gram_containment(applied_text: str, observed_file_text: str) -> float:
    """The fraction of ``applied_text`` character 4-grams (by multiplicity)
    found in ``observed_file_text`` — the recommended edit-observation scorer.

    For each 4-gram in ``applied_text``, count how many times it recurs in
    ``observed_file_text``, capped at the applied text's own count for that gram
    (so extra occurrences elsewhere never over-credit); sum across all applied
    text grams and divide by the applied text's total gram count. This is
    directional — normalizing only by applied text size — so a snippet
    that survives verbatim inside a much larger file scores close to 1.0,
    regardless of how much unrelated content surrounds it. Compare
    ``four_gram_survival`` below, which is symmetric and fails exactly this
    case.

    An empty whole-file write matches only an empty file. Call
    ``score_edit`` for typed observations so deletions never take this path.
    Short snippets use exact substring containment.
    """
    if not applied_text:
        return float(observed_file_text == "")
    if not observed_file_text:
        return 0.0

    n = _FOUR_GRAM_SIZE
    if len(applied_text) < n:
        return 1.0 if applied_text in observed_file_text else 0.0

    applied_grams = _character_ngrams(applied_text, n)
    total = sum(applied_grams.values())
    if len(observed_file_text) < n:
        return 0.0
    observed_grams = _character_ngrams(observed_file_text, n)
    matched = sum(
        min(count, observed_grams.get(gram, 0)) for gram, count in applied_grams.items()
    )
    return matched / total


def four_gram_survival(applied_text: str, observed_file_text: str) -> float:
    """Return Copilot-compatible raw character four-gram similarity.

    **Symmetric — do not use this to score an ``Edit`` pair** (snippet vs.
    whole file); see the module docstring and ``four_gram_containment``
    above. Kept only so Copilot's own signal can be reproduced exactly for
    cross-harness fidelity comparisons (the pinning test against Copilot's
    real ``'hello'``->``'Hello'`` case stays meaningful for that purpose).

    Copilot's helper builds counted substring 4-grams for both strings, sums
    the absolute count differences per gram, and returns:

    ``(total_grams - different_grams) / total_grams``

    where ``total_grams`` is the number of 4-grams in both strings. This is a
    symmetric multiset overlap score, not token-set Jaccard. Strings shorter
    than four characters match Copilot's edge case exactly: 1.0 when identical,
    otherwise 0.0.
    """
    n = _FOUR_GRAM_SIZE
    if len(applied_text) < n or len(observed_file_text) < n:
        return 1.0 if applied_text == observed_file_text else 0.0

    applied_grams = _character_ngrams(applied_text, n)
    observed_grams = _character_ngrams(observed_file_text, n)
    total_gram_count = sum(applied_grams.values()) + sum(observed_grams.values())
    different_gram_count = sum(
        abs(applied_grams[gram] - observed_grams[gram])
        for gram in applied_grams.keys() | observed_grams.keys()
    )
    equal_gram_count = total_gram_count - different_gram_count
    return equal_gram_count / total_gram_count


def _character_ngrams(text: str, size: int) -> Counter[str]:
    return Counter(text[i : i + size] for i in range(len(text) - size + 1))
