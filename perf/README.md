<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# API performance harness

Local-only load and contract checks for Sediment's HTTP hot paths. Never point
these scripts at production or any host that can send webhooks, email, or
charges.

## Layout

| Path | Role |
| --- | --- |
| `perf/k6/hot_endpoints.js` | Loopback GETs at a fixed arrival rate across distinct query parameters |
| `perf/scripts/seed_api.py` | Seeds a realistic org and writes a generated catalog under the results directory |
| `perf/scripts/contract_lock.py` | Records/verifies status, headers, and canonical body digests |
| `perf/scripts/run_load.sh` | Runs k6 and writes normalized p50/p95/p99 summaries |
| `perf/scripts/ci_perf.sh` | Seed → contract → dual load → p99 regression gate |
| `perf/scripts/check_p99_regression.py` | Compares dual runs to `perf/baselines/` plus noise floor |
| `perf/baselines/` | Kept-optimization p99 targets and noise floor |
| `perf/contracts/` | Frozen contract lock. Never overwrite it. |

## Frozen fixture

Use a fresh disposable database for each comparison. The original contract
was recorded after k6 added 349 gateway calls. CI passes `--lock-history`
to replay these synthetic inputs and one final setup call after the 288
regular calls. `fixtures/lock_history.json` maps zero-based Session indexes
to k6 iteration numbers and ordered virtual user IDs. The call key is
`perf-k6-{iteration}-{virtual user ID}`. Ordering matters for the locked
inference list. The two slash-containing Sessions use deterministic numeric
order because their lists are outside the locked paths.

The expected inventory is 638 calls, including 73 and 72 in the first two
path-safe Sessions. Setup completes before contract verification. k6 only
issues GETs. Keep the original lock cases and canonicalization unchanged.
The seed catalog is generated on each run and is not tracked.

## Local loop

```bash
export PERF_BASE_URL=http://127.0.0.1:18000
export PERF_OPERATOR_TOKEN=...   # from the server.env of the perf root
export PERF_INGEST_TOKEN=...
./perf/scripts/ci_perf.sh
# The catalog is generated at perf/results/seed_catalog.json (gitignored).
```

See [PERF.md](../PERF.md) for methodology, kept fixes, and structural proposals.

CI runs two 100-second windows at four iterations per second. That
covers the 400 distinct CI runs and commits in the seed once per window.
The old 20-second window sampled about 80 requests per route, putting
the maximum directly into k6's interpolated p99. Both windows count
all requests, including slow responses. Thresholds are unchanged.
