# Layout G under sustained capture

Follow-up to the [Session-local block experiment](trace-packing.md) for
#525. Keep A for production. If a retention budget warrants another
trial, use batched G with a 2 KiB cutoff and inline recent fields as the
control. A separate recent table adds a write, a lookup for recent
inputs and a delete at publication without a comparable space or WAL gain.

## Which objections survived review?

The [review measurements](inference-storage/packing-review.json.gz)
cover the original prototype at 55f0ffc with experimental adapters.
Sizes use decimal MB above the migrated empty schema. The threshold
sweep used identical vacuum schedules on stopped PostgreSQL 17.12
clones, so A differs slightly from the archived #524 control.

| Population | A | G all | G ≥2 KiB | G ≥16 KiB |
| --- | ---: | ---: | ---: | ---: |
| 1,200 minimal calls | 0.918 | 1.376 | 0.958 | 0.958 |
| 300 growing histories | 135.848 | 29.229 | 29.229 | 111.387 |
| Long | 17.383 | 2.195 | 2.195 | 10.183 |
| Compact | 0.426 | 0.328 | 0.328 | 0.508 |
| Smoke | 0.926 | 0.401 | 0.401 | 1.090 |
| Independent | 5.226 | 2.081 | 2.081 | 2.081 |

- **Small calls.** Test the sum of serialized input and raw bytes.
  At 2,048 bytes all 300 growing histories still pack and all minimal
  calls stay inline. The small penalty falls from 50% to 4.5%. Cutoffs
  through 8 KiB give little discrimination here. At 16 KiB seven calls
  leave 14 live chunks in an 82.133 MB source TOAST heap.
- **Queries.** Over three rotated runs of 12 warm Session reads, median
  run p95 was 207 ms for A, 143 for G and 141 for batched G. Each p95
  is a maximum. Batching cuts body SELECTs from 44 to four, with 51
  cursor FETCH commands in every variant outside the SELECT counts.
  The 2 KiB batched v5 trial cut counted queries from 123 to 43 with
  identical publication hashes and online/offline DPO and SFT. Both
  decoded 88 frames and 290.418 MB. No remote latency was measured.
- **Decode work.** One 1,215-byte input still expands 2,590,457 bytes
  with six neighbors because raw makes it eligible. Output, metadata
  and context refusal read no blocks. Keep output independently readable.
- **Reclamation.** Locking the final physical row left 162.161 MB after
  packing 299 calls and vacuuming. Releasing and packing it left
  163.086 MB after another vacuum. In a six-cycle reuse control with
  one new tail withheld each cycle, G used 117.834 MB against 233.800
  for A and fell to 78.750 after draining. Reusable pages and returned
  disk capacity answer different questions.
- **Checkpoint timing.** Packing immediately cost 32.459 MB WAL.
  A clean stop and restart before packing raised it to 166.342 MB,
  including 133.361 MB in full-page images. Including vacuum, lifecycle
  WAL went from 1.26× to 2.22× the 139.923 MB ingest. The next trial
  tests whether moving the source payloads to their own table helps.

## Sustained trial

Each run starts a fresh private PostgreSQL 17.12 cluster. Two writer
threads submit eight cohorts. Each contains the first 50 changing-file
turns of the large fixture with fresh identities plus ten minimal calls.
All 480 Facts pass exact readback and a duplicate replay check. The
400 heavy calls span eight Sessions. Outputs always stay on the call.
Both G variants pack 4 MiB groups, skip inputs plus raw below 2 KiB
and retain oversized calls inline. Split G inserts eligible fields into
the recent table in the receipt transaction. Packing verifies the
immutable frame, switches locators and deletes those recent rows in
one transaction. Inline G clears the source fields on the call instead.

After a starting checkpoint, force a checkpoint one second into each
subsequent cohort, pack the previous Session and vacuum the source
tables. Repeat once after capture for the final drain. Early split
reverses pack and checkpoint order. Some writes for the next pack
can still precede a checkpoint. A has the same checkpoint and call
vacuum schedule. Autovacuum is off. A reader holds its original
snapshot through three maintenance rounds. Measure growth after
each cohort, including indexes and TOAST. The sampled peak can miss
higher transients. WAL covers capture through final vacuum using
flush LSN differences. Image bytes come from pg_waldump with full-page
writes on and WAL compression off. These are WAL volumes. Device
writes, replica lag and retained WAL depend on the deployment.

## Measurements

The 7.5 calls/s schedule targets 64 seconds. The 5 calls/s schedule
targets 96 seconds. Active growth includes one recent heavy Session
and all 80 minimal calls. Peak is the largest cohort-end sample.
Drain includes the last pack and vacuum. All sizes are decimal MB.
Overlap counts successful commits during packing alone.

| Target/s | Layout | Actual/s | Active | Peak | Drain | WAL | Image bytes (MB) | Overlap |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 7.5 | A | 7.03 | 311.886 | 311.886 | 311.886 | 325.209 | 1.390 | 0 |
| 7.5 | Inline G | 6.92 | 161.759 | 236.052 | 106.004 | 758.879 | 312.055 | 279 |
| 7.5 | Split G | 6.90 | 160.678 | 238.248 | 106.021 | 758.990 | 312.109 | 285 |
| 7.5 | Early split G | 6.85 | 161.636 | 238.240 | 106.029 | 654.474 | 207.930 | 317 |
| 5 | A | 5.00 | 311.943 | 311.943 | 311.943 | 325.108 | 1.259 | 0 |
| 5 | Inline G | 5.00 | 132.604 | 210.485 | 105.669 | 757.965 | 311.965 | 26 |
| 5 | Split G | 5.00 | 133.825 | 209.306 | 105.710 | 758.250 | 312.231 | 25 |
| 5 | Early split G | 5.00 | 132.055 | 209.887 | 105.701 | 458.138 | 13.313 | 23 |

