<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# API performance harness

Local-only load and contract checks for Sediment's HTTP hot paths. Never point
these scripts at production or any host that can send webhooks, email, or
charges.

## Layout

| Path | Role |
| --- | --- |
| `perf/k6/hot_endpoints.js` | Loopback GETs at a fixed arrival rate across distinct query parameters |
| `perf/scripts/seed_api.py` | Seeds a realistic org of Sessions, calls, and CI outcomes |
| `perf/scripts/contract_lock.py` | Records/verifies status, headers, and canonical body digests |
| `perf/scripts/run_load.sh` | Runs k6 and writes normalized p50/p95/p99 summaries |
| `perf/scripts/ci_perf.sh` | Seed → contract → dual load → p99 regression gate |
| `perf/scripts/check_p99_regression.py` | Compares dual runs to `perf/baselines/` plus noise floor |
| `perf/baselines/` | Kept-optimization p99 targets and noise floor |
| `perf/contracts/` | Frozen contract lock. Never overwrite it. |

## Local loop

```bash
export PERF_BASE_URL=http://127.0.0.1:18000
export PERF_OPERATOR_TOKEN=...   # from the server.env of the perf root
export PERF_INGEST_TOKEN=...
./perf/scripts/ci_perf.sh
```

See [PERF.md](../PERF.md) for methodology, kept fixes, and structural proposals.
