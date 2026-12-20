<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# API performance report

## Rerun with the restored fixture

CI now seeds 288 regular Inference calls, 349 calls from the original
k6 workload and one setup call. The first two path-safe Sessions have
73 and 72 calls respectively. The [fixture inputs](perf/fixtures/lock_history.json)
preserve the order of calls in the locked responses. Sessions with slashes
use numeric virtual user order for the extra calls. Their lists are outside
the locked paths. No measured request writes data.

The frozen lock cases are unchanged from 79028e8. The catalog digest in
the lock now names the generated catalog, which omits per-run Fact IDs.
All 21 cases passed on each revision, including the compatibility route's
409. `seed_api.py` rebuilds that catalog from seed `520` into a gitignored
results path. The verifier refuses a catalog digest that does not match
the lock, and still checks every locked status, selected header and
canonical body digest.

### Nine GETs per iteration

Each revision used a fresh disposable PostgreSQL cluster and one Uvicorn
process. The client ran two 20-second k6 trials at four iterations per
second on loopback. Each cell gives the worse **p50 / p95 / p99 in ms**
across the two trials. The gap is the absolute difference between the two
base p99s in ms. Combined percentiles use all requests in each run.
Base is 26103b0, original PR is 79028e8 and corrected is 72c7d3e.
All three used the same GET driver and restored fixture.

| Endpoint | Base | Original PR | Corrected | Base p99 gap | Errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| ci_failures | 17.09 / 20.00 / 47.81 | 3.33 / 3.85 / 5.13 | 4.14 / 5.02 / 5.78 | 2.28 | 0.0 |
| ci_outcome | 18.00 / 19.99 / 44.90 | 5.24 / 5.87 / 7.79 | 5.03 / 5.78 / 6.32 | 0.04 | 0.0 |
| commit | 20.74 / 45.95 / 49.30 | 21.11 / 23.55 / 50.23 | 20.65 / 23.13 / 31.71 | 2.07 | 0.0 |
| evidence | 5.04 / 6.16 / 6.40 | 5.02 / 6.00 / 6.52 | 4.86 / 6.60 / 7.29 | 0.03 | 0.0 |
| facts | 5.84 / 6.83 / 7.25 | 5.80 / 6.91 / 7.44 | 6.08 / 7.41 / 23.05 | 0.28 | 0.0 |
| facts_session | 3.51 / 4.23 / 4.44 | 3.61 / 4.51 / 5.53 | 3.31 / 4.40 / 4.76 | 0.42 | 0.0 |
| health | 0.73 / 0.93 / 1.27 | 0.77 / 1.05 / 1.30 | 0.67 / 1.03 / 1.69 | 0.14 | 0.0 |
| me | 0.84 / 1.08 / 1.39 | 0.92 / 1.16 / 1.43 | 0.84 / 1.22 / 2.78 | 0.18 | 0.0 |
| session_dossier | 28.66 / 30.57 / 32.33 | 29.53 / 33.76 / 57.67 | 29.05 / 32.65 / 58.33 | 1.77 | 0.0 |
| combined | 5.95 / 29.16 / 45.26 | 4.87 / 29.78 / 33.74 | 4.80 / 29.38 / 32.46 | 1.27 | 0.0 |

Combined p99 fell 28.3%, clearing the 1.27 ms base gap. Combined
p95 rose 0.22 ms. The corrected API retained 98% of the CI failures
p99 saving and exceeded the original CI outcome saving. The biggest
remaining p99 increases were Session dossier (+26.00 ms) and Facts
(+15.80 ms). The overall result fails the no-regression rule.