At five calls/s, p95 in ms for inserts, delay starting a scheduled
insert and 100 idle reads per path after the drain. Output samples
exclude one call with no output. Metadata reads list training Sessions.

| Layout | Insert | Start delay | Metadata | Output | Full call |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 454.70 | 76.33 | 6.63 | 0.97 | 12.02 |
| Inline G | 450.71 | 77.81 | 6.68 | 1.01 | 6.85 |
| Split G | 451.73 | 81.66 | 6.47 | 0.99 | 6.74 |
| Early split G | 451.08 | 77.41 | 6.50 | 0.96 | 6.58 |

## Decision against the gates

- **Space depends on when we sample.** Split G saved 57.1% at five
  calls/s, 48.5% on the faster schedule and about 66% after draining.
  It cleared the 50% active target only at the slower pace. At cohort
  five it still used 209 or 238 MB against A's 195 MB while the source
  heap awaited reclamation. Separating recent rows moved TOAST churn
  to a different relation. It saved at most 1.1 MB versus inline G at
  the active boundary and cost 1.2 MB in the slower run.
- **Write cost depends on checkpoint order.** Post-checkpoint packing
  produced 2.33× A's WAL at both rates. Moving split packing earlier
  lowered this to 1.41× and 2.01× at the slower and faster schedules
  respectively. Almost the entire difference is full-page images.
  Even this favorable schedule cannot ensure source pages stay on
  the same side of a checkpoint until packed.
- **Throughput and reads look viable at five calls/s.** All layouts
  met that pace and missed 7.5. Each G boundary had 50 eligible calls
  pending, then zero after the drain. The harness waits for writers
  before advancing a cohort. Backpressure limits the offered work, so
  the queue cannot establish peak capacity. Idle metadata and point
  p95 fall within the 10% and 20% gates. The observed rate difference
  stays within 15% but a paced run cannot establish saturation throughput.
- **Latency under contention remains uncertain.** Each maintenance
  round reads a Session and ten full calls and outputs. Full-call p95
  was 6.45 ms for split G and 69.45 ms for early split G at five calls/s.
  Probe timing shifts relative to the writers, which share the Python
  process. One run per cell on a local host cannot isolate that effect.
  Use independent open-loop clients and production checkpoint intervals
  before promising a latency or WAL budget.

The storage benefit is real. With no measured deployment shortfall,
it does not yet pay for checkpoint-sensitive WAL, migration headroom,
shared corruption scope and supporting mixed readers. Keep #526 deferred.

## Read and recovery checks

The batched reader looks ahead over 16 visible locators ordered by
observation and call ID within an org and Session. It fetches at most
8 MiB compressed per page or a single larger frame, and keeps two decoded
frames. Each 50-call Session needed seven counted queries against A's
three. All 44 frames were decoded once for 145.209 MB against 72.493 MB
logical. The page bound leaves cumulative decoder work, SQL window
memory, alternative sort orders and partially consumed cursors to qualify.

Separate tests cover 2,047 and 2,048 bytes, receipt rollback, concurrent
duplicates, restricted reads, old snapshots, a missing recent row and
identical v5 publication with eight packed and two recent calls. Split
recovery terminated the backend after locking, after verification and
after relocation including recent deletion. A zero temporary file limit
forced a spill failure. Immediate restart preserved 60 receipts and
packing resumed on 40. A separate 10 packed plus 50 recent dump restored
all 60 and passed replay. This leaves actual volume exhaustion, rolling
upgrades, production privileges and reverse migration open.

## Reproduce

Use the [original prerequisites](trace-packing.md) with PostgreSQL 17
tools including pg_waldump on PATH, uv and at least 6 GiB free on /tmp.
Run one process at a time from the repository root. Each starts and
removes its own socket-only cluster. The slower run adds scheduling lag
and idle probes. Allow about 13 minutes on the measurement host.

```bash
out=$(mktemp -d)
for period in 8 12; do
  for mode in text inline separate early; do
    uv run python -m sim.packing_checkpoints "$mode" "$out/$mode-$period.json" "$period"
  done
done
uv run python -m sim.packing_recovery "$out/recovery.json" --recent
```

The [checkpoint archive](inference-storage/packing-checkpoints.json.gz)
uses period then mode as keys. Sum wal and images in cycles plus final.
Compare the last cycle for active growth and final for the drain.
The first run used b4b87e7. The second used the f27852e runner with
the output probe restricted to calls with an output. Split recovery
used 73341cc. Each final Fact digest is over groups of ten keyed
reads in fixture order, with one JSON model per line.

To repeat threshold checks on an isolated test database with
SEDIMENT_TEST_DATABASE_URL configured, run e.g.
`uv run python -m sim.trace_packing small G "$out/small.json" --minimum 2048`.
This exercises the same predicate plus restore. The earlier review
archive used separate cloned seeds. Result keys end in the minimum
bytes, with -1 for A. Probe labels A, G and B denote TEXT, original G
and batched G. T and C denote a 16 KiB minimum without and with batching.
Use top-level sha for the Session and random.sha for sparse reads.
