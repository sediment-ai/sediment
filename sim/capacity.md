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
| smoke | 3 | 2 | 10 | 0 |
| regression | 3 | 2 | 10 | 50,001 |
| pilot | 100 | 24 | 100 | 0 |
| enterprise | 5,000 | 10 | 50 | 0 |

Override dimensions independently with `--developers`, `--sessions` (per
engineer), `--calls` (per Session), `--history`, `--ci-history`, `--size`
(nominal tool bytes), `--seed` and `--workers`. Use at least two Sessions.
Pilot and enterprise are plan-only unless you add `--execute`. The same
guard applies above 10,000 full calls or 4 GiB projected disk. Review
the JSON first. The disk heuristic reserves six copies of a Session estimate
(8 KiB per call plus three copies of growing tool text with room for the
32× outlier), plus 4 KiB per metadata record. Memory assumes twelve
Session copies, one more per worker, 256 bytes per full call for statistics
and 256 MiB base. Runtime assumes 50 calls/s. These are planning assumptions,
not bounds. Check both hosts and allow extra space for WAL, staging,
backups, restores and PostgreSQL. Pilot represents #91's population with
an assumed developer split. Neither profile simulates a workday arrival rate.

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
Its proposals share one prompt. Two Decisions and a synthetic Git Push
exercise attribution without changing training Policies.

Claude Code style uses explicit metadata, Codex and pi use their respective
headers. Histories include overlapping source reads, edits, shell results,
a long tail, a rewind, compaction and two forks sharing a parent read.
Controls replace tool text with repeated characters or seeded base64.
The latter still repeats earlier turns. These are workload shapes, not
vendor traffic measurements.

The selected Session starts at 2025-01-01 UTC. Other full Sessions precede
it by a day. After backup verification, `sim.capacity_storage.history(n)`
adds empty-content Facts through the store 30 days earlier. This isolates
identity cost outside attribution lookbacks. For #523 use
`--ci-history 50001` to add unrelated CI outcomes independently. History
setup is excluded from storage, backup and HTTP rates. The regression
test pins main's refusal. Replace that expectation with complete successful
selection when #521 lands.

## Read the JSON

- `before`, `concurrent` and `operations` run the same single-call read,
  typed Session read, report and export before, during and after other
  traffic. The concurrent sequence starts with the writers. Individual
  probes can finish after them. Timings are single warm observations.
  Query counts are SQLAlchemy statements. Fetches count server cursor
  fetchmany calls separately. Rows count result rows and streamed batches.
  Staging is visible file length at completed projection, excluding cleanup.
- `latency_s` gives nearest-rank percentiles by receipt and accepted turn.
  Callback latency includes preparation. Ack starts at delivery. Rates exclude
  warmup and include generation, duplicate traffic and identity checks.
  CPU and peak RSS cover the benchmark and API process, excluding PostgreSQL,
  Git and backup children. Peak checkouts count pooled connections in use.
- `verified` means receipts, exact redacted reads, population, codec round
  trips and restored evidence matched. Inspect operation statuses separately.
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
  Codec thread CPU excludes input assembly and equality checks. Byte counts
  exclude scalar columns, offsets, indexes and database overhead. Whole
  Session is an experimental reference with finite codec window size.
