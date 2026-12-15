# Reliability qualification

## Contract before injection

| Boundary | Evidence and possible gap |
| --- | --- |
| Event generated | Only the independent fixture knows intent. A callback can disappear before preparation. |
| Payload prepared | Stable capture UUID and observation time survive replay of these bytes. Memory alone cannot survive exit. Oversize is terminal. |
| Durable enqueue | A committed SQLite row survives sender restart on intact storage. Strict enqueue declines on storage failure. Explicit fallback can make one best-effort attempt. Capacity declines never fall back. Expired rows lose their body during maintenance. |
| HTTP submitted | Timeout or disconnect leaves commit unknown. Authentication refusal blocks automatic replay. A transient error can delay replay until due. |
| Transaction committed | PostgreSQL owns atomic Session, Fact and alias persistence and keyed uniqueness. Keyless observations may repeat. Commit can precede response loss. |
| API acknowledged | Check stored or duplicate and retained ID. Neither a skip nor transport success proves storage. An acknowledged Fact must survive ordinary restart. |
| Sender recorded | Local terminal receipt and body removal share a transaction. Interruption before that transaction can produce redelivery. |
| Retrieved | Compare exact redacted evidence, owners and aliases. Quarantine hides Facts from ordinary reads and preserves audit history. Unavailable reads must fail visibly. |
| Derived | A consistent scoped snapshot and Policy determine eligibility. Refusal or interruption must preserve previous output. Publication is atomic per JSONL file. |

See [sender replay](../docs/adr/0017-sender-transport-replay.md) and
[capacity fixtures](capacity.md). Logical backup coverage stops at its snapshot.

## Reproduce

