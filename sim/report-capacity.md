# Scoped operational report capacity

## Reproduce the comparison

Use the [disposable PostgreSQL 17 setup](capacity.md). Run the same driver
with the original core and export packages first, then the current packages.
The original exits nonzero after writing all results because it refuses
eight reports. Each run creates and drops eight scratch databases.

```sh
base=$(mktemp -d)
git archive c70a086 packages/core/sediment_core packages/export/sediment_export |
  tar -xf - -C "$base"
PYTHONPATH="$base/packages/core:$base/packages/export" \
  uv run python -m sim.report_capacity /tmp/before-523
uv run python -m sim.report_capacity /tmp/after-523
```

Each database has ten calls in one Session, two decisions, a Git Push, a
Session-to-commit observation and a failed CI attempt followed by a pass.
The calls start at 2025-01-01 UTC. Selection ends an hour later. The second
attempt arrives two hours after the start, before the next midnight cutoff.
A prior Session supplies an unrelated call. In the collision case it instead
claims the accepted call's alias through a tool invocation.

Each growth case adds 50,001 rows 60 days earlier with PostgreSQL
`generate_series` and updates planner statistics. These inserts exercise
reads only. The repository case distributes CI over 100 other identities.
The notes case uses different commits in the selected repository. The
combined PostgreSQL regression also adds 50,001 earlier calls.

## Report dependencies

| Entry point | Candidates and denominator | Supporting evidence and limits |
| --- | --- | --- |
| HTTP model and trailing CLI model | All visible call summaries in the cohort, including calls without attribution. CI counts each qualified commit once per model. | Selected call outputs for scoring. Selected Sessions' decisions, edits and commit observations through the cutoff. Historical call and tool alias witnesses precede attachment. The CLI trailing window includes the report instant. |
| Model attribution share and alerts | Agent-plausible commits per repository, including unattributed commits. The loader includes 30 days before cohort start for baseline selection. | Pushes through the cutoff and all Sessions' notes on listed mirror commits. Scoring needs organization call activity within Policy windows, including outside the selected Sessions. |
| HTTP lifecycle | Selected calls and explicit acceptances. Each progression stage, edit, Session, rework and merge panel keeps its own denominator. | Same Session evidence plus retry links. Pushes from cohort start minus grace through cutoff. Eligible merges in attributed repositories and revisions of those qualified PRs. Mirror file and diff data support retention. |
| Both scoped reports | CI verdicts depend on attributed repository commits. Model diagnostics count declined sources, conflicting runs and ambiguous commits globally. Lifecycle exposes global repository source losses only. | Select run namespaces from qualified commits and read every visible attempt through cutoff, including contradictory siblings. Exclude raw CI during resolution. Model assembly hydrates exact emitted Facts. PostgreSQL computes global counts. |
| Compute | Allocation capture in the cohort selects Sessions. Session timing requires their allocation history through cutoff and all visible call summaries. | No message bodies, Git or CI. The initial allocation cap uses the scope limit. Session summary filters batch 30,000 keys. Follow-up Session populations can still grow. |
| Merge retention and CLI lifecycle without scope | Complete attribution and merge populations through the boundary. Merge retention has no cohort parameter. | Pull requests, revisions, CI and Git evidence. Explicit acceptance uses all identities and decisions, each capped at 50,000 in merge retention. |
| Historical model and abandonment | All eligible calls and accepted Sessions, including decision-only Sessions in the historical audit. | Historical model streams acceptance for Sessions without visible calls. Full repository and CI populations remain subject to their limits. |
| Standalone attribution share | Each repository's latest Push anchors its own current and preceding windows. Old repositories remain candidates. | Full Push discovery, repository context, notes and Policy-window scoring. No explicit call cohort. |
| Recovery yield and dataset diagnostics | All failed CI runs or the selected training recipe's population. | Recovery uses Git repair evidence. Dataset diagnostics use training dependencies tracked in #521. Neither takes an operational cohort. |

The HTTP routes use half-open call windows, one repeatable Fact snapshot
and a 64 MiB response ceiling. Quarantine visibility applies before
selection. The API call limit and supporting population limits remain
50,000. A report call carries output messages without prompts or raw
capture data. The projection budget is 64 MiB per call and 256 MiB total.
Fate requires applied and observed edit text. Repository filters accept
15,000 qualified keys per query. Name and claim witnesses, rename states,
selected sources and source Push proofs preserve repository identity across
renames. Distinct witness populations still have a 50,000 limit.

## Measurements

PostgreSQL 17.12 on macOS arm64, Python 3.12. Each cell shows the original
then the scoped implementation. Each time is one observation with canonical
payload serialization. SQLAlchemy statements include snapshot setup. Result
rows include server cursor batches. Examined rows estimate base table visits
from actual rows plus filtered and rechecked rows times loops, excluding
bitmap index nodes. PostgreSQL rounds loop averages. This omits index entries
and intermediate joins. Plans replay reads with EXPLAIN ANALYZE after timing
against the unchanged database. Peak RSS samples the Python process every
5 ms and at boundaries, includes retained allocations from previous cases
and excludes PostgreSQL and Git.

