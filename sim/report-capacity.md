# Scoped operational report capacity

## Reproduce the comparison

Use the [disposable PostgreSQL 17 setup](capacity.md). Run the same driver
with the previous PR head and then the current packages. Use a descriptor
limit above 320 to measure the previous implementation's fork behavior.
The previous head exits nonzero after writing the results because nine
checks fail. Each run creates and drops 25 scratch databases.

```sh
base=$(mktemp -d)
git archive a951488 packages/core/sediment_core packages/derive/sediment_derive packages/export/sediment_export |
  tar -xf - -C "$base"
PYTHONPATH="$base/packages/core:$base/packages/derive:$base/packages/export" \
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
update planner statistics. Refresh `repositories` statistics after loading
the keys and before inserting Facts. With estimates from a one-row table,
PostgreSQL can scan every repository in the tenant for each lookup.
The regression test loads 50,001 distinct keys and measures rows examined
for 200 inserts using `EXPLAIN ANALYZE`. It allows up to three passes over
the keys regardless of runner speed. Unless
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
  Keys 1, 100 and 1,000 have known observation, commit and Session IDs.
  Returning only the first key fails both larger cases.
- `repeated` varies 1, 50 and 200 overlapping windows for one commit with
  5,002 observations. Both note probes check exact matches, base visits
  and intermediate rows. See `valid_notes` for the work budgets.
- `contexts` reuses an empty scoped context in historical merge retention
  and attribution share. Require two scored rows, two joins and one share.
- `one_day_calls` adds 50,001 calls in distinct unrelated Sessions exactly
  24 hours before cohort start. The regression checks the timestamp and
  Session count in PostgreSQL and compares both full payloads to the control.
- `unlinked_calls` adds 50,001 calls five days earlier from other Sessions.
  `future_calls` places them one second after the cutoff with a Push at the
  cutoff, inside the grace period.
- `unscored_baseline` adds a named current Push without a mirror to the
  inactive baseline case. It cannot produce a current share.
- `linked_revisions` adds 300 distinct fork heads to the selected PR with
  explicit CI membership. A separate test quarantines both attempts and
  requires a revision head for ancestry again.

## Report dependencies

| Entry point | Candidates and denominator | Supporting evidence and limits |
| --- | --- | --- |
| HTTP model and trailing CLI model | All visible call summaries in the cohort, including calls without attribution. CI counts each qualified commit once per model. | Selected call outputs for scoring. Selected Sessions' decisions, edits and commit observations through the cutoff. Historical call and tool alias witnesses precede attachment. The CLI trailing window includes the report instant. |
| Model attribution share and alerts | Agent-plausible commits per repository, including unattributed commits. The current window ends at the evidence cutoff and spans the rounded-up cohort duration. The previous 28 days form the baseline. | Current Pushes, baseline Pushes for repositories with a current share row, and notes on listed commits from Sessions with visible calls inside the corresponding git-notes scoring window. Scoring needs organization call activity in Jaccard windows. Only Sessions named by eligible notes need the longer lookback. Both stop at the cutoff. |
| HTTP lifecycle | Selected calls and explicit acceptances. Each progression stage, edit, Session, rework and merge panel keeps its own denominator. | Same Session evidence plus retry links. Pushes from cohort start minus grace until cohort end plus the longest scoring lookback, capped at the cutoff. Eligible merges in attributed repositories and revisions where CI membership leaves ancestry unresolved. Lock candidate bases for attribution. If selected merges or revisions require a fork, reacquire all locks in sorted order and repeat attribution before retention. |
| Both scoped reports | CI verdicts depend on attributed repository commits. Model diagnostics count declined sources, conflicting runs and ambiguous commits globally. Lifecycle exposes global repository source losses only. | Select run namespaces from qualified commits and read every visible attempt through cutoff, including contradictory siblings. Exclude raw CI during resolution. Model assembly hydrates exact emitted Facts. Derive counts run and commit skips over the ordered CI cursor. PostgreSQL counts missing slugs for lifecycle. |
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

PostgreSQL 17.12 on macOS ARM64, Python 3.12. Each pair compares `a951488`
with this revision. Timings are single observations including payload
serialization. Statements include snapshot setup. Returned rows include
server cursor batches and snapshot metadata. Examined rows estimate base
table visits from actual rows plus filtered and rechecked rows times loops.
This excludes bitmap index nodes, index entries and intermediate joins.
PostgreSQL rounds loop averages. EXPLAIN ANALYZE replays each read after
timing on the unchanged database. Peak RSS samples the Python process every
5 ms and at boundaries. It includes retained allocations from previous cases
and excludes PostgreSQL and Git.

Intermediate rows sum actual outputs times loops for plan nodes without
a relation name. They can count the same tuple at several stages. Temporary
blocks use the root of each replayed plan. The note checks use these work
estimates because matching output alone can conceal a large temporary join.

### Model

| Case | Statements | Returned | Examined | ms | Peak MiB | Result |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| candidate_forks | 32 → 33 | 62 → 62 | 755 → 757 | 106.62 → 104.5 | 120.0 → 110.3 | identical |
| ci | 32 → 33 | 59 → 59 | 100154 → 100155 | 235.5 → 220.38 | 116.1 → 108.7 | identical |
| collision | 32 → 33 | 59 → 59 | 156 → 157 | 131.64 → 89.26 | 114.1 → 106.4 | identical |
| control | 32 → 33 | 59 → 59 | 152 → 153 | 97.1 → 97.37 | 107.3 → 99.2 | identical |
| decisions | 32 → 33 | 59 → 59 | 152 → 153 | 103.67 → 97.74 | 117.8 → 111.0 | identical |
| distinct_repos | 32 → 33 | 59 → 59 | 100154 → 100155 | 228.76 → 221.02 | 118.0 → 111.1 | identical |
| edits | 32 → 33 | 59 → 59 | 152 → 153 | 116.66 → 96.16 | 118.0 → 111.0 | identical |
| forks | 32 → 33 | 59 → 59 | 100154 → 100155 | 111.98 → 134.18 | 118.2 → 111.2 | identical |
| future_calls | 28 → 33 | 47 → 60 | 50100 → 124 | 106.65 → 95.77 | 135.2 → 110.6 | refused → control |
| history | 29 → 29 | 57 → 57 | 73 → 73 | 85.8 → 90.37 | 114.3 → 106.8 | identical |
| inactive_baseline | 32 → 33 | 59 → 59 | 100154 → 100153 | 133.81 → 139.9 | 118.2 → 109.0 | identical |
| late_control | 28 → 28 | 46 → 46 | 117 → 117 | 68.45 → 61.21 | 111.0 → 103.5 | identical |
| late_push | 28 → 28 | 46 → 46 | 50117 → 50117 | 72.78 → 73.17 | 118.0 → 111.2 | identical |
| linked_revisions | 32 → 33 | 60 → 60 | 752 → 753 | 104.92 → 150.26 | 133.7 → 110.6 | identical |
| notes | 32 → 33 | 59 → 59 | 50153 → 50154 | 369.23 → 367.39 | 116.8 → 110.0 | identical |
| one_day_calls | 28 → 33 | 46 → 59 | 50097 → 118 | 153.04 → 149.02 | 99.6 → 100.0 | refused → control |
| push | 32 → 33 | 59 → 59 | 50153 → 50153 | 109.2 → 108.39 | 116.1 → 109.1 | identical |
| repos | 32 → 33 | 59 → 59 | 100154 → 100155 | 278.07 → 251.54 | 118.0 → 111.1 | identical |
| reuse | 29 → 29 | 57 → 57 | 73 → 73 | 90.82 → 72.29 | 114.6 → 107.2 | identical |
| same_commit | 32 → 33 | 59 → 59 | 100154 → 100155 | 382.53 → 458.32 | 118.2 → 111.2 | identical |
| unlinked_calls | 28 → 33 | 46 → 59 | 50097 → 118 | 108.82 → 104.07 | 136.3 → 110.6 | refused → control |
| unscored_baseline | 9 → 33 | 50027 → 61 | 50102 → 100155 | 988.62 → 315.66 | 182.9 → 110.6 | refused → control |

### Lifecycle

| Case | Statements | Returned | Examined | ms | Peak MiB | Result |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| candidate_forks | 27 → 27 | 44 → 44 | 715 → 715 | 358.07 → 347.34 | 120.0 → 110.6 | identical |
| ci | 27 → 27 | 41 → 41 | 50112 → 50112 | 378.13 → 304.29 | 116.1 → 108.7 | identical |
| collision | 27 → 27 | 42 → 42 | 117 → 117 | 346.71 → 332.03 | 114.3 → 106.8 | identical |
| control | 27 → 27 | 41 → 41 | 113 → 113 | 334.7 → 318.3 | 108.2 → 100.3 | identical |
| decisions | 27 → 27 | 41 → 41 | 113 → 113 | 463.33 → 328.55 | 117.8 → 111.0 | identical |
| distinct_repos | 27 → 27 | 41 → 41 | 50112 → 50112 | 414.19 → 330.66 | 118.0 → 111.1 | identical |
| edits | 27 → 27 | 41 → 41 | 113 → 113 | 420.39 → 314.55 | 118.0 → 111.0 | identical |
| forks | 27 → 27 | 41 → 41 | 100115 → 100115 | 352.76 → 430.75 | 118.2 → 111.2 | identical |
| future_calls | 27 → 27 | 42 → 42 | 92 → 92 | 369.67 → 327.16 | 134.3 → 110.6 | identical |
| history | 34 → 34 | 62 → 62 | 78 → 78 | 364.35 → 351.11 | 114.4 → 106.8 | identical |
| inactive_baseline | 27 → 27 | 41 → 41 | 50114 → 50114 | 349.32 → 358.39 | 118.2 → 109.0 | identical |
| late_control | 28 → 28 | 42 → 42 | 114 → 114 | 354.03 → 301.11 | 111.4 → 103.9 | identical |
| late_push | 28 → 28 | 42 → 42 | 50114 → 50114 | 360.93 → 332.1 | 118.0 → 111.2 | identical |
| linked_revisions | 39 → 27 | 946 → 42 | 1924 → 713 | 553.3 → 518.47 | 136.2 → 110.6 | identical |
| notes | 27 → 27 | 41 → 41 | 50114 → 50114 | 661.32 → 605.49 | 117.2 → 110.5 | identical |
| one_day_calls | 27 → 27 | 41 → 41 | 90 → 90 | 614.37 → 452.46 | 100.6 → 100.9 | identical |
| push | 27 → 27 | 41 → 41 | 50114 → 50114 | 391.33 → 314.4 | 116.1 → 109.1 | identical |
| repos | 27 → 27 | 41 → 41 | 50112 → 50112 | 396.3 → 337.69 | 118.0 → 111.1 | identical |
| reuse | 34 → 34 | 62 → 62 | 78 → 78 | 359.95 → 299.38 | 114.9 → 107.6 | identical |
| same_commit | 27 → 27 | 41 → 41 | 50114 → 50114 | 627.86 → 666.87 | 118.2 → 111.2 | identical |
| unlinked_calls | 27 → 27 | 41 → 41 | 90 → 90 | 368.18 → 346.59 | 136.3 → 110.6 | identical |
| unscored_baseline | 27 → 27 | 43 → 43 | 50116 → 50116 | 587.22 → 524.67 | 134.2 → 110.6 | identical |

### Historical context reuse

| Case | Statements | Returned | Examined | ms | Peak MiB | Result |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| retention | 12 → 23 | 31 → 49 | 73 → 100 | 10.87 → 322.15 | 134.3 → 110.6 | incorrect → expected |
| share | 4 → 16 | 3 → 22 | 1 → 28 | 2.91 → 36.58 | 134.3 → 110.6 | incorrect → expected |

### Distinct commits

| Case | Statements | Returned | Examined | ms | Peak MiB | Intermediate | Temp blocks | Result |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | 3 → 3 | 2 → 2 | 3 → 3 | 3.96 → 3.88 | 134.3 → 110.6 | 10 → 10 | 0 → 0 | identical |
| 100 | 3 → 3 | 3 → 3 | 102 → 102 | 3.76 → 3.07 | 134.3 → 110.6 | 314 → 314 | 0 → 0 | identical |
| 1000 | 3 → 3 | 4 → 4 | 50008 → 50008 | 22.12 → 20.07 | 134.5 → 110.8 | 53026 → 53026 | 0 → 0 | identical |

### One commit

| Case | Statements | Returned | Examined | ms | Peak MiB | Intermediate | Temp blocks | Result |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | 3 → 3 | 2 → 2 | 5014 → 5014 | 5.96 → 5.5 | 134.5 → 110.8 | 10022 → 10022 | 0 → 0 | identical |
| 50 | 3 → 3 | 2 → 2 | 5014 → 5014 | 63.1 → 3.23 | 134.5 → 110.8 | 500416 → 10022 | 1521 → 0 | identical |
| 200 | 3 → 3 | 2 → 2 | 5014 → 5014 | 266.84 → 3.22 | 134.5 → 110.8 | 2996815 → 10022 | 6087 → 0 | identical |

[Plans and payload hashes](report-plans.json.gz) retain earlier measurements
under `c70a086` and `fcd7b1f` where available. Those runs used earlier fixtures.
For example, run
`gzip -dc sim/report-plans.json.gz | jq '."repeated-200".after.plans'`.

All 44 report payloads match the fixed references. Both historical context
checks recovered their expected counts. The linked PR took one simultaneous
mirror lock, down from 301. All six note checks returned the exact expected
identities. At 200 windows the join produced 5,002 rows, down from 1,000,400.

Deferring baseline selection adds one statement to the model control.
For the unscored repository, the earlier refusal stopped before completing
diagnostics. Completing the report examines 100,155 rows while returning 61.
The time to restore historical context includes the previously omitted work.

### Remaining work

- A heavily observed commit still requires checking eligible Session activity.
  Measure disjoint windows and many eligible Sessions before adding indexes.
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
