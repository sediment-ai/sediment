# Read endpoint performance

This report summarizes the latency optimizations applied to Sediment's 14 read-only HTTP endpoints against `main` (`26103b0`, v1.2.0) without changing HTTP status codes, response headers, or JSON payloads. All changes were validated against a 101-case read-only HTTP contract lock (operator, retrieval, ingest, anonymous, and bad-input paths) and fixed-arrival-rate `k6` load tests against production-mode Uvicorn and a 20,742-row PostgreSQL 17 dataset (250 Sessions, 2,500 Inference calls, 3,000 CI outcomes, 1,500 Pushes, 1,500 Session commit observations, and 40 Quarantine records).

## Correctness invariants preserved

- **Repository evidence limits and historical visibility:** CI reads and Session dossiers check the organization-wide count of visible source roles (counting both pull request roles) and the separate rename limit before using compact witness context. Sessions without commits still enforce these limits; oversized populations return HTTP 409.
- **Exact CI selectors require a visible name:** An exact repository ID selector skips full witness resolution only when a visible CI Fact declares a name at the requested boundary. Otherwise the witness resolver checks other Facts and renames. A missing explicit boundary uses the latest visible repository capture.
- **Bounded evidence and snapshot isolation (ADR 0020):** Total evidence byte budgets are verified before transferring message payloads (including when repository mirrors are absent on explicit-boundary attribution share reads), `encode_evidence_json` restricts its C `JSONEncoder` fast path to payloads whose aggregate worst-case ASCII JSON byte bound fits within `min(max_bytes, 512 KiB)` (preserving `1.13 MiB` peak memory on oversized Unicode collections, matching `main`), SQLAlchemy statement reuse retains only parameterized SQL shapes with zero cross-request data caching, and timestamp columns stay native.
- **No migrations, capacity changes, or contract changes:** No Alembic migration, worker slot/queue change (`QUERY_SLOTS = 2` with zero admission queue preserved per ADR 0020), timeout, retry, or cross-request data cache was added. `packages/core` uses `psycopg[binary]>=3.3.9` so libpq row decoding runs in C rather than pure-Python `ctypes`.

## Benchmark results on `main` (`26103b0`)

### Matched local three-way comparison (macOS arm64, worse of two trials)

Each cell shows **p50 / p95 / p99 in ms** (worse of two trials) on identical seeded PostgreSQL 17 databases (`UTF8`, `C` locale) and a single production Uvicorn process.

| Endpoint | `main` (`26103b0`) | `#578` | `#579` | `main` p99 gap | `#579` p99 change |
|---|---:|---:|---:|---:|---:|
| `v1_me` | 1.70 / 3.80 / 5.61 | 2.03 / 3.02 / 3.84 | 2.35 / 3.02 / 4.10 | 2.80 | -26.8% |
| `v1_facts` | 36.89 / 37.93 / 51.73 | 36.31 / 37.64 / 50.07 | 11.45 / 13.53 / 20.03 | 1.01 | -61.3% |
| `v1_session_facts` | 6.15 / 7.36 / 8.59 | 5.50 / 7.69 / 8.53 | 5.53 / 6.54 / 8.29 | 0.15 | -3.4% |
| `v1_session_inference_calls` (30s check) | 5.81 / 7.11 / 7.99 | 5.51 / 7.02 / 7.86 | 5.36 / 6.79 / 7.64 | 0.05 | -4.4% |
| `query_ci_outcome` | 235.98 / 246.29 / 262.06 | 235.32 / 263.12 / 269.10 | 42.08 / 54.25 / 62.01 | 17.91 | -76.3% |
| `query_ci_failures` | 159.35 / 217.22 / 222.41 | 152.54 / 207.05 / 211.56 | 40.21 / 47.54 / 49.66 | 12.67 | -77.7% |
| `query_session_dossier` | 251.64 / 292.28 / 295.69 | 247.32 / 288.74 / 300.01 | 64.23 / 76.37 / 85.29 | 13.42 | -71.2% |
| `query_commit` | 72.40 / 78.14 / 79.94 | 71.47 / 74.67 / 75.35 | 50.80 / 53.95 / 69.46 | 1.71 | -13.1% |
| `query_evidence_inventory` | 11.10 / 13.29 / 14.11 | 11.08 / 13.02 / 14.13 | 8.03 / 9.36 / 13.77 | 0.60 | -2.4% |
| `query_evidence_manifest` | 9.52 / 12.17 / 13.84 | 10.62 / 12.25 / 16.07 | 7.79 / 9.41 / 13.29 | 0.12 | -3.9% |
| `query_evidence_read` | 10.22 / 12.43 / 13.36 | 10.28 / 11.90 / 12.51 | 7.31 / 9.24 / 11.23 | 0.53 | -16.0% |
| `query_context_discover` | 57.25 / 61.27 / 61.85 | 55.86 / 60.23 / 63.10 | 51.92 / 56.48 / 59.70 | 1.00 | -3.5% |
| `query_context_selected` | 19.94 / 22.47 / 23.66 | 19.02 / 22.24 / 24.48 | 16.72 / 19.54 / 22.34 | 0.12 | -5.6% |
| `reports_model_outcomes` | 301.61 / 382.59 / 396.02 | 287.91 / 379.53 / 386.19 | 246.10 / 338.53 / 343.40 | 13.80 | -13.3% |
| **Combined (20 RPS)** | **48.52 / 8425.62 / 9815.63** | **32.48 / 2513.41 / 3062.32** | **7.44 / 48.09 / 304.05** | **28.94** | **-96.9%** |

