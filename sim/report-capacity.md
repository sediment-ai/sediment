# Scoped operational report capacity

## Reproduce the comparison

Use the [disposable PostgreSQL 17 setup](capacity.md). Run the same driver
with the original core and export packages first, then the current packages.
The original exits nonzero after writing all results because it refuses
16 reports. Each run creates and drops 13 scratch databases.

```sh
base=$(mktemp -d)
git archive c70a086 packages/core/sediment_core packages/export/sediment_export |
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

The lifecycle check requires one CI-linked accepted call and one pass.
Both counts must be zero for the collision case. The regression test also
checks the accepted call's PR membership and both attributed file candidates.

Each growth case adds 50,001 rows with PostgreSQL `generate_series` and
updates planner statistics. These inserts exercise reads only. Unless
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

## Report dependencies

| Entry point | Candidates and denominator | Supporting evidence and limits |
| --- | --- | --- |
| HTTP model and trailing CLI model | All visible call summaries in the cohort, including calls without attribution. CI counts each qualified commit once per model. | Selected call outputs for scoring. Selected Sessions' decisions, edits and commit observations through the cutoff. Historical call and tool alias witnesses precede attachment. The CLI trailing window includes the report instant. |
| Model attribution share and alerts | Agent-plausible commits per repository, including unattributed commits. The current window ends at the evidence cutoff and spans the rounded-up cohort duration. The previous 28 days form the baseline. | Pushes in either window and notes on listed commits from Sessions with visible calls inside the corresponding git-notes scoring window. Scoring needs organization call activity within Policy windows, including outside the selected Sessions. |
| HTTP lifecycle | Selected calls and explicit acceptances. Each progression stage, edit, Session, rework and merge panel keeps its own denominator. | Same Session evidence plus retry links. Pushes from cohort start minus grace until cohort end plus the longest scoring lookback, capped at the cutoff. Eligible merges in attributed repositories and revisions of those qualified PRs. Lock candidate bases and heads of eligible merges and their revisions before reading mirror files and diffs. |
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

### Model report

| History | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| control | 29 → 32 | 57 → 59 | 133 → 141 | 173.41 → 209.33 | 106.1 → 99.6 | identical |
| collision | 29 → 32 | 57 → 59 | 137 → 145 | 182.23 → 243.73 | 111.4 → 106.5 | identical |
| decisions | 29 → 32 | 57 → 59 | 133 → 141 | 128.23 → 231.47 | 119.6 → 104.5 | identical |
| edits | 29 → 32 | 57 → 59 | 133 → 141 | 187.25 → 191.77 | 119.7 → 104.8 | identical |
| push | 3 → 32 | 50002 → 59 | 50001 → 50141 | 907.44 → 191.99 | 144.1 → 107.0 | refused → control |
| notes | 5 → 32 | 50002 → 59 | 50001 → 50152 | 1022.64 → 615.84 | 138.9 → 107.1 | refused → control |
| ci | 4 → 32 | 50002 → 59 | 50001 → 100143 | 1235.64 → 375.82 | 144.6 → 107.0 | refused → control |
| repos | 4 → 32 | 50002 → 59 | 50001 → 100143 | 887.78 → 497.37 | 137.4 → 105.1 | refused → control |
| distinct_repos | 4 → 32 | 50002 → 59 | 50001 → 100143 | 860.26 → 393.58 | 137.0 → 104.7 | refused → control |
| late_control | 26 → 30 | 45 → 47 | 111 → 119 | 122.15 → 151.68 | 109.0 → 103.5 | identical |
| late_push | 3 → 30 | 50002 → 47 | 50001 → 50117 | 759.25 → 132.51 | 137.5 → 105.5 | refused → control |
| same_commit | 5 → 32 | 50002 → 59 | 50001 → 50152 | 1032.51 → 687.55 | 139.7 → 106.6 | refused → control |
| forks | 8 → 32 | 50002 → 59 | 50007 → 100143 | 1506.89 → 285.31 | 135.8 → 106.9 | refused → control |

### Lifecycle report

| History | Statements | Returned | Examined | ms | Peak MiB | Payload |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| control | 27 → 28 | 43 → 42 | 110 → 114 | 700.14 → 601.31 | 106.8 → 100.4 | identical |
| collision | 27 → 28 | 44 → 43 | 114 → 118 | 612.05 → 572.32 | 111.7 → 106.8 | identical |
| decisions | 27 → 28 | 43 → 42 | 110 → 114 | 575.68 → 721.34 | 119.6 → 104.5 | identical |
| edits | 27 → 28 | 43 → 42 | 110 → 114 | 639.01 → 635.26 | 119.7 → 104.8 | identical |
| push | 3 → 28 | 50002 → 42 | 50001 → 50115 | 1062.59 → 558.17 | 143.7 → 107.0 | refused → control |
| notes | 5 → 28 | 50002 → 42 | 50001 → 50115 | 1299.04 → 1013.47 | 139.0 → 103.8 | refused → control |
| ci | 4 → 28 | 50002 → 42 | 50001 → 50113 | 1038.89 → 645.76 | 143.6 → 107.0 | refused → control |
| repos | 4 → 28 | 50002 → 42 | 50001 → 50113 | 841.62 → 587.26 | 137.0 → 105.1 | refused → control |
| distinct_repos | 4 → 28 | 50002 → 42 | 50001 → 50113 | 895.15 → 697.7 | 137.0 → 104.8 | refused → control |
| late_control | 27 → 29 | 43 → 43 | 110 → 115 | 626.49 → 735.33 | 109.3 → 103.9 | identical |
| late_push | 3 → 29 | 50002 → 43 | 50001 → 50115 | 838.87 → 641.47 | 137.0 → 105.9 | refused → control |
| same_commit | 5 → 28 | 50002 → 42 | 50001 → 50115 | 993.03 → 1284.44 | 139.7 → 106.6 | refused → control |
| forks | 8 → 28 | 50002 → 42 | 50007 → 100117 | 1697.87 → 636.99 | 135.8 → 106.9 | refused → control |

Compare [all EXPLAIN ANALYZE plans and SHA-256 digests](report-plans.json.gz).
For example, run
`gzip -dc sim/report-plans.json.gz | jq '."ci-model".after.plans'`.
The driver hashes sorted JSON including coverage, skips, Provenance and
denominators. Every successful original payload matches its replacement.
Every previous refusal was a repository identity overflow. Each replacement
matches the original ten-call control with the same cutoff. Collision results match their separate
original control, which declines the ambiguous decision.

### Remaining work

- The largest ordinary transfer after the change is 59 model rows and
  43 lifecycle rows. Distinct repository and fork histories no longer add
  result rows. PostgreSQL still examines history for names and competing
  claims. The two PR roles can scan revisions twice. Profile indexes for
  names and qualified identities against their write cost before adding them.
- The Session index bounds the cohort read. The witness join still checks
  source Push availability across the selected repository. The same-commit
  workload shows that cost even though the share query excludes ineligible
  Sessions. Compare plans on longer histories before changing the join.
- Global CI loss counts still require work proportional to history. The
  model groups runs and then qualified commits. Lifecycle only needs the
  count of CI sources without a slug. Keep SQL and the pure resolver under
  differential tests when changing CI run identity or verdict selection.
- A genuinely large selected Session, attribution window, PR population or
  witness set can still hit the existing limits. Preserve explicit refusals.
  Measure full-history operators separately before changing their contracts.
