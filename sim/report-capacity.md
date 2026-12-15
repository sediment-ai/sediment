# Scoped operational report capacity

## Reproduce the comparison

Use the [disposable PostgreSQL 17 setup](capacity.md). Run the same driver
with the previous PR head and then the current packages. Use a descriptor
limit above 320 to measure the previous implementation's fork behavior.
The previous head exits nonzero after writing the results because five
checks fail. Each run creates and drops 18 scratch databases.

```sh
base=$(mktemp -d)
git archive fcd7b1f packages/core/sediment_core packages/export/sediment_export |
  tar -xf - -C "$base"
PYTHONPATH="$base/packages/core:$base/packages/export" \
  uv run python -m sim.report_capacity /tmp/before-523
uv run python -m sim.report_capacity /tmp/after-523
```

Each database has ten calls in one Session, two decisions, a Git Push, a
Session-to-commit observation, a PR merge and a failed CI attempt followed
by a pass on the same PR.
The calls start at 2025-01-01 UTC. Selection ends an hour later. The second
attempt arrives two hours after the start, before the next midnight cutoff.
A prior Session supplies an unrelated call. In the collision case it instead
claims the accepted call's alias through a tool invocation.

[Reference hashes](report-reference.json) come from the original `c70a086`
core and export packages on the control, late control, collision and
historical fixtures. Each hash covers the full sorted JSON payload
before growing history. The driver never regenerates those expectations.
The model check requires one linked commit and a pass even when an alias
collision removes the explicit acceptance. The lifecycle check requires
one CI-linked accepted call and one pass. Both lifecycle counts must
be zero for the collision case. The regression test also
checks the accepted call's PR membership and both attributed file candidates.

Most growth cases add 50,001 rows with PostgreSQL `generate_series` and
update planner statistics. These inserts exercise reads only. Unless
otherwise specified, the rows precede the cohort by 60 days.

- `ci`, `push`, `decisions` and `edits` vary one Fact population at a time.
  The combined regression test also adds 50,001 earlier calls.
- `repos` distributes CI over 100 other repositories. `distinct_repos` uses
  a different repository for every outcome.
- `notes` uses different commits in the selected repository. `same_commit`
  adds observations at cohort start for other Sessions on the selected
  commit. Those Sessions have no call in its scoring window.
- `forks` adds unrelated PR revisions with distinct head repositories.
- `late_control` moves the evidence cutoff to day 60. `late_push` uses that
  cutoff and adds Pushes on day 15, between attribution and share windows.
- `inactive_baseline` adds 50,001 Pushes ten days before the cohort in a
  repository with no current activity.
- `candidate_forks` adds one in-window Push in a second repository without
  attributed work and 300 historical merges with separate fork heads.
- `history` runs unscoped reports. `reuse` passes those same reports the
  context from an empty scoped cohort at the same cutoff.
- `overlap` probes the note query directly. It adds 2,000 calls from other
  Sessions to the ten calls in the scoring interval and grows the number of
  overlapping commit windows from one to 1,000 against 50,001 unrelated notes.
  No qualifying observation exists. The driver rejects work exceeding ten
  visits per input row to catch repeated scans without a timing threshold.

## Report dependencies

| Entry point | Candidates and denominator | Supporting evidence and limits |
| --- | --- | --- |
| HTTP model and trailing CLI model | All visible call summaries in the cohort, including calls without attribution. CI counts each qualified commit once per model. | Selected call outputs for scoring. Selected Sessions' decisions, edits and commit observations through the cutoff. Historical call and tool alias witnesses precede attachment. The CLI trailing window includes the report instant. |
| Model attribution share and alerts | Agent-plausible commits per repository, including unattributed commits. The current window ends at the evidence cutoff and spans the rounded-up cohort duration. The previous 28 days form the baseline. | Current Pushes, baseline Pushes for repositories with a named current Push, and notes on listed commits from Sessions with visible calls inside the corresponding git-notes scoring window. Scoring needs organization call activity within Policy windows, including outside the selected Sessions. |
| HTTP lifecycle | Selected calls and explicit acceptances. Each progression stage, edit, Session, rework and merge panel keeps its own denominator. | Same Session evidence plus retry links. Pushes from cohort start minus grace until cohort end plus the longest scoring lookback, capped at the cutoff. Eligible merges in attributed repositories and revisions of those qualified PRs. Lock candidate bases for attribution. If selected merges or revisions require a fork, reacquire all locks in sorted order and repeat attribution before retention. |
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
renames. Load names for selected identities and competing claims for those
names, including historical aliases. A supplied repository context must match
the organization and cutoff. Each report rebuilds source proofs within its
own snapshot so a previous cohort cannot hide a retry or a quarantine.
Distinct witness populations still have a 50,000 limit. Missing Push names
outside scoring windows still count toward the original skip diagnostics.