Use [local setup](../CONTRIBUTING.md#local-setup) with an unprivileged account,
Python 3.12, Git, uv and PostgreSQL 17. Put PostgreSQL 17's `pg_config` on PATH.
The runner uses the server and native clients from its bindir. You don't need
an existing database or a URL. Run from the checkout root.

```sh
uv sync --locked
uv run pytest -q sim/tests/test_reliability.py
uv run python -m sim.reliability --profile smoke --output smoke.json
uv run python -m sim.reliability --profile integration --scenario load --output integration.json
uv run python -m sim.reliability --scenario database-restart
uv run python -m sim.reliability --scenario lost-ack
uv run python -m sim.reliability --scenario buffer-exhaustion
uv run python -m sim.reliability --scenario backup-restore
```

Running the module opts into fault injection. Omit `--scenario` for the whole
sequence or use a matrix name for a single experiment on the seed. For the
end-to-end pytest case set `SEDIMENT_RELIABILITY=1`. Normal tests exercise
the checker with a missing acknowledged call, a duplicate, altered content,
a changed owner and a missing keyless copy. They also test CLI bounds.

| Profile | Default load seconds | Maximum seconds | Default seconds per cycle |
| --- | ---: | ---: | ---: |
| smoke | 3 | 30 | 1 |
| integration | 900 | 1800 | 4 |
| soak | 3600 | 7200 | 6 |
| extended | 10800 | 21600 | 18 |

For longer runs reserve the machine and check disk headroom first.

```sh
uv run python -m sim.reliability --profile soak --duration 3600 --output soak.json
uv run python -m sim.reliability --profile extended --duration 10800 --output extended.json
```

`--duration` controls the concurrent phase. Smoke finishes the scheduled cycles
even on a slow host. Other profiles finish the current cycle at the deadline.
Set `--calls` from 4 to 24 and `--period` in whole seconds. Outside smoke the
default period is the greater of four seconds and duration divided by 600.
The runner caps scheduled calls at 7,200 plus the initial large Session adjustment.
This bounds ledger memory and keeps the cohort below the [baseline](baseline.md)
identity ceiling. Longer defaults spread the work out. They test retention
over time at a lower rate.

### Isolation and limits

`sim/reliability/cluster.py::Cluster` initializes a private SCRAM cluster on
IPv4 loopback with no Unix socket. It verifies the data directory and controls
only the postmaster child it launched. The CLI accepts no database target.
It drops inherited PostgreSQL, Git and Sediment overrides and uses a temporary
home under a private directory. The API, sender, Mirrors, database, staging
and backup use disposable resources. Keep the directory private even for
synthetic traffic. Sender records contain pre-redaction bodies.

The preflight requires over 3 GiB free on the temporary volume, or over 6 GiB
for an hour or more, and over 1 GiB available memory. The watchdog samples
once per second. It requests cancellation above 2 GiB logical tree size or
combined process RSS, below 2 GiB disk reserve or after duration plus 180
seconds. These are sampled abort thresholds. Shared pages can count multiple
times and cleanup takes additional time. Keep space available for other jobs.
PostgreSQL limits temporary files to 64 MiB per process and statement time
to 30 seconds. Interrupt with Ctrl+C or SIGTERM for cleanup. SIGKILL or host
failure can leave files and processes behind.

### What the runner measures

- `sim/reliability/ledger.py::Ledger` prepares seed 520 provider fixtures,
  applies the capacity redaction oracle and checks the gateway's retained ID.
  The oracle shares the production normalizer and redactor. It checks a known
  canary separately. It doesn't independently certify every redaction rule.
  The SHA-256 covers the ordered synthetic gateway bodies including the
  template for the two keyless controls. Receipt and content checks are
  independent of the database's insertion order.
- Each scenario adds to the same population. Check cumulative receipts and
  intent counts under `verified`. A replay can acknowledge an existing Fact.
  The checker compares all expected calls in batches, the complete identity
  population, alias counts, ordinals, owners, typed Decisions and Edit
  observations, Quarantine visibility and audit history. The Push and commit
  observation come from the capacity Git fixture. The checker retains the
  initial observation and Quarantine records for comparison after each fault.
- `sim/reliability/load.py::sustained` sends prepared LiteLLM envelopes with
  the installed sender over authenticated HTTP. It starts with 48 calls in
  one Session, then 12 by default in each new Session. Each cycle also writes
  one Developer decision and Edit observation through FactStore and enqueues
  four duplicate requests. The training Session has ten calls and yields one
  DPO pair. Developer fixtures bypass native event translation. No live vendor
  callback or external credentials are involved.
- One writer and four concurrent probes synchronize at a barrier each cycle.
  The probes read a single call, a complete training Session, a scoped report
  and a DPO projection. The clock measures intersection with the union of
  sender HTTP intervals. It measures client concurrency, not simultaneous SQL
  execution. The runner also reads the initial large Session. Offered rate
  counts actual submissions including replays. Achieved rate counts new calls.
  This paced, closed-loop test cannot establish a maximum arrival rate.
- Latencies use capacity's 1% geometric upper buckets in seconds. Read
  `samples` in the order before, numeric cycle, held, released. Sizes and WAL
  deltas are bytes. RSS includes the in-memory ledger, API, probes and sender.
  Pool peak counts checked-out connections out of eight. Connection, lock
  and vacuum samples can miss short events. PostgreSQL tuple estimates can lag.
  The release sample follows manual VACUUM ANALYZE.
- `sim/reliability/recovery.py::backup_restore` pins the dump snapshot and
  waits for pg_dump to block on an unrelated CI table before writing again.
  RPO spans the exported snapshot to the last acknowledged source call.
  RTO starts before clean database creation and includes restore, comparisons,
  projection, authenticated duplicate and new capture, and a verified read.
  The API process, PostgreSQL installation and local Git Mirror survive this
  experiment. Provisioning replacement hosts and rebuilding Mirrors cost extra.
- A failure exits nonzero and stops the sequence. Inspect the failing scenario,
  exception class, code location and any invariant message. Later scenarios
  remain untested. Run them separately to isolate the failure. Results contain
  aggregate measurements and hashes. Keep raw database files and logs local.

## Failure matrix, December 15, 2026

[Smoke JSON](reliability/results/smoke.json) at `ea4abe8` uses PostgreSQL
17.12 and Python 3.12.16 on a 12-CPU arm64 Mac. Other tests shared CPU and
disk. These are individual observations. Timing includes sender backoff where
applicable. Restart times start when starting the postmaster, after shutdown.

| Scenario | Status | Observed result |
| --- | --- | --- |
| `load` | Pass | 72 new HTTP calls and 12 duplicates in 3.13 s. No refusal. Pending went from four to zero per cycle. |
| `disconnect` | Pass | Closed the driver connection after alias insert. HTTP 503, no visible call. Lost retrieval connection failed visibly. Write and read recovered in 34 ms. |
| `database-restart` | Pass | Immediate shutdown during insert. No partial Session. Interrupted and offline requests returned 503. Read recovered in 328 ms, queue drained in 1.937 s. A subsequent clean restart recovered reads in 90 ms. No acknowledged loss. |
| `lost-ack` | Pass | Discarded the response body after HTTP 200. Four concurrent copies and a new capture UUID with the same provider key returned the retained ID. Local retry cleared in 1.075 s. |
| `sender-restart` | Pass | Enqueue CLI exited with one pending record. A fresh CLI replayed once in 426 ms including startup. |
| `buffer-exhaustion` | Pass | Reduced entry and byte ceilings returned `buffer_full`. Over 8 MiB failed preparation. Injected ENOSPC before commit rolled back. Unsafe mode declined strict enqueue and allowed explicit direct fallback. Authentication blocked replay until deliberate retry, then drained in 15 ms. |
| `expiry` | Pass | Shortened the replay window to zero. Maintenance cleared one unacknowledged body without HTTP. |
| `saturation` | Pass | Occupied all eight connections and, separately, both query slots. Ingest and worker supervisor returned 503. Pool release to verified write and read took 21 ms. Query slots recovered. |
| `export-interruption` | Pass | Disconnected selection and injected I/O exceptions during staging, DPO validation and final replacement. Prior inode and bytes survived with no leaked scratch. Equivalent retries took 643, 469, 426 and 374 ms respectively. |
| `backup-restore` | Pass | Restored all 92 calls at cutoff, including Quarantine and keyless controls. Two later acknowledged calls absent as expected. Observed RPO 254 ms, RTO 903 ms. Resumed capture and provider dedup passed. |
| Database disk exhaustion | Untested | No isolated PostgreSQL volume quota. No host disk filling. Sender and export exceptions simulate failure. |
| Hour and multi-hour profiles | Untested | Hour preflight declined with under 6 GiB free. Extended run deferred. |

The source ended with 94 calls from 96 intents, 182 aliases, five Decisions
and three Edit observations. The two absent intents were the offline direct
attempt and the expired entry. Neither had an API acknowledgment. These are
separate from the two acknowledged calls outside the backup. Counts include
one hidden call. No production durability invariant failed in this sample.

## Priorities and follow-up reproductions

These operational risks follow from existing contracts. No new issue was filed.

1. **High impact for evidence completeness.** Run `--scenario database-restart`.
   An unbuffered attempt during downtime returns a retryable disposition, but
   no worker owns the bytes. The buffered control survives. Run `--scenario expiry`
   for the other loss boundary. Enroll replay workers where retention matters,
   monitor oldest pending age, count direct fallback and alert on terminal
   declines. Preserve the absent-intent checks and add a real stopped-worker
   deadline test before promising a retention SLA.
2. **High impact for disaster recovery.** Run `--scenario backup-restore`.
   Writes after snapshot acquisition are missing even when the dump is still
   running. Define the acceptable gap with operators. For a tighter RPO, retain
   physical base backups and continuously archive WAL off-host. Test restores
   to selected recovery points, validate segment continuity and recover Mirrors
   independently. Keep the current acknowledged suffix as a regression control.
3. **Medium impact for client retries.** Run `--scenario saturation`. Query
   capacity refusal has no Retry-After header. Admission resumes when work
   completes. Resolve the bounded retry and cancellation contract in
   [#45](https://github.com/sediment-ai/sediment/issues/45). Test client
   behavior under repeated 503s before adding automatic retries.
