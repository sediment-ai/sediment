# Simulation and capture checks

For PostgreSQL storage, capture cost and scoped export measurements, see
[the agent capacity benchmark](capacity.md), [baseline](baseline.md) and
[concurrent PostgreSQL qualification](enterprise.md).

A synthetic development history, run through the real Sediment pipeline,
with the expected answers written down in advance. It answers one
question: does the pipeline produce the Attributions, pairs, and exports
it should, against known ground truth?

**Scenarios** (`scenarios.py`) replay scripted traffic through the real
pipeline in-process: API → Facts → Derivations → exports, against an
isolated migrated PostgreSQL database. `gen_repo.py` deterministically
generates the synthetic repo (simcorp-billing: near-duplicate modules, a
renamed subtree, a vendored directory, five red→green executable pairs —
same bytes, same SHAs, every run). Each scenario appends the expected
outcome to a ground-truth manifest and asserts exact counts.
`precision_report.py` scores notes/token_similarity Attribution precision and
recall against that manifest and exits nonzero below the pinned floors.
This suite runs in CI in a few minutes.

What it proves: the pipeline is correct against known ground truth, and
regressions surface as a red scenario or a breached precision floor in
ordinary CI. What it cannot prove: real-repo performance — the sim's
vocabulary separation is designed, a real codebase's near-duplicates are
nastier. Sim precision is a mechanics check, not the exam.

## Run it

Scenario suite + precision floors (what CI runs):

```bash
uv run pytest sim/tests -q
```

The precision report standalone (both axes + the threshold sweep):

```bash
uv run python sim/precision_report.py
```

Regenerate the sim repo alone:

```bash
uv run python sim/gen_repo.py --out /tmp/sim
```

Conventions this suite holds to (ADR 0001 — Facts, not derived state):
Facts enter **only** through
the ingest doors; reads go only through `FactStore` and the public
`sediment_derive` / `sediment_export` APIs; no direct database writes;
fixed seeds and injected timestamps throughout. Every wire shape is
parameterized from the wire-verified fixtures in
`packages/capture/tests/fixtures` — never invented — and notes stamps
use the stamper's exact format. Synthetic CI definitions have distinct stable
provider IDs in both workflow identity fields. Reordering deliveries or retrying
a run preserves its definition; display names don't substitute for that ID.