### Hosted 4-vCPU Linux runner comparison (`ubuntu-24.04`)

| Endpoint | `main` p99 (ms) | `#579` p99 (ms) | Errors (`main` → `#579`) | p99 change |
|---|---:|---:|---:|---:|
| `query_ci_outcome` | 11,147.2 | 67.2 | 0.0% → 0.0% | -99.4% |
| `query_ci_failures` | 13,059.4 | 56.9 | 0.0% → 0.0% | -99.6% |
| `query_session_dossier` | 7,162.1 | 127.1 | 87.5% → 0.0% | -98.2% |
| `v1_facts` | 109.7 | 22.3 | 0.0% → 0.0% | -79.7% |
| `v1_session_facts` | 9.6 | 4.0 | 0.0% → 0.0% | -58.7% |
| `v1_session_inference_calls` | 4.8 | 4.3 | 0.0% → 0.0% | -9.7% |
| `query_commit` | 109.9 | 58.1 | 0.0% → 0.0% | -47.1% |
| `query_evidence_inventory` | 12.1 | 6.1 | 0.0% → 0.0% | -49.0% |
| `query_evidence_manifest` | 8.2 | 6.3 | 0.0% → 0.0% | -24.0% |
| `query_evidence_read` | 8.0 | 6.0 | 0.0% → 0.0% | -24.6% |
| `reports_model_outcomes` (1 RPS) | 921.7 | 787.5 | 0.0% → 0.0% | -14.6% |
| **Combined (10 RPS)** | **12,262.5** | **710.9** | **37.1% → 2.0%** | **-94.2%** |

## Scoped repository evidence (`#595`)

`FactStore.read_repository_evidence` replaces the witness union and the org-wide
limit check that later sections describe. One local run on PostgreSQL 17.12
(Apple silicon) used 50,001 repositories with one Push each, plus 200,000 CI
attempts in one of them. The earlier reader refused this organization.

| Selection | Rows returned | Time (ms) |
|---|---:|---:|
| One quiet repository, by ID | 1 | 21 |
| One quiet repository, by name | 1 | 11 |
| One source Fact | 1 | 6 |
| The repository with 200,000 CI attempts | 2 | 42 |
| Whole organization (organization-wide Derivations) | 250,001 | 1,273 |

The plans for a quiet repository, by ID or name, scan neither Pushes nor CI
outcomes sequentially. The busy repository owns every CI outcome in this
database, so PostgreSQL scans that table for it.

## Worker saturation investigation (`#584`, `a5de2a9`)

### Limiting resource and route-level 503 attribution

Tracing admission, queue time, SQL, derivation, and serialization against merged `main` (`a5de2a9`) using the historical `b31df26` read-only harness (kept outside required CI) identified **two distinct saturation paths** hitting `WorkerSupervisor`'s `QUERY_SLOTS = 2` (zero admission queue, immediate HTTP 503) combined with CPython GIL serialization across worker threads (`1.03x` 2-thread speedup on `a5de2a9` for four sequential vs. concurrent `model-outcomes` reports: `728.6 ms` sequential vs. `710.1 ms` 2-thread wall time; per-request average jumped from `182.1 ms` to `330.4 ms`):

