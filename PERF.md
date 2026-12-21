# Read endpoint performance

## Correctness on main 26103b0

PR #579 originally branched from d63f4c7 (0.8.0). The rebase keeps main's
1.2.0 API, worker admission, scoped report derivations, repository filters,
timestamp handling and evidence validation. The original measurements later
in this file describe a different API and are historical.

* CI reads and Session dossiers check the full organization-wide count of
  visible source roles and the separate rename limit before using compact
  evidence. Both roles of a pull request count. A Session without commits
  still checks these limits. Oversize requests must return 409.
* An exact CI selector requires a visible name at the requested boundary.
  When CI cannot prove that name, the resolver checks other evidence and
  renames. A later or quarantined name cannot authorize an earlier read.
  A missing explicit boundary uses the latest visible repository capture.
* The store groups inventory counts, batches visible timeline reads and
  combines evidence size checks with the Quarantine revision read. Timestamp
  columns stay native to preserve the driver's timezone and ordering.
  The API still checks the total evidence size before reading source content.
* The old report and attribution shortcuts conflicted with newer evidence
  scoping and skip accounting. Main's derivations remain in place. No
  migration, runtime upgrade, timeout, retry or cross-request data cache
  was added.

## Frozen contract

The 101-case [#579 lock](perf/contract_snapshot.json.gz) is stored
losslessly compressed (exact byte-for-byte gzip of the original lock
from be8e6cd). It uses a disposable database with 250 Sessions, 2,500
Inference calls, 3,000 CI outcomes and 40 Quarantine records.
`perf/seed_perf_db.py` regenerates `perf/manifest.json` deterministically
and CI checks its digest against [perf/manifest.sha256](perf/manifest.sha256).
The PostgreSQL timezone is Europe/London, matching the historical offsets
and cursors. PR #578's smaller 21-case lock was verified during the rebase
and retired in favor of this unified 101-case lock.

The strict standalone #579 verifier reports five differences on unchanged
main. The [paired verifier](perf/verify_pair.py) checks all 101 responses
on the base and the candidate against one database. It requires equality
of status, tracked headers and parsed bodies using the original dynamic
Session link normalization. The control must also match the frozen responses
with exactly these release changes allowed.

* Four successful `/v1/me` cases changed version from 0.8.0 to 1.2.0.
* One model report moved policy 4 to 5 and removed `signal_funnel` and
  `stratification`. These fields must be absent on both current APIs.
  For three zero-attribution rows the verifier checks the original Wilson
  bounds, then calculates exact bounds using the host's normal quantile.
  The frozen lower bound for 80 trials is zero on macOS. Linux main
  returned 3.47e-18. The live comparison permits no rounding difference
  between revisions. All other fields must match the lock.

## Running the gate

[CI](.github/workflows/perf.yml) creates an isolated local database,
verifies the deterministic manifest digest and 101-case contract lock,
then runs two fixed-rate k6 trials per revision in base, candidate,
candidate, base order. Only read routes are measured.
The three POST queries retrieve evidence or context. Setup writes are
complete before measurement. Each trial has 14 isolated eight-second
stages (with `reports_model_outcomes` at 1 RPS to stay within ADR 0020's
`QUERY_SLOTS = 2` on 4-vCPU hosted Linux runners) followed by 15 seconds
at 10 requests per second across all routes using smooth weighted
round-robin interleaving.

The [gate](perf/gate.py) checks both candidate trials, every route and
the combined stage. It rejects missing or invalid measurements, rate
changes, incomplete candidate counts, errors and dropped arrivals.
The p99 ceiling is the slower control p99 plus the largest of the
observed control gap, 5% of the slower control p99, and 1 ms so a
sub-millisecond gap between two control runs does not flake on shared
runners while regressions past 5% and noise still fail.
Only the target rates and route names come from the old baseline file.
Control overload is reported separately so it cannot excuse candidate
errors. Latency percentiles cover successful responses only.

## Matched rerun on 26103b0

We ran two sequential local trials each for main, #578 and rebased #579.
All six used the same manifest, fixed arrival rates, single production
Uvicorn process and disposable PostgreSQL databases with UTF8 and C locale.
The #578 checkout was 2bbf90d. Its apps and packages match 93bec3d.
The benchmarks use #579's workload across all revisions. The smaller
#578 fixture is only for its own contract replay.

Each cell gives the worse of the two p50, p95 and p99 readings in ms,
in that order. The gap is the absolute difference between main p99s.
Changes compare the worse p99s with main. An upward arrow indicates
a breach of the gate. All isolated routes recorded zero errors in both
trials on each revision. The slowest isolated routes have only 16 to 33
observations per run, so a single request can move p99 substantially.

| Endpoint | Main | #578 | #579 | Main p99 gap | #579 p99 change |
|---|---:|---:|---:|---:|---:|
| v1_me | 1.70 / 3.80 / 5.61 | 2.03 / 3.02 / 3.84 | 2.35 / 3.02 / 4.10 | 2.80 | -26.8% |
| v1_facts | 36.89 / 37.93 / 51.73 | 36.31 / 37.64 / 50.07 | 11.45 / 13.53 / 20.03 | 1.01 | -61.3% |
| v1_session_facts | 6.15 / 7.36 / 8.59 | 5.50 / 7.69 / 8.53 | 5.53 / 6.54 / 8.29 | 0.15 | -3.4% |
| v1_session_inference_calls | 5.57 / 6.85 / 7.64 | 5.19 / 6.89 / 7.58 | 5.70 / 7.50 / 9.43 | 0.31 | +23.5% ↑ |
| query_ci_outcome | 235.98 / 246.29 / 262.06 | 235.32 / 263.12 / 269.10 | 42.08 / 54.25 / 62.01 | 17.91 | -76.3% |
| query_ci_failures | 159.35 / 217.22 / 222.41 | 152.54 / 207.05 / 211.56 | 40.21 / 47.54 / 49.66 | 12.67 | -77.7% |
| query_session_dossier | 251.64 / 292.28 / 295.69 | 247.32 / 288.74 / 300.01 | 64.23 / 76.37 / 85.29 | 13.42 | -71.2% |
| query_commit | 72.40 / 78.14 / 79.94 | 71.47 / 74.67 / 75.35 | 50.80 / 53.95 / 69.46 | 1.71 | -13.1% |
| query_evidence_inventory | 11.10 / 13.29 / 14.11 | 11.08 / 13.02 / 14.13 | 8.03 / 9.36 / 13.77 | 0.60 | -2.4% |
| query_evidence_manifest | 9.52 / 12.17 / 13.84 | 10.62 / 12.25 / 16.07 | 7.79 / 9.41 / 13.29 | 0.12 | -3.9% |
| query_evidence_read | 10.22 / 12.43 / 13.36 | 10.28 / 11.90 / 12.51 | 7.31 / 9.24 / 11.23 | 0.53 | -16.0% |
| query_context_discover | 57.25 / 61.27 / 61.85 | 55.86 / 60.23 / 63.10 | 51.92 / 56.48 / 59.70 | 1.00 | -3.5% |
| query_context_selected | 19.94 / 22.47 / 23.66 | 19.02 / 22.24 / 24.48 | 16.72 / 19.54 / 22.34 | 0.12 | -5.6% |
| reports_model_outcomes | 301.61 / 382.59 / 396.02 | 287.91 / 379.53 / 386.19 | 246.10 / 338.53 / 343.40 | 13.80 | -13.3% |
| combined | 48.52 / 8425.62 / 9815.63 | 32.48 / 2513.41 / 3062.32 | 7.44 / 48.09 / 304.05 | 28.94 | -96.9% |

| Mixed trial | Requests | HTTP 503 | Dropped | Successful p99 ms |
|---|---:|---:|---:|---:|
| Main A | 274 | 111 (40.5%) | 21 | 9815.63 |
| Main B | 274 | 111 (40.5%) | 21 | 9786.70 |
| #578 A | 300 | 97 (32.3%) | 0 | 3062.32 |
| #578 B | 301 | 94 (31.2%) | 0 | 2790.87 |
| #579 A | 300 | 0 | 0 | 292.56 |
| #579 B | 301 | 0 | 0 | 304.05 |

Main and #578 could not serve the offered load. The 96.9% and 90.1%
mixed p99 reductions compare successful requests only. The rejection and
drop counts above are part of the result. The local gate still failed on
Session inference calls at 9.43 ms against a 7.94 ms ceiling. Mixed gains
cannot offset that breach.

### Follow-up experiments

* The first rebased pair reached 302.04 ms mixed p99 without errors.
  Session facts, Session inference calls and evidence inventory missed
  their ceilings. Reusing parameterized SQL for Session counts and
  inventory targeted 7 and 12 ms. The next pair reached 8.72 and 10.63 ms.
* Reusing summary and evidence statements lowered Session inference
  calls from 8.02 to 7.38 ms and manifest from 14.03 to 10.36 ms in the
  next pair. These statements retain no credentials, IDs or results.
  Context discovery and selection missed their ceilings in that pair.
* Combining context checks targeted 58 and 21 ms. We reverted it after
  measuring 61.74 and 23.24 ms with new misses on Session facts and
  evidence reads. Emitting short ASCII JSON strings in one chunk targeted
  the same numbers and achieved 59.70 and 22.34 ms. Large values still
  escape in bounded fragments. Validation checks non-finite numbers even
  after crossing the response budget.
* Moving two in-memory dependency checks off the thread pool targeted
  7.5 ms on Session inference calls and reached 7.92 ms. We reverted
  this change as discovery and selection rose to 64.70 and 33.01 ms.

The first hosted comparison stopped when main rejected all 30 Session
dossier requests in one trial. The gate requires successful observations
on both sides. Hosted PostgreSQL now uses the local UTF8 and C settings.
Hosted k6 also leaves 15 additional idle seconds after each of the two
CI queries and the Session dossier to drain outstanding requests.
All revisions get the same idle periods and arrival rates. A subsequent
[hosted run](https://github.com/sediment-ai/sediment/actions/runs/50696001495)
saw two 503s in 16 model report requests and nine in 301 mixed requests
on the candidate. The workflow now finishes collecting the other trials
when a failed run produced a summary. Any such candidate failure still
fails the job. No server limits or arrival rates changed.

### Isolated Session inference call follow-up

A separate 30-second check used the same Session rotation at 40 RPS
in main, #578, #579, #579, #578, main order. Each run completed 1,200
or 1,201 requests without errors. The short-run regression did not
reproduce. The longer check does not replace the gate.

| Revision | Worse p50 ms | Worse p95 ms | p99 A / B ms |
|---|---:|---:|---:|
| Main | 5.81 | 7.11 | 7.94 / 7.99 |
| #578 | 5.51 | 7.02 | 7.86 / 7.32 |
| #579 | 5.36 | 6.79 | 7.64 / 7.14 |

## Historical experiment on d63f4c7

This report records the end-to-end latency optimization of Sediment's 14 read-only HTTP endpoints against a production-mode server and PostgreSQL 17. Every optimization preserves exact HTTP status codes, response headers, and JSON payloads verified by an immutable 101-case contract lock (`perf/contract_snapshot.json.gz`, lossless gzip of the original snapshot) recorded once before any code changed.

### Stack and benchmark setup

- **Server**: `uvicorn sediment_api.main:app` with `SEDIMENT_DEV_MODE=false`, `SEDIMENT_ENABLE_DOCS=false`, and least-privilege `sediment_runtime` role provisioned by `sediment db provision`.
- **Runtime**: Python 3.12.16, FastAPI 0.165.2, Starlette 1.9.0, Uvicorn 0.55.0 (pure asyncio, no `uvloop` or `httptools`), Pydantic 2.14.4 (`pydantic-core` 2.50.5), SQLAlchemy 2.1.9, Psycopg 3.3.9 (pure-Python `pq_ctypes`, no `psycopg-c`), PostgreSQL 17.12.
- **Load generator**: `k6` (`constant-arrival-rate` scenarios in `perf/load_test.js`). Each endpoint runs in its own isolated arrival-rate stage, followed by an `ALL_TOGETHER` stage at 20 requests per second (RPS) across all 14 endpoints.
- **Dataset**: Deterministic 20,742-row PostgreSQL database (`perf/seed_perf_db.py`) spanning all 15 tables (8 repositories including 2 renames, 250 Sessions, 2,500 Inference calls, 5,000 aliases, 2,500 Developer decisions, 1,250 Edit observations, 500 Rejected edits, 500 Retry linkages, 500 Compute allocations, 1,500 Pushes, 1,500 Session commit observations, 3,000 CI outcomes, 400 pull request merges, 800 pull request revisions, and 40 Quarantine records including 8 releases), followed by `VACUUM ANALYZE`.
- **Path diversity**: Every endpoint cycles across 16 to 100 distinct parameter combinations from the deterministically generated `perf/manifest.json` (verified against `perf/manifest.sha256`) so response caching can't skew results.
- **Contract lock**: `perf/contract_lock.py` asserts exact HTTP status, `content-type`, `cache-control`, and body equality across 101 cases covering operator, retrieval, and ingest credentials, missing authentication, and invalid inputs. The lock runs at concurrency 2 after every change and is never re-recorded.
- **Noise floor**: Measured as the gap between two consecutive baseline k6 runs (`baseline_run1` and `baseline_run2`) on untouched code. A fix stays only if target p99 improves by more than 5% and more than the endpoint's noise floor without degrading other endpoints.

Write and ingest endpoints are excluded from load testing.

### Before and after by endpoint

Baseline values report the mean of the two pre-change runs; the noise floor column reports the absolute and relative gap between those two runs. After values come from the final kept iteration (Iteration 12). Latency is measured over HTTP 200 responses; error rates and HTTP 503 counts appear in their own columns.

| Endpoint | RPS | Baseline p50 (ms) | Baseline p95 (ms) | Baseline p99 (ms) | Noise floor (ms / %) | Baseline err % | After p50 (ms) | After p95 (ms) | After p99 (ms) | After err % | p99 change |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `v1_me` | 60 | 2.10 | 3.46 | 4.66 | 2.59 / 55.6% | 0.0% | 2.25 | 2.92 | 3.44 | 0.0% | -26.2% |
| `v1_facts` | 20 | 37.64 | 40.17 | 49.66 | 2.94 / 5.9% | 0.0% | 10.54 | 13.05 | 14.52 | 0.0% | -70.8% |
| `v1_session_facts` | 40 | 5.65 | 8.39 | 9.49 | 0.11 / 1.2% | 0.0% | 5.43 | 7.52 | 8.21 | 0.0% | -13.4% |
| `v1_session_inference_calls` | 40 | 5.10 | 6.88 | 7.77 | 0.36 / 4.7% | 0.0% | 5.17 | 6.87 | 7.53 | 0.0% | -3.2% |
| `query_ci_outcome` | 4 | 5208.35 | 8239.55 | 8264.46 | 80.73 / 1.0% | 0.0% | 24.48 | 27.23 | 27.71 | 0.0% | -99.7% |
| `query_ci_failures` | 4 | 5307.37 | 7287.81 | 7562.06 | 750.00 / 9.9% | 0.0% | 24.47 | 30.38 | 31.03 | 0.0% | -99.6% |
| `query_session_dossier` | 4 | 644.28 | 767.27 | 777.15 | 6.33 / 0.8% | 28.8% | 40.06 | 42.38 | 63.20 | 0.0% | -91.9% |
| `query_commit` | 4 | 63.93 | 75.99 | 78.89 | 1.34 / 1.7% | 0.0% | 28.79 | 31.55 | 31.84 | 0.0% | -59.6% |
| `query_evidence_inventory` | 15 | 9.22 | 11.29 | 13.15 | 1.71 / 13.0% | 0.0% | 10.29 | 12.51 | 13.47 | 0.0% | +2.4% |
| `query_evidence_manifest` | 15 | 8.41 | 10.87 | 12.27 | 0.48 / 3.9% | 0.0% | 9.69 | 11.38 | 11.73 | 0.0% | -4.4% |
| `query_evidence_read` | 15 | 8.62 | 10.92 | 11.54 | 0.64 / 5.6% | 0.0% | 9.58 | 11.77 | 12.62 | 0.0% | +9.3% |
| `query_context_discover` | 4 | 56.39 | 60.15 | 62.62 | 2.59 / 4.1% | 0.0% | 49.22 | 53.86 | 54.49 | 0.0% | -13.0% |
| `query_context_selected` | 8 | 15.37 | 18.84 | 20.13 | 4.62 / 23.0% | 0.0% | 17.21 | 20.09 | 20.47 | 0.0% | +1.7% |
| `reports_model_outcomes` | 2 | 1747.75 | 2163.65 | 2205.09 | 111.40 / 5.1% | 50.0% | 317.36 | 355.20 | 360.41 | 0.0% | -83.7% |
| **`ALL_TOGETHER`** | **20** | **45.67** | **8880.78** | **10512.83** | **437.78 / 4.2%** | **38.4%** | **8.14** | **37.71** | **340.89** | **0.0%** | **-96.8%** |

Under the combined 20 RPS workload (`ALL_TOGETHER`), p99 fell from **10,512.83 ms to 340.89 ms (-96.8%, 30.8x faster)**, p95 fell from **8,880.78 ms to 37.71 ms (-99.6%)**, and HTTP 503 capacity rejections dropped from **38.4% to 0.0%** across all 15 scenarios.

On `query_evidence_read` and `query_evidence_inventory`, the database and Python execution time measures 1.12 ms and 1.55 ms directly; the remaining 8 to 10 ms comes from process-worker IPC overhead mandated by ADR 0020 (`docs/adr/0020-bounded-derivation-execution.md`).

### Baseline trace findings

Tracing the untouched endpoints with `perf/trace_endpoints.py` and `cProfile` isolated six root causes behind the baseline p99 latencies:

1. **Full-org repository-identity scans on single-resource operational queries**: `query_ci_outcome`, `query_ci_failures`, and `query_session_dossier` called `read_repository_context` (loading all 7,200 repository-bearing Fact rows and validating each through Pydantic) instead of `read_repository_witness_context` (already sanctioned for operational queries by ADR 0024). That drove ~600 ms of Python CPU per request and starved the two worker slots (`QUERY_SLOTS = 2`), producing 7 to 8 second queues and 28.8% to 38.4% HTTP 503 responses.
2. **Correlated per-row `fact_quarantine` SubPlan**: `_fact_conditions` and `_count_table_totals_and_visible` evaluated a correlated `NOT EXISTS` subquery with `ORDER BY quarantine_revision DESC LIMIT 1` for every scanned row.
3. **Pure-Python `psycopg` cell decoding overhead**: Without `psycopg-c`, `pq_ctypes.get_value` ran ~1 microsecond per cell across tens of thousands of cells in wide read queries (`read_repository_identities`, `read_ci_outcome_projections`, `read_pushes`, `read_session_commit_observations`).
4. **Per-character Python loops on hot validators**: `_scalar_identity` and `normalize_commit_sha` ran per-character Python generator expressions over hundreds of thousands of identifiers and SHAs per report.
5. **Redundant SQL round-trips and per-statement `set_config` calls**: `read_repository_context_witnesses` issued 7 separate `DISTINCT ON` queries (14 round-trips with `set_config`), `_session_dossier_timeline` issued 5 separate timeline queries (10 round-trips), and `count_fact_inventory` issued 3 queries.
6. **Redundant derivation work inside `reports_model_outcomes`**: `derive_attribution_share_result` ran `_scope_candidates` (re-reading and re-tokenizing all Inference calls) even when no repository had an open mirror, and `generate_operational_model_report` ran `derive_ci_resolution_result` twice over all 3,000 CI outcomes.

### Kept optimizations

Each change passed unit tests, the 101-case concurrent contract lock, and a full k6 run before being kept.

| Iter | Target | Change | Predicted p99 gain | Actual p99 gain |
|---:|---|---|---|---|
| 1 | `query_ci_outcome`, `query_ci_failures`, `query_session_dossier` | Switched the three operational endpoints in `apps/api/sediment_api/routers/query.py` to `read_repository_witness_context` and added `FactStore.read_latest_repository_captured_at` (`packages/core/sediment_core/store.py`) for unbounded `as_of` in `query_ci_outcome`. | `query_ci_outcome` / `query_ci_failures` < 150 ms; `query_session_dossier` < 150 ms with 0% 503s | `query_ci_outcome` 8264 → 86.2 ms (-99.0%); `query_ci_failures` 7562 → 67.5 ms (-99.1%); `query_session_dossier` 777 → 122.7 ms & 503s 28.8% → 0%; `ALL_TOGETHER` 10513 → 988.9 ms & 503s 38.4% → 0% |
| 2 | `v1_facts`, `query_commit`, `query_ci_outcome`, `query_session_dossier` | Replaced correlated per-row `fact_quarantine` `NOT EXISTS` SubPlans in `_fact_conditions` and `_count_table_totals_and_visible` (`packages/core/sediment_core/store.py`) with non-correlated `DISTINCT ON` `NOT IN` and a shared `active_quarantined` CTE. | `v1_facts` -50% to -65%; `query_commit` -25% to -35% | `v1_facts` 49.3 → 18.8 ms (-61.9%); `query_ci_outcome` 86.2 → 51.0 ms (-40.8%); `query_commit` 79.8 → 53.8 ms (-32.6%); `query_session_dossier` 122.7 → 101.4 ms (-17.4%) |
| 3 | `reports_model_outcomes`, `ALL_TOGETHER` | Added an `isascii()` fast path and C-level `encode("utf-8")` surrogate check in `_scalar_identity` (`packages/core/sediment_core/models.py`). | `reports_model_outcomes` -8% to -15% | `reports_model_outcomes` 2347.7 → 2117.8 ms (-9.8%); `ALL_TOGETHER` 933.4 → 854.0 ms (-8.5%, p95 -23.8%) |
| 4 | `reports_model_outcomes`, `query_ci_failures`, `query_context_discover` | Added request-local canonical validation caches in `build_repository_context` and an exact-signature fast path in `RepositoryContext.resolve_fact` (`packages/derive/sediment_derive/repository_identity.py`), with zero cross-request retention. | `reports_model_outcomes` -25% to -35% | `reports_model_outcomes` 2117.8 → 1377.3 ms (-35.0%); `query_ci_failures` 65.2 → 46.5 ms (-28.8%); `query_context_discover` 78.3 → 58.3 ms (-25.5%); `ALL_TOGETHER` 854.0 → 685.1 ms (-19.8%, p95 -41.0%) |
| 5 | `query_ci_outcome`, `query_commit`, `query_session_dossier` | Unified 7 separate table-role `DISTINCT ON` queries in `read_repository_context_witnesses` (`packages/core/sediment_core/store.py`) into one `UNION ALL` statement with a shared `active_q` CTE and `GROUP BY` `min(pk)` HashAggregate. | `query_ci_outcome` / `query_commit` -40% to -55% | `query_ci_outcome` 51.7 → 22.4 ms (-56.7%); `query_commit` 52.9 → 26.9 ms (-49.1%); `query_session_dossier` 99.4 → 78.4 ms (-21.1%, p50 -41%); `query_ci_failures` p95 46.0 → 26.7 ms (-42.0%) |
| 7 | `query_context_discover`, `query_context_selected`, `query_evidence_*` | Cached hashable union and generic contracts in `_class_adapter`, removed `asdict` deep-copy before validation, and replaced recursive `_json_chunks` with a direct bounded ASCII writer in `packages/core/sediment_core/evidence.py`. | Context and evidence endpoints -6% to -12% | `query_context_discover` 51.6 → 47.6 ms (-7.6%); `query_context_selected` 17.7 → 15.9 ms (-9.9%); `query_ci_failures` 45.0 → 39.7 ms (-11.7%); `query_evidence_manifest` 12.2 → 11.2 ms (-8.7%); `ALL_TOGETHER` p95 85.8 → 75.3 ms (-12.2%) |
| 8 | `reports_model_outcomes`, `ALL_TOGETHER` | Packed wide rows in `read_repository_identities` (one `UNION ALL`) and `read_ci_outcome_projections` (`packages/core/sediment_core/store.py`) into `json_build_array(...)::text` with lossless `_unquote_serialized_text`, reducing pure-Python `pq_ctypes.get_value` calls by 10x to 25x. | `reports_model_outcomes` -20% to -30% | `reports_model_outcomes` 1982.8 → 1410.6 ms (-28.9%, 503s 37.5% → 12.5%); `ALL_TOGETHER` 811.4 → 637.1 ms (-21.5%, p95 75.3 → 58.1 ms) |
| 9 | `query_session_dossier`, `v1_facts`, `query_evidence_*` | Coalesced `_session_dossier_timeline`'s 5 queries into one `UNION ALL` (skipping zero-visible tables), short-circuited empty `compute_allocations`, empty `observations`, and empty `repository_commits` in `apps/api/sediment_api/routers/query.py` and `packages/core/sediment_core/store.py`, and folded `sessions` + `quarantine_revision` into `count_fact_inventory`. | `query_session_dossier` 42 to 50 ms (-27% to -38%); `v1_facts` 12 to 13.5 ms (-18% to -28%) | `query_session_dossier` 68.5 → 42.9 ms (-37.5%); `v1_facts` 16.6 → 13.8 ms (-16.8%); `reports_model_outcomes` dropped to 0.0% 503s; `ALL_TOGETHER` 637.1 → 544.4 ms (-14.6%) |
| 10 | `reports_model_outcomes`, `ALL_TOGETHER` | Checked `mirrors.open_repository(key)` before `_scope_candidates` in `_derive_attribution_share_result` (`packages/derive/sediment_derive/attribution_share.py`) so mirror-absent orgs don't re-read and re-tokenize all Inference calls. | `reports_model_outcomes` 360 to 430 ms (-35% to -45%); `ALL_TOGETHER` 340 to 400 ms | `reports_model_outcomes` 657.3 → 480.0 ms (-27.0%); `ALL_TOGETHER` 544.4 → 443.8 ms (-18.5%, p95 52.5 → 48.1 ms) |
| 11 | `reports_model_outcomes`, `ALL_TOGETHER` | Reused `AttributedCompletionAssemblyResult.ci_resolution` between `assemble_attributed_completions_result` (`packages/export/sediment_export/attributed_completions.py`) and `build_model_report_result` (`packages/export/sediment_export/outcome_report.py`), and added a single-outcome fast path in `_run_identity` (`packages/derive/sediment_derive/ci_resolution.py`). | `reports_model_outcomes` 380 to 420 ms (-13% to -21%); `ALL_TOGETHER` 360 to 400 ms | `reports_model_outcomes` 480.0 → 397.4 ms (-17.2%); `ALL_TOGETHER` 443.8 → 387.0 ms (-12.8%, p95 48.1 → 31.8 ms) |
| 12 | `reports_model_outcomes`, `ALL_TOGETHER` | Replaced the per-character generator in `normalize_commit_sha` (`packages/core/sediment_core/models.py`) with a compiled regex, and packed `_query_fact_models` (`packages/core/sediment_core/store.py`) with `json_build_array(...)::text` while retaining full Pydantic validation and lossless `_SerializedText` decoding. | `reports_model_outcomes` 310 to 350 ms (-12% to -22%); `ALL_TOGETHER` 310 to 345 ms | `reports_model_outcomes` 397.4 → 360.4 ms (-9.3%, p50 359.7 → 317.4 ms); `ALL_TOGETHER` 387.0 → 340.9 ms (-11.9%) |

### Reverted experiments

- **Iteration 6 (reverted)**: Deduplicated `derive_ci_resolution_result` and simplified tuple sorting in `packages/derive/sediment_derive/ci_resolution.py` while `reports_model_outcomes` was still at 1,989 ms p99. The ~60 ms savings yielded only a 3.0% p99 improvement on `reports_model_outcomes` (1,988.7 → 1,928.7 ms) and 4.3% on `ALL_TOGETHER`, both below the 5% and noise-floor threshold. Reverted immediately. Once Iterations 8 to 10 cut `reports_model_outcomes` to 480 ms, the same duplicate CI resolution became ~17% of total latency and passed the gate cleanly as Iteration 11.

### Structural changes awaiting approval

None of the following changes were applied because they modify dependencies, database migrations, runtime concurrency limits, caching architecture, or deployment topology. They are ranked by expected p99 impact on top of the Iteration 12 baseline.

| Rank | Structural change | Affected endpoints | Expected p99 impact | Trade-offs and ADR constraints |
|---:|---|---|---|---|
| 1 | **Native C/Rust extensions (`psycopg[c]` + `uvicorn[standard]` with `uvloop` and `httptools`)** | All 14 endpoints, led by `reports_model_outcomes` and `query_context_discover` | `reports_model_outcomes` 360 → ~220–260 ms (-30% to -40%); `ALL_TOGETHER` 341 → ~210–250 ms; `v1_me` 3.4 → ~1.5–2.0 ms | Adds compiled wheels to `pyproject.toml` and `uv.lock`; eliminates the pure-Python `pq_ctypes` layer and lets `_query_fact_models` avoid JSON array packing overhead. |
| 2 | **Composite and covering PostgreSQL indexes (new Alembic migration)** | `query_ci_outcome`, `query_ci_failures`, `query_commit`, `query_session_dossier`, `query_evidence_*`, `v1_facts` | `query_ci_outcome` / `query_ci_failures` / `query_commit` 28–32 → ~12–18 ms (-40% to -50%); `query_session_dossier` 63 → ~25–35 ms | Requires a new migration adding covering indexes on `fact_quarantine (org_id, fact_table, fact_id, quarantine_revision DESC) INCLUDE (action)`, `ci_outcomes (org_id, result, captured_at DESC, outcome_id DESC)`, and `(org_id, repository_provider, repository_host, repository_id, commit_sha)` on `ci_outcomes`, `pushes`, and `session_commit_observations`. Adds write overhead on ingest. |
| 3 | **Horizontal API replicas and tunable `QUERY_SLOTS`** | `reports_model_outcomes`, `query_session_dossier`, `ALL_TOGETHER` under spike traffic | Absorbs 2x to 4x higher concurrent report and query arrival rates without HTTP 503 rejections; cuts queuing tail under burst load | ADR 0020 pins `QUERY_SLOTS = 2` per single-host deployment (`apps/api/tests/test_evidence_workers.py`). Scaling beyond 2 requires updating ADR 0020 or running multiple API replicas behind a load balancer with spare headroom. |
| 4 | **Shared read-through cache keyed by `(org_id, quarantine_revision, as_of_bucket)`** | `v1_facts`, `query_ci_outcome`, `query_commit`, `reports_model_outcomes` | `v1_facts` 14.5 → ~3–5 ms; repeated `reports_model_outcomes` windows 360 → ~5–15 ms | ADR 0001 forbids persisted derived state and ADR 0020 forbids cross-request evidence caching. Requires explicit invalidation on Fact ingest and Quarantine writes (keyed by `quarantine_revision` + latest `captured_at`). |
| 5 | **PostgreSQL read replicas, co-located region, and HTTP/2 + TLS 1.3 at edge** | All read endpoints in multi-node production | Isolates heavy analytical scans (`reports_model_outcomes`) from ingest write latency; eliminates cross-AZ RTT and TLS handshake overhead on remote CLI calls | Adds replica lag management (needs `LSN` or `quarantine_revision` fence for read-your-writes on `v1_facts/session/{id}`) and reverse-proxy/edge termination (Caddy, Envoy, or ALB with TLS 1.3 session resumption and HTTP/2). |
| 6 | **Prepared statements (`prepare_threshold=1`) and connection warm-up on startup** | Cold-start p99 across all endpoints | Eliminates first-request SQL planning and connection setup spikes right after deploy | Requires tuning `prepare_threshold` on `create_postgres_engine` and executing a startup warm-up pool checkout before readiness reports healthy; note PgBouncer transaction pooling requires `prepare_threshold=None`. |

### Recommended API design changes (not made)

These changes alter HTTP response schemas, defaults, or wire framing and were therefore excluded from this work:

1. **Field selection (`?fields=`) and summary-only views**: `GET /query/session/{session_id}` and `GET /reports/model-outcomes` always return full timelines, stratification checks, and funnel breakdowns. Letting callers request a subset (for example `?fields=coverage,gaps,attributed_commits` or `?include=rows`) cuts both server serialization and payload transfer when a dashboard or CLI command needs only summary counts.
2. **Batch and expand endpoints**: Callers reconciling a set of commits or sessions issue N separate requests to `GET /query/commit/{sha}` or `GET /query/evidence`. A bounded batch endpoint (for example `POST /query/commits/batch` up to 50 SHAs) amortizes witness-context resolution (`read_repository_witness_context`) once per batch instead of once per commit.
3. **Smaller default pages and cursor pagination on session timelines**: `GET /query/session/{session_id}` returns up to 500 timeline events in one response. Defaulting to a smaller page (for example 100 events) with a `(occurred_at, event_type, fact_id)` keyset cursor caps tail serialization cost on long Sessions.
4. **Streaming responses (NDJSON or SSE) for reports and context discovery**: `POST /query/context/discover` and `GET /reports/model-outcomes` buffer the entire JSON document before writing the first byte. Streaming rows as NDJSON lowers time-to-first-byte and peak worker memory.
5. **Conditional GET (`ETag` / `If-None-Match`) keyed on `quarantine_revision` and latest `captured_at`**: Returning `304 Not Modified` on `GET /v1/facts`, `GET /query/evidence`, and historical `GET /reports/model-outcomes` avoids recomputing and re-sending unchanged payloads when no new Facts or Quarantine actions arrived.