## Measurements

PostgreSQL 17.12 on macOS ARM64, Python 3.12. Each pair compares `fcd7b1f`
with this revision. Timings are single observations including payload
serialization. Statements include snapshot setup. Returned rows include
server cursor batches and snapshot metadata. Examined rows estimate base
table visits from actual rows plus filtered and rechecked rows times loops.
This excludes bitmap index nodes, index entries and intermediate joins.
PostgreSQL rounds loop averages. EXPLAIN ANALYZE replays each read after
timing on the unchanged database. Peak RSS samples the Python process every
5 ms and at boundaries. It includes retained allocations from previous cases
and excludes PostgreSQL and Git.

### Model report

| History | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| control | 32 → 32 | 59 → 59 | 141 → 152 | 80.2 → 77.53 | 106.2 → 98.8 | identical |
| collision | 32 → 32 | 59 → 59 | 145 → 156 | 77.14 → 76.81 | 113.6 → 104.9 | identical |
| history | 29 → 29 | 57 → 57 | 73 → 73 | 66.18 → 62.98 | 113.8 → 105.2 | identical |
| reuse | 20 → 29 | 49 → 57 | 65 → 73 | 60.52 → 58.84 | 113.9 → 105.4 | incorrect → control |
| decisions | 32 → 32 | 59 → 59 | 141 → 152 | 78.19 → 73.21 | 116.1 → 109.7 | identical |
| edits | 32 → 32 | 59 → 59 | 141 → 152 | 75.55 → 79.8 | 116.1 → 109.7 | identical |
| push | 32 → 32 | 59 → 59 | 50141 → 50152 | 88.28 → 80.49 | 116.0 → 107.9 | identical |
| notes | 32 → 32 | 59 → 59 | 50152 → 50153 | 336.67 → 336.75 | 116.1 → 108.8 | identical |
| ci | 32 → 32 | 59 → 59 | 100143 → 100154 | 214.33 → 194.94 | 115.2 → 107.0 | identical |
| repos | 32 → 32 | 59 → 59 | 100143 → 100154 | 198.43 → 206.59 | 117.1 → 109.9 | identical |
| distinct_repos | 32 → 32 | 59 → 59 | 100143 → 100154 | 180.35 → 161.45 | 117.9 → 110.0 | identical |
| late_control | 30 → 28 | 47 → 46 | 119 → 117 | 54.22 → 49.3 | 110.7 → 102.1 | identical |
| late_push | 30 → 28 | 47 → 46 | 50117 → 50117 | 63.01 → 55.63 | 117.9 → 110.0 | identical |
| same_commit | 32 → 32 | 59 → 59 | 50152 → 100154 | 355.72 → 353.35 | 118.0 → 110.0 | identical |
| forks | 32 → 32 | 59 → 59 | 100143 → 100154 | 97.56 → 86.17 | 118.0 → 110.0 | identical |
| inactive_baseline | 10 → 32 | 50028 → 59 | 50098 → 100154 | 751.36 → 114.21 | 191.4 → 110.0 | refused → control |
| candidate_forks | 32 → 32 | 62 → 62 | 744 → 755 | 83.33 → 73.18 | 144.5 → 110.1 | identical |

### Lifecycle report

