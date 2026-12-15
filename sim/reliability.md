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

Choose a new output path for each run. The runner refuses an existing file or symlink.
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
IPv4 loopback with no Unix socket. It passes the temporary password to initdb through a pipe.
Before connecting it checks the ready postmaster PID, directory and port.
It checks the resolved data directory over SQL and its filesystem identity
on restart. Only the postmaster child it launched receives shutdown signals.
During offline delivery the harness holds the port and closes each connection
before authentication. This tests a stopped database with a reset connection.
It does not measure network blackholes. The CLI accepts no database target.
It drops inherited PostgreSQL, Git, Uvicorn and Sediment overrides, disables
API dotenv loading and runs sender helpers from the private temporary home. The API, sender, Mirrors, database, staging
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
failure can leave files and processes behind. Cleanup refuses to delete a
replaced workspace or a directory with a remaining postmaster PID file.
The watchdog fails the run if its sampling thread reports an error. It cannot
enforce a hard quota or interrupt a blocked kernel operation. Use a dedicated
host or external resource limits for stronger containment.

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

## Adversarial review, December 15, 2026

[Reviewed smoke results](reliability/results/review-smoke.json) at `49eec86`
cover eleven scenarios. All passed. The source contained 96 calls from 98
intents, including two keyless controls. The offline direct attempt and the
expired entry remained absent. Both lacked API acknowledgment. The restore
gap below concerns two different calls.

| Challenge | Revised check and measured result |
| --- | --- |
| Replaying after commit cannot prove simultaneous first insertion | `--scenario concurrent-insert` gates four distinct PostgreSQL backends immediately before INSERT on a new key. One stored and three duplicates identified the same Fact. |
| A second helper after clean enqueue cannot prove crash recovery | `--scenario sender-restart` also kills the installed replay process after commit while the API holds the response and the worker owns the lock. The next worker cleared the pending row with a duplicate receipt in 695 ms. |
| A retry disposition can mask a failed HTTP assertion | Assert the entire 503 envelope and request count outside the sender exception handler. The negative test injects a canary into a plausible error. |
| An interrupted insert might leave metadata that a later retry repairs | Inspect the Session, call and aliases before replay. Immediate restart recovered reads in 371 ms and drained in 1.608 s. A clean restart recovered reads in 110 ms. |
| Audit reads alone cannot establish normal visibility | Compare every ordinary and audit batch separately. Check the Push, Session association, commit and Quarantine target and action. Reused intent IDs fail before submission. |
| An unrelated disk error or consistently wrong row could pass export checks | Require the injected exception itself, the intended chosen and rejected proposals, a single JSONL record without the canary, unchanged previous file and identical retries. |
| Subtracting two fixture lengths predetermines the backup gap | Compare the intended source IDs with IDs actually read from the restored database. Exactly the during and after calls were absent. RTO was 1.530 s and the observed two-call gap spanned 310 ms. |
| A teardown error can hide the original outage | The source database lives until cluster removal. No source DROP reconnects during outage cleanup. A separate SIGTERM trial during load exited nonzero and removed the child and workspace. |

[Reviewed integration results](reliability/results/review-120.json) used
`--profile integration --duration 120` at the same revision. The load phase
stored 396 new calls and acknowledged 120 duplicates with no refusals.
Crash recovery returned a read in 417 ms and drained in 1.795 s. Restoring
the 418-call prefix took 3.944 s through verified capture and retrieval. Two
acknowledged calls fell outside the snapshot over 248 ms. The run shared
CPU and disk with the test suite. These times are observations on one host.

The historical runs below predate these additional checks. In particular,
the earlier sender restart was a clean handoff, and its concurrent duplicate
test started with a committed row. Timing changes between runs include
different host contention and additional checks.

## Original failure matrix, December 15, 2026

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

## Sustained measurements