The [first hosted run](https://github.com/sediment-ai/sediment/actions/runs/50674925324)
passed the contract and failed the Facts gate. Facts p95 was 8.41 and
8.45 ms, but p99 jumped from 9.76 to 34.23 ms. With 81 samples, k6
interpolated p99 between the two slowest responses, including a 96.01 ms
maximum. Local Facts p99 also varied from 8.14 to 23.05 ms. CI now
runs 100 seconds at the same rate to cover all 400 CI selectors and
commits. The existing thresholds and both-run checks are unchanged.
The tables here retain the original 20-second windows for comparison.

### Rejected inventory change

I predicted that reusing the full inventory SQL statement with a bound
organization ID would reduce Facts p95 from 7.41 to 5 ms and p99 from
23.05 to 7 ms. All 21 contract cases passed before the two 20-second
trials. The worse p95 and p99 were 4.95 and 6.43 ms respectively. The p99 saving exceeded
the 14.91 ms gap between the preceding corrected runs. However, Session
Facts p99 rose from 4.76 to 31.21 ms and Commit rose from 31.71 to
48.11 ms. Combined p99 moved just 0.40 ms within a 0.99 ms gap. The
change was reverted. No product code changed during fixture recovery.

### Independent six-route check

This separate fixture uses 100 Sessions, 800 Inference calls and 400 CI
outcomes. Each revision ran twice at 24 requests/s for 25 seconds. All
1,833 pre-change checks passed before and under load on both revisions.
The table uses the same worse-of-two convention.

| Endpoint | Base | Corrected | Base p99 gap | Errors |
| --- | ---: | ---: | ---: | ---: |
| inventory | 4.13 / 4.91 / 5.35 | 3.90 / 4.75 / 5.87 | 0.16 | 0 |
| session | 33.31 / 37.21 / 61.45 | 34.01 / 38.31 / 69.35 | 13.74 | 0 |
| commit | 17.25 / 31.39 / 45.12 | 17.95 / 27.82 / 41.77 | 6.56 | 0 |
| outcome | 21.48 / 23.64 / 47.35 | 5.54 / 6.50 / 10.16 | 4.09 | 0 |
| failures | 20.70 / 27.27 / 51.17 | 4.90 / 5.75 / 6.62 | 2.62 | 0 |
| evidence | 5.13 / 6.57 / 14.38 | 5.15 / 6.67 / 10.61 | 5.45 | 0 |
| combined | 19.85 / 34.13 / 48.55 | 5.47 / 34.99 / 39.99 | 2.40 | 0 |

The earlier combined p99 regression from 38.54 to 46.41 ms did not
repeat. This time p99 fell 17.6%, while p95 rose 0.86 ms. Session p99
rose 7.90 ms, within its 13.74 ms base gap. Inventory p99 rose 0.52 ms,
above its 0.16 ms gap. This fails the strict no-regression rule.
The CI routes show the most consistent savings across runs.

### What happened at the tail

A separate diagnostic replay timed SQL execution, repository context
construction, identity resolution, rendering and generation-2 Python
garbage collections. It used the same six-route workload. The table
shows one observed server request at the nearest-rank p99 per route
on the corrected API, in ms. Other includes connection checkout, row
decoding outside the context helper, routing and response handling.
GC overlaps the stage where it ran and is already in the total.

| Route | SQL | Context | Resolution | Render | Other | Total | GC overlap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Inventory | 1.72 | 0 | 0 | 0 | 4.34 | 6.06 | 0 |
| Session | 5.80 | 9.14 | 34.83 | 3.27 | 9.97 | 63.01 | 27.57 |
| Commit | 4.34 | 7.66 | 26.59 | 0.19 | 3.72 | 42.50 | 23.81 |
| CI outcome | 3.20 | 0 | 0 | 1.10 | 5.28 | 9.58 | 0 |
| CI failures | 2.76 | 0 | 0 | 0.11 | 2.71 | 5.59 | 0 |
| Evidence | 1.55 | 0 | 0 | 0.92 | 5.57 | 8.04 | 0 |

Full collections fell from 11 on base to five on the PR in 601 requests.
The three slowest PR Session requests overlapped 26.6–27.9 ms collections.
The other two collections overlapped Commit reads. The CI optimization
skips full identity resolution for eligible requests. Session and Commit
still build that context. With about six requests in the slowest 1%,
which routes encounter a collection can move combined p99 substantially.
This explains observed spikes. The earlier untraced run cannot establish
how much of its regression came from GC. No GC settings, timeouts,
retries, schema or API behavior changed in this fixture repair.

## Earlier correctness review and read-only rerun

The original fast path in 79028e8 skipped two observable checks. It returned
CI data for an ID with no declared repository name and returned HTTP 200
instead of 409 for an oversized evidence population. Both CI routes now
check visibility, capture time and the separate source-role and rename
limits in the request snapshot. An exact ID can skip full resolution when
a visible CI Fact declares a name. Without that proof the complete resolver
checks other Facts and renames. Slug selectors still use the complete resolver.

The SQL summary counts both pull request roles and caps each population
at the limit plus one. It also gets the latest evidence time across the
whole organization for implicit boundaries. It shares only the SQL statement.
No evidence or response is cached between requests.

### How to read these measurements

Each cell shows **p50 / p95 / p99 in ms**, using the worse of two runs
for each percentile. The gap is the absolute difference in base p99.
The three revisions are the PR base (26103b0), the original PR (79028e8)
and the correction. Tests used one local Uvicorn process, PostgreSQL 17.12,
CPython 3.12.16 and k6 2.4.0 on a shared macOS arm64 host. Each revision
used its own disposable cluster on loopback.

The original report below included a gateway POST and an accumulated database.
The read-only comparisons exclude that POST, rotate IDs globally across
virtual users and count any non-200 response as an error. The previous
1,302 to 71 ms result cannot be used as the baseline for these runs.

### PR fixture

The two 20-second runs used the CI settings of 4 iterations/s, nine GETs
per iteration, 24 Sessions, 12 calls per Session, one additional setup call
and 400 CI outcomes. The load driver used 80 distinct runs and commits,
16 path-safe Sessions and 50 failure selectors before wrapping.

| Endpoint | Base | Original PR | Corrected | Base p99 gap | Errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| ci_failures | 14.32 / 32.03 / 34.50 | 2.46 / 2.84 / 3.33 | 3.18 / 3.59 / 3.85 | 0.30 | 0.0 |
| ci_outcome | 15.70 / 18.06 / 36.24 | 4.15 / 4.77 / 5.82 | 4.00 / 4.53 / 4.86 | 0.33 | 0.0 |
| commit | 18.95 / 21.61 / 38.51 | 18.86 / 20.97 / 38.18 | 18.81 / 20.36 / 24.76 | 13.41 | 0.0 |
| evidence | 3.59 / 4.34 / 5.72 | 3.77 / 4.30 / 4.89 | 3.61 / 3.98 / 4.65 | 1.03 | 0.0 |
| facts | 8.05 / 8.79 / 9.38 | 9.23 / 9.99 / 10.71 | 9.77 / 10.93 / 16.83 | 0.30 | 0.0 |
| facts_session | 3.74 / 4.35 / 4.64 | 4.18 / 5.20 / 5.60 | 4.30 / 4.97 / 5.16 | 0.00 | 0.0 |
| health | 0.88 / 1.09 / 1.96 | 1.14 / 2.18 / 2.68 | 1.25 / 2.00 / 2.13 | 0.56 | 0.0 |
| me | 1.10 / 1.28 / 1.46 | 1.38 / 1.98 / 2.24 | 1.39 / 1.76 / 1.93 | 0.15 | 0.0 |
| session_dossier | 30.25 / 31.99 / 37.02 | 31.82 / 34.56 / 48.60 | 31.97 / 34.11 / 52.50 | 4.62 | 0.0 |
| combined | 8.05 / 30.58 / 33.47 | 3.96 / 31.94 / 34.25 | 3.91 / 32.10 / 33.78 | 0.06 | 0.0 |

### Independent fixture

The cross-check used 100 Sessions, 800 Inference calls, 100 Session commit
observations and 400 CI outcomes. Each 25-second run scheduled 24 GETs/s
over 600 distinct paths. The independent pre-change contract lock covers
611 paths with operator, ingest-only and anonymous requests. All 1,833
variants matched before and under load, including full response bytes
with deterministic IDs, timestamps and a fixed Session link clock.

| Endpoint | Base | Original PR | Corrected | Base p99 gap | Errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| inventory | 3.73 / 4.17 / 6.71 | 4.88 / 6.09 / 7.41 | 5.37 / 6.38 / 6.87 | 2.30 | 0 |
| session | 34.96 / 36.93 / 58.00 | 39.84 / 43.98 / 59.35 | 41.67 / 45.66 / 73.86 | 20.58 | 0 |
| commit | 15.56 / 27.39 / 34.51 | 15.93 / 20.10 / 37.55 | 17.03 / 23.72 / 47.00 | 2.57 | 0 |
| outcome | 20.20 / 24.69 / 40.71 | 4.98 / 5.61 / 5.72 | 5.21 / 5.72 / 8.22 | 0.88 | 0 |
| failures | 19.20 / 36.12 / 38.66 | 3.67 / 4.57 / 5.72 | 5.16 / 6.05 / 6.73 | 0.39 | 0 |
| evidence | 4.49 / 4.94 / 5.50 | 5.95 / 7.42 / 8.12 | 6.31 / 7.54 / 7.66 | 0.31 | 0 |
| combined | 17.64 / 35.62 / 38.54 | 5.47 / 41.20 / 43.89 | 5.98 / 43.38 / 46.41 | 0.29 | 0 |

### What the correction retains

On the PR fixture, the correction retained 98% of the CI failures p99
saving and all of the CI outcome saving. Combined p99 moved from 33.47 ms
on base to 33.78 ms after correction. The p95 rose from 30.58 to 32.10 ms.
There was no overall gain to retain in either clean replay.

On the independent workload, the correction retained 93% of the CI outcome
p99 reduction and 97% of the CI failures reduction. Retention divides
the base-to-corrected saving by the base-to-original saving.
Combined p99 increased from 38.54 to 46.41 ms. The original PR also
regressed in this mix. The individual CI gains do not establish an
overall speedup. The mixed run fails the no-regression criterion.

### Fixture recovery

The PR's original lock expects 638 Inference calls, including 73 in its
first path-safe Session. Its documented clean seed produces 289 and 13.
This also changes the compatibility endpoint's expected 409 into a 200.
The same eight fields fail with identical actual values on the unmodified
base, the original PR and the correction. The original [CI failure](https://github.com/sediment-ai/sediment/actions/runs/50667249145)
shows the same differences. The tables above predate recovery.
The original disposable server retained the missing k6 history. The
[fixture setup](perf/README.md#frozen-fixture) now restores the inventory
before testing. All 21 cases passed against the base and corrected API
without changing the lock or verifier.

---

## Historical measurements from 79028e8

The following sections describe the earlier experiment before the
correctness review and the change to read-only k6 traffic.

Playbook run on branch `cursor/api-perf-hot-endpoints-e8ea` against a local
production-like Sediment API (`sediment server`) and its managed PostgreSQL 17
seed database. Load tests never leave this environment.

## Stack under test

| Component | Version |
| --- | --- |
| Python | 3.12.15 |
| FastAPI | 0.165.2 |
| Starlette | 1.9.0 |
| Uvicorn | 0.55.0 |
| Pydantic | 2.14.4 |
| SQLAlchemy | 2.1.9 |
| psycopg | 3.3.9 |
| PostgreSQL | 17.12 (managed by `sediment server`) |

Official guidance consulted for these versions:

- FastAPI/Starlette: keep sync DB work off the event loop where workers already
  isolate it; avoid per-request org-wide materialization.
- Uvicorn: single worker in local `sediment server`; connection budget is
  `2 × (pool_size + max_overflow)` per process.
- SQLAlchemy/psycopg3: `pool_pre_ping=True` already enabled; prefer fewer
  round trips and narrower column sets over new caches.
- PostgreSQL 17: index and planner improvements help, but new indexes require
  a reviewed migration (listed below, not applied).

## Methodology

1. Seed with `perf/scripts/seed_api.py` (24 Sessions × 12 calls, 400 CI repos,
   seed `520`) so every load iteration uses distinct Sessions/commits/run ids.
2. Freeze HTTP contracts with `perf/scripts/contract_lock.py` (status, selected
   headers, canonical body SHA after stripping volatile timestamps/ids).
3. Load with k6 `constant-arrival-rate` at **4 iterations/s**, **45 s**,
   pre-allocated 20 VUs (max 60). Report p50/p95/p99 and error rate per endpoint
   and combined. Intentional non-2xx probes are not counted as transport
   failures; `errors_combined` must stay under 1%.
4. Noise floor: run the load twice back-to-back; per-endpoint `|p99_a − p99_b|`
   is the noise. Keep a fix only if p99 improves by **>5%** and **more than**
   that noise, with no other endpoint regressing beyond noise.
5. Trace hot paths with `perf/scripts/profile_hot.py` (serial timed GETs) plus
   code inspection of the request path.

Harness lives under `perf/`; CI gate is `.github/workflows/api-perf.yml`.

## Hot endpoints

Selected from the FastAPI route map and realistic read/report/capture traffic:

| Endpoint | Path |
| --- | --- |
| health | `GET /health` |
| me | `GET /v1/me` |
| facts | `GET /v1/facts` |
| facts_session | `GET /v1/facts/session/{id}` |
| session_dossier | `GET /query/session/{id}` |
| commit | `GET /query/commit/{sha}` |
| ci_outcome | `GET /query/ci/outcome` |
| ci_failures | `GET /query/ci/failures` |
| evidence | `GET /query/evidence` |
| gateway_redelivery | `POST /ingest/gateway` (duplicate) |

## Baseline and noise floor

Pre-optimization dual runs (same seed, rate 4, 45 s):

| Run | combined p50 | combined p95 | combined p99 | error rate |
| --- | ---: | ---: | ---: | ---: |
| baseline1 | 49.3 ms | 1135.4 ms | **1302.1 ms** | 0 |
| baseline2 | 30.5 ms | 1162.6 ms | **1424.5 ms** | 0 |

Pre-optimization noise floor (max per-endpoint p99 delta): **211.6 ms**
(worst: `ci_failures`).

Post-fix-1 dual runs (kept optimization) noise floor: **30.2 ms**
(worst: `commit`).

### Per-endpoint baseline1 → after kept fix

| Endpoint | p50→p50 | p95→p95 | p99→p99 | err |
| --- | ---: | ---: | ---: | ---: |
| ci_failures | 991.6→4.4 | 1234.1→5.8 | **1376.6→9.6** | 0→0 |
| ci_outcome | 997.3→7.8 | 1302.2→10.3 | **1386.4→14.2** | 0→0 |
| commit | 4.9→35.4 | 1018.3→53.0 | **1064.1→89.3** | 0→0 |
| evidence | 6.7→7.4 | 159.2→14.3 | **196.6→28.3** | 0→0 |
| facts | 181.7→9.3 | 461.4→12.7 | **514.4→18.3** | 0→0 |
| facts_session | 158.4→4.8 | 431.4→6.8 | **500.4→8.7** | 0→0 |
| gateway_redelivery | 156.3→3.7 | 415.9→7.4 | **488.8→9.0** | 0→0 |
| health | 2.2→0.8 | 14.0→1.0 | **58.0→17.1** | 0→0 |
| me | 5.1→0.9 | 16.6→1.4 | **42.5→1.7** | 0→0 |
| session_dossier | 4.8→48.1 | 1223.7→72.9 | **1294.8→101.8** | 0→0 |
| **combined** | 49.3→6.4 | 1135.4→49.5 | **1302.1→71.1** | 0→0 |

The original run reported a combined p99 change from 1302 ms to 71 ms.
That result predates the contract corrections and is not reproducible
with the clean fixture above.

## Traces (where the p99 went)

Serial profiling before the kept fix showed CI lookups at ~30–70 ms when alone,
but under combined load their p99 exceeded 1.3 s. Code path:

1. `query_ci_outcome` / `query_ci_failures` always called
   `read_repository_context` (org-wide name-resolution population).
2. Under arrival-rate load, those scans contended on CPU/IO/pool with
   dossier/commit/facts, producing the classic “fast p50, terrible p99”
   queueing shape across nearly every endpoint.

After the kept fix, complete-identity CI paths only take
`repository_context_as_of` (max `captured_at` over identity tables) and skip
the population. Remaining session_dossier ~100 ms p99 is dossier/timeline
assembly (not addressed without structural changes).

## Original optimization (superseded)

### Fix 1 — Skip org-wide repository context on complete-identity CI reads

- **Change:** `FactStore.repository_context_as_of`; CI outcome/failures use it
  when `repo` is omitted and identity is complete (or absent). Slug resolution
  still loads full context.
- **Predicted p99:** collapse CI p99 from ~1.3 s toward serial ~30–80 ms and
  free capacity for sibling endpoints.
- **Actual:** CI outcome p99 1386→14 ms (−99%); CI failures 1377→10 ms (−99%);
  combined 1302→71 ms (−95%). Contract lock held. Kept.

## Reverted / failed experiments

### Fix 2 — Session dossier witness swap

- Attempted cheaper witness reads on the dossier path.
- **Result:** no p99 gain beyond the post-fix-1 noise floor. Reverted.

### Fix 3 — `include_raw=False` on commit decisions + pool warming

- Predicted: cheaper commit decision transfer and fewer cold-connect stalls.
- Measured at matched rate 4: combined p99 sometimes ~58–62 ms, but dual-run
  noise reached ~41 ms and `session_dossier` / `evidence` means worsened within
  noise. Absolute combined gain (~10 ms) did **not** clear the 30 ms post-fix-1
  noise floor. Reverted both pieces.

## Structural changes awaiting approval

Ranked by expected combined / hot-endpoint p99 impact. **Not applied.**

| Rank | Proposal | Expected p99 gain | Notes |
| --- | --- | ---: | --- |
| 1 | Partial indexes / covering indexes on CI run identity and Session timeline joins | 30–60% on dossier/commit under larger orgs | Requires Alembic migration; measure with `EXPLAIN (ANALYZE, BUFFERS)` first |
| 2 | Materialized Session dossier projection refreshed on Fact append | 40–70% on `session_dossier` | New derived table; must stay Facts-only authority |
| 3 | Read replica or separate reporting pool for `/query/*` | 20–40% under mixed ingest+read | Ops change; keep writer pool small |
| 4 | Shared process-local LRU for `repository_context` keyed by `(org, as_of)` | 10–25% when slug resolution dominates | Cross-request cache; invalidate on identity Facts |
| 5 | HTTP/2 or reverse-proxy keepalive tuning in front of Uvicorn | 5–15% on small responses (`me`, `health`) | Deployment-only |
| 6 | Runtime upgrade (Python 3.13 / newer uvicorn) after CI matrix support | 5–10% CPU-bound tails | Needs full test matrix |

## API design changes not made (would change responses)

- Batch CI outcome / commit endpoints
- Field selection / sparse fieldsets on dossiers
- Smaller default pages for facts/failures
- Streaming dossier or evidence payloads
- Omitting nested CI summaries from commit responses by default

## CI gate

`.github/workflows/api-perf.yml` seeds a disposable local server, verifies the
contract lock against the generated catalog, runs dual k6 loads, and fails if
p99 exceeds `perf/baselines/hot_endpoints.json` by more than
`perf/baselines/noise_floor.json`.