| History | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| control | 28 → 27 | 42 → 41 | 114 → 113 | 264.76 → 246.7 | 107.1 → 99.7 | identical |
| collision | 28 → 27 | 43 → 42 | 118 → 117 | 300.25 → 273.96 | 113.8 → 105.2 | identical |
| history | 34 → 34 | 62 → 62 | 78 → 78 | 277.22 → 265.67 | 113.9 → 105.3 | identical |
| reuse | 26 → 34 | 56 → 62 | 72 → 78 | 41.56 → 239.37 | 114.0 → 105.8 | incorrect → control |
| decisions | 28 → 27 | 42 → 41 | 114 → 113 | 266.75 → 237.04 | 116.1 → 109.7 | identical |
| edits | 28 → 27 | 42 → 41 | 114 → 113 | 255.76 → 234.25 | 116.1 → 109.7 | identical |
| push | 28 → 27 | 42 → 41 | 50115 → 50114 | 269.27 → 255.62 | 116.0 → 108.0 | identical |
| notes | 28 → 27 | 42 → 41 | 50115 → 50114 | 503.67 → 516.84 | 116.1 → 109.3 | identical |
| ci | 28 → 27 | 42 → 41 | 50113 → 50112 | 317.65 → 251.92 | 115.2 → 107.0 | identical |
| repos | 28 → 27 | 42 → 41 | 50113 → 50112 | 350.32 → 275.16 | 117.6 → 109.9 | identical |
| distinct_repos | 28 → 27 | 42 → 41 | 50113 → 50112 | 341.4 → 236.91 | 117.9 → 110.0 | identical |
| late_control | 29 → 28 | 43 → 42 | 115 → 114 | 271.83 → 253.17 | 111.1 → 102.5 | identical |
| late_push | 29 → 28 | 43 → 42 | 50115 → 50114 | 298.75 → 235.0 | 117.9 → 110.0 | identical |
| same_commit | 28 → 27 | 42 → 41 | 50115 → 50114 | 517.21 → 556.33 | 118.0 → 110.0 | identical |
| forks | 28 → 27 | 42 → 41 | 100117 → 100115 | 300.7 → 251.37 | 118.0 → 110.0 | identical |
| inactive_baseline | 28 → 27 | 42 → 41 | 50115 → 50114 | 324.68 → 259.75 | 142.6 → 110.0 | identical |
| candidate_forks | 28 → 27 | 345 → 44 | 1016 → 715 | 316.0 → 229.27 | 145.7 → 110.1 | identical |

### Overlapping note windows

| Windows | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | 3 → 3 | 1 → 1 | 2010 → 0 | 7.62 → 3.31 | 144.7 → 111.9 | identical |
| 100 | 3 → 3 | 1 → 1 | 251002 → 100 | 167.19 → 2.99 | 144.7 → 111.9 | identical |
| 1000 | 3 → 3 | 1 → 1 | 2060002 → 50002 | 2086.5 → 18.33 | 144.8 → 112.0 | identical |

[Plans and payload hashes](report-plans.json.gz) include the original
`c70a086` measurements for the 26 earlier cases. For example, run
`gzip -dc sim/report-plans.json.gz | jq '."overlap-1000".after.plans'`.

All 34 report payloads match the appropriate original reference. Both
historical reports regained the missing passing retry. The candidate fork
case dropped from 302 to two simultaneous mirror locks, with only one
repository needed by retention. The overlapping-window probes all returned
zero notes. PostgreSQL now matches observation keys before checking visible
Session activity. The temporary query result lasts for one statement.

### Remaining work

- The same-commit workload still requires checking note edges and historical
  source proofs. Profile those reads on larger repositories before adding
  indexes. Bound the cost of repeated windows on one heavily observed commit
  if that pattern appears in production.
- PostgreSQL still examines historical names and competing claims. The two
  PR roles can scan revisions twice. Compare potential indexes against their
  write cost. Baseline-only Pushes still contribute to missing-name counts.
- Global CI loss counts still require work proportional to history. The
  model groups runs and then qualified commits. Lifecycle only needs the
  count of CI sources without a slug. Keep SQL and the pure resolver under
  differential tests when changing CI run identity or verdict selection.
- A genuinely large selected Session, attribution window, PR population or
  witness set can still hit the existing limits. Preserve explicit refusals.
  Measure full-history operators separately before changing their contracts.