[Full sequence with 210 seconds of load](reliability/results/integration-210.json)
at `ea4abe8` used `--profile integration --duration 210`. Across 53 cycles,
884 submissions yielded 672 new calls and 212 duplicates. Offered rate was
4.21/s and new call throughput was 3.20/s. Capture p50/p95/p99 were
17/50/81 ms. All four probes overlapped delivery. No requests were refused
during load. Four pending duplicates drained each cycle, with p95 of 65 ms.
The immediate restart read took 274 ms and replay drained in 1.211 s.
The clean restart read took 76 ms. Logical RTO was 1.295 s with a two-call,
190 ms gap.

| Measurement | Before | Held at 210 s | Released and vacuumed |
| --- | ---: | ---: | ---: |
| Session dead tuple estimate | 10 | 725 | 4 |
| Session autovacuum count | 0 | 3 | 3 |
| Index bytes | 606,208 | 1,081,344 | 1,081,344 |
| TOAST with indexes, bytes | 450,560 | 3,719,168 | 3,719,168 |
| WAL generated, bytes | 0 | 5,633,912 | 5,774,976 |
| Harness RSS, bytes | 122,552,320 | 172,425,216 | 172,392,448 |

[15-minute load-only run](reliability/results/integration-900.json) used
`--profile integration --scenario load` against `c70a086` while this runner
was under development. The recorded revision identifies the production
baseline. This earlier harness used the same fixtures and four-second cycle,
with aggregate replay checks. The 210-second run above includes the final
per-entry SQLite receipt checks, alias ordinals, large Session comparison
and subsequent faults. Both runs shared the machine with other tests.

In 900.02 seconds, 225 cycles offered 3,636 gateway requests (4.04/s).
2,736 were new (3.04/s) and 900 were duplicates. No refusals. The backlog
reached four and drained every cycle. Peak pool use was six of eight.
Reconciliation including the seed matched 2,748 calls, 5,268 aliases,
227 Decisions and 225 Edit observations.

| Operation | p50 ms | p95 ms | p99 ms | Delivery overlap seconds |
| --- | ---: | ---: | ---: | ---: |
| Capture | 18 | 48 | 82 | — |
| Single call | 19 | 32 | 56 | 4.39 |
| Complete training Session | 39 | 67 | 115 | 7.37 |
| Operational report | 519 | 1,149 | 1,799 | 61.14 |
| DPO projection | 2,047 | 5,268 | 8,410 | 61.71 |
| Burst drain | 18 | 66 | 75 | — |

Queue depth recovered at this pace. Disk and memory did not plateau.
During the held snapshot database size rose from 9,688,755 to 31,028,915
bytes, indexes from 606,208 to 2,621,440 and TOAST from 450,560 to
13,950,976. WAL generation reached 24,256,992 bytes. RSS rose from
120,586,240 to 278,233,088 bytes including growing expected evidence.
This measurement cannot isolate a service memory leak.

The Session dead tuple estimate reached 2,961 despite 14 autovacuums.
It fell to zero after release and maintenance. Index size stayed unchanged.
A long Derivation can hold an old visibility horizon while Session upserts
continue. Budget snapshot lifetime and monitor oldest xmin alongside dead
tuples. Repeat with a matched short-snapshot control before tuning vacuum.

## Pilot decision

Keep the larger pilot gated. These measurements cover a small cohort with
one writer. They establish neither [#91](https://github.com/sediment-ai/sediment/issues/91)'s
240,000 full-content calls nor 2.5 million calls per working day.

- For #521 and #523 repeat the same profiles, compare report and export tails
  and run the separate 50,001-call capacity case. Preserve historical alias
  ambiguity and Quarantine across cohort selection.
- For #522 keep a single consistent snapshot, measure how long it stays open
  and repeat staging, validation and publication faults under fixed budgets.
- For #524 and #525 require atomic payload, metadata, Session and alias
  recovery, byte-equivalent training output and restored reads. Compare WAL,
  TOAST, indexes, vacuum pressure and restore time at identical fixture hashes.
  Revisit physical storage only after measuring the query changes.