### Original regression

The [#527 measurements](baseline.md) are unchanged. Local reruns of
`uv run python -m sim.capacity --profile regression --output before.json`
and the same command with `after.json` both verified. The after run shared
the machine with tests on a separate cluster. Other workloads on this
host can affect timing. Neither experiment establishes a latency trend.

| Calls | Statements | Returned | ms | Sampled peak MiB |
| --- | ---: | ---: | ---: | ---: |
| 10 | 28 → 28 | 49 → 50 | 86.63 → 80.64 | 131.2 → 115.7 |
| 50,061 | 28 → 28 | 99 → 100 | 98.01 → 84.68 | 147.9 → 107.4 |

The independent driver below uses a shorter call cohort, a later evidence
cutoff and an explicit CI retry. Its control cost increased by 6.70 ms for
model and 2.75 ms for lifecycle in this run. The model now makes two more
statements when CI is present. Treat these as single samples. The combined
PostgreSQL regression also exercises the alias collision at scale.

### Model report

| History | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| control | 29 → 31 | 55 → 56 | 131 → 137 | 74.78 → 81.48 | 98.2 → 98.7 | identical |
| collision | 29 → 31 | 55 → 56 | 135 → 141 | 73.77 → 81.02 | 101.7 → 102.2 | identical |
| decisions | 29 → 31 | 55 → 56 | 131 → 137 | 72.83 → 77.19 | 119.9 → 106.6 | identical |
| edits | 29 → 31 | 55 → 56 | 131 → 137 | 94.79 → 75.23 | 120.0 → 107.6 | identical |
| push | 3 → 31 | 50002 → 57 | 50001 → 50138 | 553.71 → 264.01 | 135.5 → 105.8 | refused → control |
| notes | 5 → 31 | 50002 → 56 | 50001 → 50138 | 628.41 → 348.18 | 139.5 → 105.8 | refused → control |
| ci | 4 → 31 | 50002 → 57 | 50001 → 100139 | 609.18 → 370.96 | 135.4 → 104.6 | refused → control |
| repos | 4 → 31 | 50002 → 156 | 50001 → 100139 | 579.18 → 304.0 | 137.5 → 107.7 | refused → control |

### Lifecycle report

| History | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| control | 27 → 27 | 40 → 38 | 107 → 110 | 41.36 → 44.11 | 98.9 → 99.5 | identical |
| collision | 27 → 27 | 41 → 39 | 111 → 114 | 39.95 → 41.26 | 102.0 → 102.5 | identical |
| decisions | 27 → 27 | 40 → 38 | 107 → 110 | 40.71 → 41.87 | 120.0 → 106.9 | identical |
| edits | 27 → 27 | 40 → 38 | 107 → 110 | 41.81 → 39.65 | 120.0 → 107.6 | identical |
| push | 3 → 27 | 50002 → 39 | 50001 → 50111 | 570.47 → 193.19 | 134.5 → 105.8 | refused → control |
| notes | 5 → 27 | 50002 → 38 | 50001 → 50111 | 644.36 → 335.71 | 138.8 → 105.8 | refused → control |
| ci | 4 → 27 | 50002 → 39 | 50001 → 50109 | 575.23 → 201.14 | 135.1 → 105.0 | refused → control |
| repos | 4 → 27 | 50002 → 138 | 50001 → 50109 | 571.07 → 154.8 | 136.0 → 107.7 | refused → control |

Compare [all EXPLAIN ANALYZE plans and SHA-256 digests](report-plans.json.gz).
For example, run
`gzip -dc sim/report-plans.json.gz | jq '."ci-model".after.plans'`.
The driver hashes sorted JSON including coverage, skips, Provenance and
denominators. Every successful original payload matches its replacement.
Every previous refusal was a repository identity overflow. Each replacement
matches the original ten-call control. Collision results match their separate
original control, which declines the ambiguous decision.

### Remaining work

- The Session index removes a second sequential scan of 50,001 unrelated
  observations. Compact repository witnesses still visit eligible history
  to establish names, competing claims and source Push availability. The
  repository case transfers one additional witness per distinct identity.
  Profile this query next, especially the observation-to-Push join. Preserve
  all competing claims when evaluating narrower witness queries.
- Global CI loss counts still require work proportional to history. The
  model groups runs and then qualified commits. Lifecycle only needs the
  count of CI sources without a slug. Keep SQL and the pure resolver under
  differential tests when changing CI run identity or verdict selection.
- A genuinely large selected Session, attribution window, PR population or
  witness set can still hit the existing limits. Preserve explicit refusals.
  Measure full-history operators separately before changing their contracts.
