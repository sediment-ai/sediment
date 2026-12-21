# Read endpoint performance

This report summarizes the latency optimizations applied to Sediment's 14 read-only HTTP endpoints against `main` (`26103b0`, v1.2.0) without changing HTTP status codes, response headers, or JSON payloads. All changes were validated against a 101-case read-only HTTP contract lock (operator, retrieval, ingest, anonymous, and bad-input paths) and fixed-arrival-rate `k6` load tests against production-mode Uvicorn and a 20,742-row PostgreSQL 17 dataset (250 Sessions, 2,500 Inference calls, 3,000 CI outcomes, 1,500 Pushes, 1,500 Session commit observations, and 40 Quarantine records).

## Correctness invariants preserved

- **Repository evidence limits and historical visibility:** CI reads and Session dossiers check the organization-wide count of visible source roles (counting both pull request roles) and the separate rename limit before using compact witness context. Sessions without commits still enforce these limits; oversized populations return HTTP 409.
- **Exact CI selectors require a visible name:** An exact repository ID selector skips full witness resolution only when a visible CI Fact declares a name at the requested boundary. Otherwise the witness resolver checks other Facts and renames. A missing explicit boundary uses the latest visible repository capture.
- **Bounded evidence and snapshot isolation (ADR 0020):** Total evidence byte budgets are verified before transferring message payloads, SQLAlchemy statement reuse retains only parameterized SQL shapes with zero cross-request data caching, and timestamp columns stay native.
- **No migrations or contract changes:** No Alembic migration, dependency upgrade, timeout, retry, or cross-request data cache was added.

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

## Kept optimizations

1. **Single-pass repository boundary and witness context (`apps/api/sediment_api/routers/query.py`, `packages/core/sediment_core/store.py`):** Added `FactStore.repository_context_boundary` / `repository_context_as_of` (`_CI_CONTEXT_SUMMARY`) so exact-ID CI lookups with a visible CI name skip full witness loading, while slug selectors and Session dossiers use `read_repository_witness_context` after checking org-wide limits. Skipped empty `compute_allocations`, empty `observations`, and empty `read_delivery_summaries` round-trips on Session dossiers.
2. **Non-correlated Quarantine anti-joins and coalesced SQL reads (`packages/core/sediment_core/store.py`):** Replaced correlated per-row `fact_quarantine` `NOT EXISTS` subqueries with non-correlated `DISTINCT ON` anti-joins and shared CTEs; unified `read_repository_context_witnesses`, `count_fact_inventory`, `read_evidence_inventory`, and `_session_dossier_timeline` into single SQL round-trips; guarded SQL round-trip counts with deterministic unit tests in `packages/core/tests/test_store.py` and `apps/api/tests/test_query.py`.
3. **Reusable parameterized SQLAlchemy statements (`packages/core/sediment_core/store.py`):** Pre-built parameterized statements for `_INVENTORY_STATS`, `_INVENTORY_METADATA`, `_SESSION_COUNTS`, `_evidence_statements`, and `_inference_summary_statement` so hot reads avoid rebuilding SQLAlchemy ASTs while retaining zero cross-request data.
4. **Hot validator, encoder, and CI resolution fast paths (`packages/core/sediment_core/models.py`, `packages/core/sediment_core/evidence.py`, `packages/derive/sediment_derive/ci_resolution.py`):** Added an `isascii()` + UTF-8 check in `_scalar_identity`, compiled `_COMMIT_SHA_RE` in `normalize_commit_sha`, a single-chunk public `json.JSONEncoder(ensure_ascii=True).encode` fast path for short strings (<= 1,024 chars) in `_json_chunks`, and a single-outcome fast path in `_run_identity`.

## Reverted experiments

- **Combining context-discovery preflight checks:** Reverted after local matched trials showed `query_context_discover` (61.74 ms) and `query_context_selected` (23.24 ms) missed their targets with regressions on Session facts and evidence reads.
- **Moving two in-memory FastAPI dependencies off the thread pool:** Reverted after `query_context_discover` and `query_context_selected` rose to 64.70 ms and 33.01 ms.

## Structural changes awaiting approval

Ranked by expected p99 impact on top of this branch. None were applied because they change dependencies, database migrations, concurrency bounds, caching architecture, or deployment topology.

| Rank | Structural change | Affected endpoints | Expected p99 impact | Notes and ADR constraints |
|---:|---|---|---|---|
| 1 | **Native C/Rust extensions (`psycopg[c]` + `uvicorn[standard]` with `uvloop` and `httptools`)** | All 14 endpoints, especially `reports_model_outcomes` and `query_context_discover` | -30% to -40% on report/context p99; -30% to -50% on small `v1_*` reads | Adds compiled wheels to `pyproject.toml` and `uv.lock`; eliminates pure-Python `psycopg` `pq_ctypes` decoding overhead. |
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