1. **Isolated `GET /v1/reports/model-outcomes` (2 RPS):** On `a5de2a9`, Window 4 (600 calls) took `242.5 ms` locally (`348–524 ms` p50/p99 on faster hosted Linux; `820–1,367 ms` with `2/16` and `3/17` HTTP 503s in run `50698042666`). Serialization was negligible (`0.06–0.13 ms`). The time went to:
   - `1,044` `yield_per=1` `FETCH 1` server-cursor round-trips in `_read_report_calls` (`84.3 ms`: `44.1 ms` cohort + `40.2 ms` mirror-absent `report_share_candidates` + tokenization).
   - Pure-Python `psycopg` (`psycopg.pq.__impl__ == "python"` `ctypes`) row decoding (`~56 ms`, holding the GIL).
   - `read_repository_context_witnesses` executing 7 separate `SELECT DISTINCT ON` sort queries plus 1 rename query (`22.5 ms`, doubled in round-trips by per-statement `set_config('statement_timeout', ...)`).
   - `attach_edit_retention`'s `O(N^2)` `sibling_paths` comprehension (`~14 ms`).
   - Redundant `RepositoryContext` / Pydantic `TypeAdapter.validate_python` calls (`24,936` calls) and `normalize_org_id` (`4,761` calls) in `ReportSources.include` and `resolve_repository_rows`.
   - 5× repeated `quarantine_revision` queries inside one `REPEATABLE READ READ ONLY` snapshot and unneeded `raw` decision hydration in `model_report_payload`.
