# Scoped DPO selection, December 15, 2026

## Adversarial review of #529

The [review regression](scoped-selection/review.json) returned 94 rows in
36 statements at both 10 and 50,061 calls. It produced one identical DPO
pair and used 1,162,602 staging bytes. The 10-call export took 219.85 ms
with 117.7 MiB peak process RSS. At 50,061 calls it took 154.86 ms with
123.3 MiB peak RSS. Tests shared the machine and the disposable PostgreSQL
17.12 cluster. Compare evidence and work counts before comparing latency.

The first implementation read the 50 full calls from the previous day
because they fell inside the Git-notes window. They have no Session commit
observations and fall outside the Jaccard window. A new PostgreSQL test
with 50,001 such calls reproduced a scoring capacity refusal. The revised
query unions the Jaccard window with observed Sessions in the wider window.
An observed competing Session can still win. Earlier Pushes retain commit
ownership without fetching diffs outside eligible windows.

The [review sweep](scoped-selection/review-sweep.json) repeats the bulk
method below. The one-day variant puts the metadata inside the Git-notes
window. I captured the export transaction separately from the preceding
report and replayed its 35 SELECTs. The transaction setup accounts for the
remaining statement. With one-day history, the preceding operational
report still hit its own capacity limit. That separate path belongs to
#523. The export succeeded in every case with the original training digest.

| Version | Calls | Statements | Returned | Examined | ms | Peak RSS MiB | Peak staging bytes | Pairs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| review | 10 | 36 | 94 | 301 | 217.40 | 119.0 | 1,162,602 | 1 |
| review | 1,000 | 36 | 94 | 2,253 | 188.56 | 139.8 | 1,162,602 | 1 |
| review | 10,000 | 36 | 94 | 185 | 219.94 | 139.8 | 1,162,602 | 1 |
| review | 50,061 | 36 | 94 | 185 | 182.30 | 139.8 | 1,162,602 | 1 |
| review | 250,060 | 36 | 94 | 185 | 179.96 | 139.8 | 1,162,602 | 1 |
| review | 1,000,060 | 36 | 94 | 285 | 273.11 | 139.8 | 1,162,602 | 1 |
| one-day | 10 | 36 | 94 | 301 | 176.75 | 117.5 | 1,162,602 | 1 |
| one-day | 50,061 | 36 | 94 | 185 | 179.44 | 139.6 | 1,162,602 | 1 |

At 50,061 calls the new plan visits 185 call and alias rows, including
two passes over 10 Jaccard candidates and 10 observed Session calls.
At 1,000,060 calls PostgreSQL chose the time index for the wider window
and examined 60 calls per pass before filtering by Session. This explains
the extra 100 visits. The result size stays fixed.

## Initial implementation before review

The [original baseline](baseline.md) remains unchanged. I ran the
[regression profile](capacity.md) on disposable Homebrew PostgreSQL 17.12
before editing production code at `c70a086` and again with this change.
Both runs have the same fixture hash. These are single observations.
The second run shared the machine with tests on another cluster.

| Run | Calls | Statements | Returned | ms | Peak RSS MiB | Peak staging bytes | Pairs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Before](scoped-selection/before.json) | 10 | 35 | 101 | 93.14 | 130.9 | 1,162,602 | 1 |
| Before | 50,061 | 17 | 50,069 | 773.70 | 161.9 | 9 | refused |
| [After](scoped-selection/after.json) | 10 | 36 | 94 | 114.36 | 117.7 | 1,162,602 | 1 |
| After | 50,061 | 36 | 144 | 212.26 | 110.6 | 1,162,602 | 1 |

### Increasing history

For a separate [plan sweep](scoped-selection/sweep.json), I used the same
regression callbacks, Git fixture and export probe on each implementation,
including the new ordered row digest on the old production packages.
The 10-call control precedes the other five full Sessions. They add 50
calls inside the wider scoring window. After 60 calls, I bulk inserted synthetic
metadata in the disposable database with `generate_series`, 50 calls per
Session, empty messages, a unique model ID and one matching alias per call,
30 days earlier. I ran `ANALYZE` on both tables at each step. Setup and plan
replay are outside export timing. Only the standard regression above uses
the original individual FactStore writes throughout.

| Version | Calls | Statements | Returned | Examined | ms | Peak RSS MiB | Peak staging bytes | Pairs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| before | 10 | 35 | 101 | 160 | 107.50 | 122.6 | 1,162,602 | 1 |
| before | 1,000 | 87 | 5,233 | 10,368 | 399.49 | 144.4 | 1,162,602 | 1 |
| before | 10,000 | 447 | 50,413 | 100,368 | 2152.81 | 157.7 | 1,162,602 | 1 |
| before | 50,061 | 17 | 50,069 | 150,177 | 716.82 | 180.2 | 9 | refused |
| after | 10 | 36 | 94 | 181 | 118.64 | 117.0 | 1,162,602 | 1 |
| after | 1,000 | 36 | 144 | 2,313 | 114.98 | 137.2 | 1,162,602 | 1 |
| after | 10,000 | 36 | 144 | 245 | 111.04 | 137.2 | 1,162,602 | 1 |
| after | 50,061 | 36 | 144 | 245 | 110.93 | 135.1 | 1,162,602 | 1 |
| after | 250,060 | 36 | 144 | 245 | 113.06 | 128.1 | 1,162,602 | 1 |
| after | 1,000,060 | 36 | 144 | 245 | 113.08 | 122.6 | 1,162,602 | 1 |

All successful exports produced the same SHA-256 over the ordered canonical
split and body, including provenance and labels.
`faeecf2c6697a02f03aed4653e4184cee2746c84c03b9767e5435ac61cf4536f`.
RSS samples cover the process including the API. Staging counts file lengths.
The refused operation stopped before writing training evidence.

### Plans and limits

I replayed the export SELECTs with their bound parameters using
`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` after each timed probe. Examined
counts sum actual rows plus rows removed by filter, multiplied by loops,
at heap scan nodes for calls and aliases. This counts repeated visits,
excludes index-only work on bitmap nodes and omits other tables. PostgreSQL
rounds per-loop averages. The linked JSON groups visits by access path.

At 1,000 calls PostgreSQL chose two sequential scans of the small alias table.
From 10,000 through 1,000,060 calls the plans use the following indexes.

| Access path | Visits | Dependency |
| --- | ---: | --- |
| ix_inference_calls_org_time | 131 | Latest visible call, 10 cohort calls and two passes over 60 competitors for budget and projection |
| ix_inference_calls_session_time | 30 | Complete Session summaries, payload budget and Turn content |
| ix_inference_call_aliases_lookup | 2 | Historical Decision owners |
| inference_calls_pkey | 42 | Owners, identity budget and rows, referenced payload budget and rows |
| pk_inference_call_aliases | 40 | Complete alias budget and rows |

Time and RSS vary with host load. The small control adds a statement and
takes longer. The sweep varies call history only. Large scoring windows,
repository state diversity, earlier Push ownership, complete CI runs and
large selected Sessions can still cost substantial work or trigger limits.
The existing Rollout reader still hydrates one selected Session at a time.

For #522, retain the v5 manifest declarations, complete group boundaries,
row order and digest. Compare peak staging against 1,162,602 bytes for the
single pair and run both [group controls](capacity.md) before changing
record storage. Physical payload layout remains separate work for #524.
