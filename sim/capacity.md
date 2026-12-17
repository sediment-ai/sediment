# Measure coding agent capture

Use this benchmark to compare revisions with the same synthetic evidence.
It exercises the installed delivery helper, callback, authenticated HTTP
gateway, Basic redaction, FactStore, operational model report and bounded
DPO projection. It changes no production schema, Policy or limits.

## Reproduce

Start at the repository root with Python 3.12, uv, Git, and PostgreSQL 17
server and client binaries on PATH. Use an idle disposable cluster. The
administrative URL must have no query options. For an existing test cluster
use [the contributor setup](../CONTRIBUTING.md#local-setup) instead of
creating another one. Here is the local macOS setup used for the baseline.

```sh
export PATH="/opt/homebrew/opt/postgresql@17/bin:$PATH"
uv sync --locked
cluster=$(mktemp -d)
echo postgres > "$cluster/password"
initdb -D "$cluster/data" -U postgres --auth=scram-sha-256 \
  --pwfile="$cluster/password" --locale=C -E UTF8
pg_ctl -D "$cluster/data" -l "$cluster/log" \
  -o "-p 55420 -h 127.0.0.1 -c timezone=UTC" start
export SEDIMENT_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55420/postgres
export SEDIMENT_DATABASE_URL="$SEDIMENT_TEST_DATABASE_URL"

uv run python -m sim.capacity --profile smoke --output /tmp/smoke.json
uv run python -m sim.capacity --profile groups --groups 1 --output /tmp/one-group.json
uv run python -m sim.capacity --profile groups --output /tmp/groups.json
uv run python -m sim.capacity --profile regression --output /tmp/regression.json
uv run python -m sim.capacity --calls 50 --size 20480 --execute --output /tmp/large.json
uv run python -m sim.capacity --profile pilot --output /tmp/pilot-plan.json
uv run python -m sim.capacity --profile enterprise --output /tmp/enterprise-plan.json
SEDIMENT_CAPACITY_REGRESSION=1 uv run pytest -q sim/tests/test_capacity.py
pg_ctl -D "$cluster/data" stop
```

Each execution creates and drops two random databases. Remove the temporary
cluster directory after stopping it. No team service, proxy or model key
is needed. The example password is for a disposable loopback cluster only.

| Profile | Engineers | Sessions each | Turns | Extra earlier calls |
| --- | ---: | ---: | ---: | ---: |
| smoke | 2 | 3 | 10 | 0 |
| groups | 2 | 3 | 38 | 0 |
| regression | 2 | 3 | 10 | 50,001 |
| pilot | 100 | 24 | 100 | 0 |
| enterprise | 5,000 | 10 | 50 | 0 |

Override dimensions independently with `--developers`, `--sessions` (per
engineer), `--calls` (per Session), `--history`, `--ci-history`, `--size`
(nominal tool bytes), `--seed` and `--workers`. Use at least two Sessions.
The groups profile generates 16 distinct DPO prompt buckets and one pair
per bucket. Set `--groups N` to vary that count. For N greater than one,
use at least 6 + 2N turns. The first eight turns retain the retry scenario.

### Plan before running a large population

Pilot and enterprise only produce plans unless you add `--execute`. The
same guard applies above 10,000 full calls, 4 GiB of projected disk or
1 GiB for nominal tool size × turns squared × Sessions. Inspect the plan
before opting in. Neither population models a workday arrival rate.

`sim/capacity_metrics.py::plan` uses the checked-in smoke and large controls.
Each scenario scales measured time and bytes by the greater of call growth
and estimated payload growth. The per-call estimate uses an 8 KiB envelope
and (turn count − 1) × (tool bytes + 512) for repeated typed and raw
context. The disk estimate includes source, restored copy, WAL, dump,
selected Session staging and 4 KiB per optional metadata record. Duration
includes capture, probes, verification, compression and recovery plus
metadata setup at the regression rate. RSS uses the larger control, scaled
up for Session size and concurrency, plus the observed regression versus
smoke RSS difference scaled by population. The plan reports the higher
of the two time and disk estimates. Reference revisions identify calibration
data used at run time. Replacing baselines changes future plans.

These projections extrapolate small local observations. Nonlinear query
growth, PostgreSQL memory, backup client memory, extra temporary space,
checkpoint behavior and the one-hour timeout per native backup command
can invalidate them. Check resources on both hosts before running.
The current export ceiling is itself a barrier to qualifying either scale.

## Fixture contract

`sim.capacity_workload.payloads(session, calls, seed=520)` yields ordered
LiteLLM logging objects. Hash sorted-key Python JSON plus LF in Session
then turn order. The JSON result is also the manifest. It records seed,
dimensions, revision, dirty flag, environment, synthetic Git SHA and exact
byte-frequency tables. Compare hashes before comparing timings.

The synthetic provider substitutes only the LiteLLM logger base and supplies
logging objects. The callback clock and UUID are deterministic. Uvicorn
uses the real app and body limits with an injected scratch store and lifespan
disabled. Buffering is off. This measures loopback best-effort delivery.
A simulated failed completion and retry use different call IDs. The failure
is injected into the success callback as a logging object to exercise the
adapter. A live proxy need not forward failures. Every Session also replays
its first envelope. The first Session is the selected cohort and warmup.
Each proposal pair shares one prompt. Explicit Decisions and a synthetic
Git Push exercise attribution without changing training Policies.

Claude Code style uses explicit metadata, Codex and pi use their respective
headers. Histories include overlapping source reads, edits, shell results,
a long tail, a rewind, compaction and two forks sharing a parent read.
The first live Session supplies a read to Sessions 2 and 3 when there
are at least three Sessions per engineer. Both branches belong to that
engineer, start one second later and wait for the first delivery attempt.
Controls replace tool text with repeated characters or seeded base64.
The latter still repeats earlier turns. These are workload shapes, not
vendor traffic measurements.

The selected Session starts at 2025-01-01 UTC. Other full Sessions precede
it by a day. After backup verification, `sim.capacity_storage.history(n)`
adds empty-content Facts through the store 30 days earlier. This isolates
identity cost outside attribution lookbacks. For #523 use
`--ci-history 50001` to add unrelated CI outcomes independently. History
setup is excluded from storage, backup and HTTP rates. The regression
test requires one pair and the same ordered training rows at each phase.
See the [scoped selection measurements](scoped-selection.md) and the
[historical baseline](baseline.md).

## Read the JSON

- `before`, `probes` and `operations` run the same single-call read,
  typed Session read, report and export before, alongside and after
  other traffic. Four probes and writers share a start barrier. Times in
  `probes` are relative to the start of live ingest. A negative offset
  means the probe started first. `overlap_s` counts time with at least one
  delivery in flight, counting concurrent requests once. Only positive
  overlap earns `concurrent`. Other probes record `before`, `after` or
  `idle`. Timings are single observations.
  Query counts are SQLAlchemy statements. Fetches count server cursor
  fetchmany calls separately. Rows count result rows and streamed batches.
  `projection_s` times DPO preparation separately from bundle construction.
  `staging_bytes` measures files at projection completion.
  `peak_staging_bytes` checks all visible stage file lengths before each
  append-only record store closes, including stores removed earlier.
  Neither counts allocated filesystem blocks.
- `latency_s` reports nearest-rank percentile bucket ceilings by receipt and accepted turn.
  Geometric buckets round up by at most 1% above a 1 ns floor. Counts
  replace individual timing samples. Callback latency includes preparation.
  Ack starts at delivery. Rates exclude
  warmup and include generation, duplicate traffic and identity checks.
  CPU and peak RSS cover the benchmark and API process, excluding PostgreSQL,
  Git and backup children. Each phase samples process RSS every 5 ms and
  at its boundaries. Short peaks can be missed. Retained allocations and
  overlapping work contribute to these readings. Warmup measures capture
  without probes. The final probes run sequentially. Peak checkouts count
  pooled connections in use.
- `verified` means receipts, exact redacted reads, population, codec round
  trips and restored evidence matched. Every probe must succeed and every
  export must select the requested call and pair counts. The export also compares `training_sha256` across
  phases. It hashes each canonical JSON array of split and row body in order,
  including a trailing newline per array. Unexpected outcomes write JSON and exit nonzero.
  A capacity refusal has its own elapsed time. Missing or mismatched receipts
  fail the run. Unexpected exceptions abort it.
- Logical bytes are the stored JSON text of three payload columns. Physical
  growth covers all public tables and indexes including supporting evidence,
  excluding the Git mirror. TOAST includes its own indexes. WAL is cluster-wide
  insert LSN movement divided by logical bytes for write amplification.
  Backup is a custom-format dump restored to a second database. Ordered row
  hashes cover Sessions, calls, aliases, Decisions, Pushes and observations.
- Offline Zstd level 3 compares the same redacted payload stream with frame
  resets per field, per call, after crossing a compressed byte target at
  a call boundary, or once per Session. A frame can overshoot due to buffering.
  Fact verification reads one call at a time per Session snapshot.
  Codecs stream ordered rows and compare incremental SHA-256 digests
  per frame. Thread CPU excludes input assembly and digest comparison. Byte counts
  exclude scalar columns, offsets, indexes and database overhead. Whole
  Session is an experimental reference with finite codec window size.

## Isolate operational report dependencies

Use the same disposable PostgreSQL 17 setup. Run
`uv run python -m sim.report_capacity /tmp/report-plans` to compare both
report payloads with ten fixed calls and independent histories of 50,001
Facts. The driver checks CI retries against fixed reference payloads, measures
mirror locks and tests historical context reuse. It checks exact note
identities and intermediate work for both distinct and repeated commit
windows. Use `--count 10` for a small control. See the
[dependency inventory, plans and results](report-capacity.md).
