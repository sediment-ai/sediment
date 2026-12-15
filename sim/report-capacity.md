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
