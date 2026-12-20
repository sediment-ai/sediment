<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# API performance report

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

Combined p99 improved **~18.3×** (1302 ms → 71 ms). Commit/session p50 rose
because the system stopped queueing behind org-wide identity scans: every
request now does its real work instead of waiting.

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

## Kept fixes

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
contract lock (with catalog-id drift allowed), runs dual k6 loads, and fails if
p99 exceeds `perf/baselines/hot_endpoints.json` by more than
`perf/baselines/noise_floor.json`.