2. **Mixed `ALL_TOGETHER` (20 RPS):** Route attribution proved **`reports_model_outcomes` received 0 HTTP 503s in `ALL_TOGETHER`** (it sits at slot 52 of the 53-slot `weightedPool`, followed by 30 non-worker requests = 1,500 ms). Mixed 503s instead hit sibling worker-pool routes clustered back-to-back at 50 ms spacing:
   - On `ubuntu-24.04` (`base-b` in run `50798103300`), the mixed 503 hit **`query_commit` (1/18)** right behind three back-to-back `query_session_dossier` requests (`79–123 ms`).
   - In a 3×-equivalent local stress test (`6 RPS` reports / `60 RPS` mixed, reproducing hosted run `50698042666`'s `18.8%` isolated report 503s and `5.7%` mixed 503s), `a5de2a9`'s `51/901` mixed 503s attributed to **`query_context_selected` (31/51, 61%)** blocked by two concurrent `query_context_discover` requests, **`query_session_dossier` (13/51, 25%)**, **`query_commit` (6/51, 12%)**, and **`query_evidence_inventory` (1/51, 2%)**, with **`0/51` on `reports_model_outcomes`**.

### Matched `ubuntu-24.04` Linux comparison (`a5de2a9` vs `#585` initial `0be319f`, run `50798103300`)

Two interleaved trials per revision (`base-a`, `candidate-a`, `candidate-b`, `base-b`) at unchanged arrival rates on the same `ubuntu-24.04` runner and maintained PostgreSQL 17 image (`101/101` contract lock matched byte-for-byte). Both candidate trials recorded **0 HTTP 503s, 0 other errors, and 0 dropped arrivals** across all 14 isolated routes and combined `ALL_TOGETHER`. (Measured on `0be319f` before the three review fixes; see the post-fix matched comparison below for the ~2–7 ms SQL budget-preflight trade-off on mirror-absent `reports_model_outcomes`.)

| Endpoint | RPS | `a5de2a9` Trial 1 / 2 p50 / p95 / p99 (ms) | `#584` Trial 1 / 2 p50 / p95 / p99 (ms) | Worse p99 change | 503s (`a5de2a9` → `#584`) |
|---|---:|---|---|---|---|
| `v1_me` | 60 | 0.82/1.19/1.48 · 0.84/1.17/1.41 | 0.84/1.32/1.56 · 0.82/1.14/1.44 | +5.4% (+0.08 ms) | 0, 0 → 0, 0 |
| `v1_facts` | 20 | 6.51/7.47/11.35 · 7.09/8.28/11.95 | 6.38/7.35/11.76 · 6.64/7.83/11.01 | -1.6% | 0, 0 → 0, 0 |
| `v1_session_facts` | 40 | 2.58/3.14/3.35 · 2.63/3.06/3.35 | 2.47/3.08/3.31 · 2.51/3.06/3.33 | -0.6% | 0, 0 → 0, 0 |
| `v1_session_inference_calls` | 40 | 2.84/3.33/3.73 · 3.16/3.74/4.04 | 2.56/3.25/3.68 · 2.59/3.17/3.50 | -8.9% | 0, 0 → 0, 0 |
| `query_ci_outcome` | 4 | 24.32/42.73/53.13 · 43.92/47.31/55.36 | 16.17/18.95/29.66 · 13.97/18.89/30.32 | **-45.2%** | 0, 0 → 0, 0 |
| `query_ci_failures` | 4 | 33.68/41.21/43.71 · 35.96/43.59/46.49 | 16.14/17.74/18.17 · 15.93/17.70/18.17 | **-60.9%** | 0, 0 → 0, 0 |
| `query_session_dossier` | 4 | 61.07/78.88/104.72 · 66.32/88.00/107.40 | 33.01/37.31/55.57 · 32.10/35.52/55.37 | **-48.3%** | 0, 0 → 0, 0 |
| `query_commit` | 4 | 43.41/46.25/47.34 · 45.12/47.85/48.06 | 16.63/17.71/23.23 · 16.64/17.47/22.87 | **-51.7%** | 0, 0 → 0, 0 |
| `query_evidence_inventory` | 15 | 4.23/4.89/5.26 · 4.23/4.81/5.54 | 3.62/4.28/4.38 · 3.66/4.25/4.87 | -12.1% | 0, 0 → 0, 0 |
| `query_evidence_manifest` | 15 | 3.90/4.29/4.45 · 4.28/4.95/5.25 | 3.42/4.12/4.54 · 3.62/4.27/4.52 | -13.5% | 0, 0 → 0, 0 |
| `query_evidence_read` | 15 | 3.58/4.24/4.77 · 4.31/4.99/5.62 | 3.59/4.16/4.45 · 3.81/4.64/5.75 | +2.3% (within noise) | 0, 0 → 0, 0 |
| `query_context_discover` | 4 | 52.39/57.75/60.49 · 51.80/67.11/71.38 | 37.01/50.60/81.16 · 38.55/51.39/71.65 | p50 **-26%**, p95 **-23%** (within 10.9 ms noise) | 0, 0 → 0, 0 |
| `query_context_selected` | 8 | 11.82/15.04/17.43 · 12.62/14.55/17.95 | 9.38/11.64/14.79 · 11.00/13.14/15.64 | -12.9% | 0, 0 → 0, 0 |
| **`reports_model_outcomes`** | **2** | **347.75/511.45/517.14 · 337.67/489.62/524.16** | **136.64/186.02/194.33 · 128.70/204.38/213.91** | **-59.2%** | **0, 0 → 0, 0** |
| **`ALL_TOGETHER`** | **20** | **4.07/82.00/441.64 · 4.21/78.56/459.53** | **3.86/35.63/141.71 · 4.39/35.94/147.32** | **-67.9%** | **0, 1 (`query_commit`) → 0, 0** |

Per-route mixed (`ALL_TOGETHER`, 20 RPS) worker-pool latencies on `ubuntu-24.04` (Trial 1 / Trial 2 p50):
- `reports_model_outcomes`: `470.15 / 493.84 ms` → **`148.98 / 155.81 ms`** (`0` 503s)
- `query_session_dossier`: `81.23 / 79.42 ms` → **`31.85 / 33.66 ms`** (`0` 503s)
- `query_commit`: `46.00 / 45.54 ms` (`0 / 1` 503) → **`14.28 / 15.20 ms`** (`0 / 0` 503s)
- `query_context_discover`: `51.23 / 58.65 ms` → **`36.37 / 38.75 ms`** (`0` 503s)
- `query_context_selected`: `12.56 / 13.02 ms` → **`9.34 / 9.33 ms`** (`0` 503s)

### Matched local comparison after review fixes (macOS arm64, `a5de2a9` vs updated `#585`)

Four interleaved trials (`main` T1, `#585` T1, `main` T2, `#585` T2) on identical seeded PostgreSQL 17 (`sediment_perf`) and production Uvicorn (`QUERY_SLOTS = 2`, zero admission queue). Both historical contract locks passed without re-recording (`perf/contract_snapshot.json`: `101/101` live comparisons identical; `perf/contracts/hot_endpoints.lock.json`: `21/21` cases). All trials recorded **0 HTTP 503s, 0 other errors, and 0 dropped arrivals**.

| Endpoint | RPS | `a5de2a9` Trial 1 / 2 p50 / p95 / p99 (ms) | Updated `#585` Trial 1 / 2 p50 / p95 / p99 (ms) | Worse p99 change | 503 / OErr / Dropped |
|---|---:|---|---|---|---|
| `v1_me` | 60 | 2.60/3.38/4.33 · 1.93/2.70/3.12 | 2.71/3.93/5.10 · 2.03/2.78/3.55 | +17.8% (+0.77 ms, within 1.21 ms noise) | 0 / 0 / 0 |
| `v1_facts` | 20 | 10.58/13.41/19.36 · 10.35/12.77/18.99 | 9.91/13.46/14.87 · 9.83/13.07/19.04 | -1.7% | 0 / 0 / 0 |
| `v1_session_facts` | 40 | 5.02/6.98/7.88 · 4.75/6.55/7.33 | 4.64/7.08/8.26 · 4.52/6.04/7.00 | +4.8% (within 0.55 ms noise) | 0 / 0 / 0 |
| `v1_session_inference_calls` | 40 | 5.40/7.19/7.83 · 4.78/6.70/7.17 | 4.74/6.94/7.84 · 4.25/6.30/7.38 | +0.1% (within 0.66 ms noise) | 0 / 0 / 0 |
| `query_ci_outcome` | 4 | 35.45/51.07/55.97 · 33.58/51.44/53.65 | 16.08/26.69/26.85 · 19.08/26.82/35.69 | **-36.2%** | 0 / 0 / 0 |
| `query_ci_failures` | 4 | 39.72/45.45/48.50 · 39.99/47.83/48.88 | 22.76/27.21/29.69 · 24.39/27.99/28.77 | **-39.3%** | 0 / 0 / 0 |
| `query_session_dossier` | 4 | 61.98/75.59/99.28 · 61.56/74.49/102.74 | 37.43/39.82/41.07 · 37.30/40.80/51.18 | **-50.2%** | 0 / 0 / 0 |
| `query_commit` | 4 | 49.36/51.27/51.74 · 50.44/52.98/53.59 | 22.24/24.35/24.82 · 22.49/25.19/29.56 | **-44.8%** | 0 / 0 / 0 |
| `query_evidence_inventory` | 15 | 8.40/10.12/10.94 · 7.74/9.47/9.89 | 6.64/8.86/9.46 · 7.26/8.61/9.24 | **-13.5%** | 0 / 0 / 0 |
| `query_evidence_manifest` | 15 | 8.40/9.84/10.69 · 7.77/9.71/11.30 | 6.98/9.01/10.22 · 7.19/8.44/9.86 | **-9.6%** | 0 / 0 / 0 |
| `query_evidence_read` | 15 | 8.61/10.61/12.54 · 7.91/9.49/9.78 | 7.09/8.99/10.00 · 7.45/8.80/9.90 | **-20.3%** | 0 / 0 / 0 |
| `query_context_discover` | 4 | 50.93/55.31/58.84 · 52.42/55.85/56.70 | 46.13/49.15/50.20 · 44.00/51.22/62.36 | p50 **-12.0%**, p95 **-8.3%** (mixed p99 **-33.6%**) | 0 / 0 / 0 |
| `query_context_selected` | 8 | 17.95/20.22/20.99 · 17.64/20.52/22.91 | 15.22/18.35/32.99 · 14.72/17.86/19.35 | p50 **-15.2%**, p95 **-10.6%** (T1 single-req spike; mixed p99 **-34.9%**) | 0 / 0 / 0 |
| **`reports_model_outcomes`** | **2** | **225.79/309.87/310.16 · 226.86/307.27/307.84** | **101.40/130.27/130.58 · 103.68/138.35/141.63** | **-54.3%** | **0 / 0 / 0** |
| **`ALL_TOGETHER`** | **20** | **7.75/44.22/269.64 · 7.16/43.65/280.83** | **6.77/27.02/93.75 · 6.76/27.51/93.48** | **-66.6%** | **0 / 0 / 0** |

**Post-fix trade-offs and memory verification:**
- Adding the SQL payload-budget preflight (`check_only=True` in `report_share_candidates` and `read_attribution_candidates`) when mirrors are absent preserves exact `OperationalReportLimitExceeded` / HTTP 409 row-limit and byte-budget semantics while still skipping payload transfer, hydration, and tokenization. Cost vs. the earlier unguarded early return (`0be319f`): `~+2–7 ms` on `reports_model_outcomes` (`134.14 ms` → `141.63 ms` worse local p99; still **-54.3%** vs. `main`), with `ALL_TOGETHER` p99 unchanged (`94.66 ms` → `93.75 ms`, **-66.6%** vs. `main`).
- Bounding the `encode_evidence_json` C fast path by aggregate worst-case ASCII byte budget (`<= min(max_bytes, 512 KiB)`, charging 6 bytes/char for ASCII and 12 bytes/char for non-ASCII) reduced `tracemalloc` peak memory on `{"items": ["😀" * 1024] * 1024}` (`max_bytes = 1 MiB`) from **`24.01 MiB`** (`0be319f`) back to **`1.13 MiB`** (identical to `main`'s `1.13 MiB`) while preserving the fast path for normal bounded responses.

## Kept optimizations

1. **Single-pass repository boundary and witness context (`apps/api/sediment_api/routers/query.py`, `packages/core/sediment_core/store.py`):** Added `FactStore.repository_context_boundary` / `repository_context_as_of` (`_CI_CONTEXT_SUMMARY`) so exact-ID CI lookups with a visible CI name skip full witness loading, while slug selectors and Session dossiers use `read_repository_witness_context` after checking org-wide limits. Skipped empty `compute_allocations`, empty `observations`, and empty `read_delivery_summaries` round-trips on Session dossiers.
2. **Unified HashAggregate witness read, snapshot quarantine caching, and batched report cursor (`packages/core/sediment_core/store.py`):** Rewrote `read_repository_context_witnesses` into a cached parameterized `UNION ALL` statement using a shared `_active_quarantined_cte` and `GROUP BY` + `min(pk)` HashAggregates instead of 7 separate `DISTINCT ON` sorts (2 queries instead of 8–10); cached `quarantine_revision(org_id)` strictly within each `REPEATABLE READ READ ONLY` `_FactSnapshot` (5 queries → 1); increased `_read_report_calls` batching from `yield_per=1` to `yield_per=256` after byte-budget preflight (cutting 600 `FETCH 1` round-trips to 3); and consolidated `_stream_context_scan` preflight/metadata queries (10 → 3 for discovery, 5 → 2 for selected) while keeping `yield_per=1` on the content stream.
3. **Derivation and summary-report hot paths (`packages/derive/sediment_derive/attribution_share.py`, `packages/derive/sediment_derive/attribution.py`, `packages/derive/sediment_derive/survival.py`, `packages/derive/sediment_derive/repository_identity.py`, `packages/export/sediment_export/operational_scope.py`, `packages/export/sediment_export/attributed_completions.py`, `packages/export/sediment_export/outcome_report.py`, `apps/api/sediment_api/services/operational_reports.py`):** Kept SQL row-limit and byte-budget preflight checks (`check_only=True`) on mirror-absent explicit-boundary attribution share reads while skipping payload transfer, hydration, and tokenization; replaced `attach_edit_retention`'s `O(N^2)` `sibling_paths` comprehension with a single `O(N)` pass; added call-local validation caching in `resolve_repository_rows` and fast field comparison in `RepositoryContext.resolve_fact` / `resolve_reference`; and added `hydrate_raw=False` for the summary-only `model_report_payload` path so it avoids re-reading raw `DeveloperDecision` payloads.
4. **Native libpq C extension (`packages/core/pyproject.toml`, `uv.lock`):** Switched `psycopg>=3.3.9` to `psycopg[binary]>=3.3.9`, replacing pure-Python `pq_ctypes` row decoding with C (`psycopg.pq.__impl__ == "binary"`), cutting report latency by ~35% and restoring positive 2-thread scaling (`0.84x` → `1.22x`).
5. **Hot validator, encoder, and CI resolution fast paths (`packages/core/sediment_core/models.py`, `packages/core/sediment_core/evidence.py`, `packages/derive/sediment_derive/ci_resolution.py`):** Pre-compiled `_FORGE_HOST_RE`, `_PROVIDER_REPOSITORY_ID_RE`, and `_COMMIT_SHA_RE`; added an aggregate-budget-bounded C `JSONEncoder` fast path in `encode_evidence_json` (`<= min(max_bytes, 512 KiB)` worst-case ASCII bytes and `<= 1,024` chars per string) while falling back to streaming `_json_chunks` for larger or Unicode-heavy payloads and preserving `non_finite_number` precedence; and kept the single-outcome fast path in `_run_identity`.

## Reverted experiments

- **Combining context-discovery preflight checks:** Reverted after local matched trials showed `query_context_discover` (61.74 ms) and `query_context_selected` (23.24 ms) missed their targets with regressions on Session facts and evidence reads.
- **Moving two in-memory FastAPI dependencies off the thread pool:** Reverted after `query_context_discover` and `query_context_selected` rose to 64.70 ms and 33.01 ms.

## Structural changes awaiting approval

Ranked by expected p99 impact on top of this branch. None were applied because they change dependencies, database migrations, concurrency bounds, caching architecture, or deployment topology.

| Rank | Structural change | Affected endpoints | Expected p99 impact | Notes and ADR constraints |
|---:|---|---|---|---|
| 1 | **Native ASGI server loop (`uvicorn[standard]` with `uvloop` and `httptools`)** | Small `v1_*` reads and high-RPS HTTP parsing | -20% to -40% on small `v1_*` reads | Adds compiled event-loop and HTTP parser wheels (`psycopg[binary]` is already enabled in `#584`). |
| 2 | **Composite and covering PostgreSQL indexes (Alembic migration)** | `query_ci_outcome`, `query_ci_failures`, `query_commit`, `query_session_dossier`, `v1_facts` | -40% to -50% on CI, commit, and dossier reads; keeps latency flat as orgs grow 10x to 100x | Add covering indexes on `fact_quarantine (org_id, fact_table, fact_id, quarantine_revision DESC) INCLUDE (action)`, `ci_outcomes (org_id, result, captured_at DESC, outcome_id DESC)`, and `(org_id, repository_provider, repository_host, repository_id, commit_sha)` across `ci_outcomes`, `pushes`, and `session_commit_observations`. |
| 3 | **Horizontal API replicas and tunable `QUERY_SLOTS`** | `reports_model_outcomes`, `query_session_dossier`, mixed bursts | 2x to 4x higher concurrent report/query headroom with zero HTTP 503 rejections | ADR 0020 pins `QUERY_SLOTS = 2` per single-host process; scale horizontally behind a load balancer first. |
| 4 | **Shared read-through cache keyed by `(org_id, quarantine_revision, as_of)`** | `v1_facts`, `query_ci_*`, `query_commit`, `reports_model_outcomes` | `v1_facts` ~20 → ~3–5 ms; repeated report windows ~340 → ~5–15 ms | Conflicts with ADR 0001 / ADR 0020 unless explicitly scoped as ephemeral read-through cache invalidated on Fact ingest and Quarantine writes. |
| 5 | **Read replicas, co-located API/DB region, and HTTP/2 + TLS 1.3 at edge** | All read endpoints in multi-node production | Isolates analytical report scans from ingest writes and removes cross-AZ / TLS handshake overhead | Requires `LSN` or `quarantine_revision` fencing for read-your-writes on `v1_facts/session/{id}`. |
| 6 | **Prepared statements (`prepare_threshold=1`) and connection warm-up on startup** | Cold-start p99 across all endpoints | Eliminates first-request SQL planning and pool checkout spikes right after deploy | Note PgBouncer transaction pooling requires `prepare_threshold=None`. |

## Recommended API design changes (not made)

These changes alter HTTP response schemas, defaults, or wire framing and were therefore excluded:

1. **Field selection (`?fields=`) and summary-only views** on `GET /query/session/{session_id}` and `GET /v1/reports/model-outcomes`.
2. **Batch commit and evidence endpoints** (for example `POST /query/commits/batch`) to amortize witness-context resolution across multiple commits.
3. **Smaller default pages and keyset cursor pagination** on `GET /query/session/{session_id}` timelines.
4. **Streaming responses (NDJSON or SSE)** for `POST /query/context/discover` and `GET /v1/reports/model-outcomes`.
5. **Conditional GET (`ETag` / `If-None-Match`)** keyed on `quarantine_revision` and latest `captured_at` for `304 Not Modified` responses.
