# Session-local payload blocks

**Decision for #525 — retain PostgreSQL TEXT (A).** Keep ADR 0012, Alembic
0017, FactStore and the runtime grants unchanged. The [checkpoint follow-up](packing-checkpoints.md)
removes two objections to 4 MiB G. Batching cuts 44 block queries to four
and a 2 KiB cutoff reduces the small-call penalty to 4.5%. G still
decodes 145 MB for a 72 MB Session and a single damaged frame can
affect 69 calls on the long fixture. Delayed packing more than doubled
WAL under sustained capture even with a separate recent table. The
25.7% increase below describes immediate packing only. No measured
retention or recovery target requires that trade.

Use the [#524 gates](inference-storage.md#decision-criteria) and require
50% net savings on growing histories for relocation, material savings
over C, competitive space with D, independent outputs, no material
low-reuse regression, sustainable backlog, bounded work and recoverable
migration without routine rewrites. Keep the 15% ingest, 10% metadata
p95 and 20% point p95 regression limits. A fast microbenchmark cannot
establish production readiness. C remains the simpler candidate if a
measured disk constraint appears. Its mixed tails and larger dump in
[#524](inference-storage.md) still need resolution.

## Evidence

The [aggregate archive](inference-storage/packing.json.gz) contains the
fixture manifest in `screen`, the original controls in `baseline-*`,
physical runs, paired points, scoped hashes, two rotated cold trials and
recovery observations. All sizes below use decimal MB unless marked MiB.
Each digest covers ordered IDs and exact length-prefixed Basic-redacted
fields. The 300-call SHA-256 is
`600f4c0c99b15a7ec0769396e1db3779cd29dcc10d3e074ac8af38eb355c3c59`.
All five original layouts and all six packed large populations match.
Each packed restore also matched the source row fingerprint including
Sessions and alias ordinals. The audit reads every referenced frame.

Baseline 117bd9e includes #527, #529, #530, #531, #532 and #535.
The screen ran before the first prototype commit. Physical runs used
e50e3b2 and ba68319, with the final paired probes in c5051e0. Revision
fields from long-running tools record HEAD at completion. The first
cold trial started before fb373cc and the second used e50e3b2. The
reader bounds and source projection changed between trials. The
fixture, grouping and wire format stayed fixed.

### What locality buys

[Braintrust's article](https://www.braintrust.dev/blog/the-bitter-lesson-of-trace-storage)
motivates testing similar fragments. The prior streaming screen checked
**compressed** size before flushing. Here each target bounds **decoded**
records except a single oversized call. Use ordinary checksummed Zstandard
level 3. The screen uses the same three lengths per call with empty
unselected fields. It excludes ownership and locator costs. The physical
trial adds those bytes. See the [frame specification](https://www.rfc-editor.org/rfc/rfc8878.html)
for the distinction between frame size and decoder window.

| Input plus raw, 300 calls | Ordered by Session | Shuffled within Session | Shuffled within org |
| --- | ---: | ---: | ---: |
| Independent, 2 MiB window cap | 38.056 | — | — |
| 256 KiB target, 2 MiB cap | 37.957 | 38.047 | 38.047 |
| 1 MiB target, 2 MiB cap | 36.995 | 37.783 | 37.807 |
| 4 MiB target, 256 KiB cap | 70.693 | 71.001 | 71.178 |
| 4 MiB target, 2 MiB cap | 25.841 | 26.936 | 35.277 |
| 4 MiB target, 16 MiB cap | 24.431 | 25.203 | 33.792 |
| 16 MiB target, 2 MiB cap | 11.061 | 19.666 | 34.454 |
| 16 MiB target, 16 MiB cap | 6.480 | 7.134 | 21.686 |

At 4 MiB and a fixed 2 MiB cap, keeping shuffled calls in one Session
saves 8.34 MB. Ordering saves another 1.10 MB. Raising the cap to 16 MiB
at fixed order saves 1.41 MB. Shuffling also changes occupancy, so these
effects don't add independently. At 16 MiB, order and window interact
strongly. The org shuffle is offline only. No frame crosses organizations.
The 4 MiB screen fills 79% on average across 123 frames, encodes at
2,035 MB/s and decodes at 5,336 MB/s of logical content in codec CPU
time. Window histograms, actual lengths, occupancy, codec memory and
process high-water RSS are in the archive. Physical one-shot level 3
can choose different parameters from the explicit screen.

### Physical costs

Growth includes every public table, index, TOAST relation and fork above
the empty migrated database. Fresh packed figures come from restoring
live rows to a new database. A–E are direct fresh inserts. Pinned and
released figures follow ingest into TEXT with length metadata, relocation
and ordinary vacuum before and after a repeatable-read snapshot ends.

| Layout | Fresh | Pinned | Released | Ingest WAL | Pack WAL | Dump | Restore s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A TEXT | 135.832 | — | — | 139.918 | — | 80.887 | 3.71 |
| B LZ4 | 120.955 | — | — | 125.206 | — | 80.887 | 2.33 |
| C fields | 75.440 | — | — | 77.981 | — | 81.609 | 1.55 |
| D whole | 40.100 | — | — | 41.374 | — | 43.106 | 0.67 |
| E separate | 40.198 | — | — | 41.519 | — | 43.079 | 0.62 |
| F whole blocks | 27.410 | 162.972 | 29.147 | 140.063 | 32.507 | 29.303 | 0.29 |
| G input + raw | 27.484 | 163.070 | 29.229 | 139.996 | 32.571 | 29.303 | 0.40 |
| H separate streams | 50.512 | 186.057 | 52.232 | 140.165 | 56.288 | 54.317 | 0.81 |

G saves 79.8%, 63.6% and 31.5% fresh against A, C and D. After relocation
it saves 78.5%, 61.3% and 27.1%. Comparing D to G isolates the additional
benefit more closely than comparing C to G because D already exploits
within-call repetition. G compresses 405.686 MB into 25.873 MB (15.7×).
H keeps the same record groups and uses two frames per group. It halves
input-only expansion but stores 47.985 MB of frames. Keep input and raw
together only if space dominates. Keep outputs separate in either case.
F saves just 74 KB fresh. For 300 outputs alone, TEXT uses 122,880 bytes
in a temporary relation versus 106,496 for either independent frames or
a 128-byte cutoff. For 1,200 empty outputs, framing grows 2,400 bytes to
18,000 before tuple overhead. TEXT is sufficient.

G ingested 12.43 calls/s versus 12.58 for paired A, down 1.2%. It packed
300 calls in 1.096 s (274/s), including source reads, verification and
commits. Ingest timings exclude fixture generation. WAL includes 0.020 MB
for pinned vacuum and 3.366 MB after release, giving 175.95 MB total
excluding initial DDL. This measures WAL amplification, not device writes.
The dump fell 63.8% and completed in 1.26 s versus 4.41 s for A.

G's pinned snapshot retained 300 dead calls and 65,480 dead TOAST tuples.
Both estimates fell to zero. The old TOAST heap shrank from 133.792 MB
to zero, leaving 1.483 MB of TOAST indexes. Database size fell from
172.30 to 38.48 MB. The block relation occupied 27.009 MB including its
16 KiB primary index and 311 KB TOAST indexes. The restored call table
used 164 KB heap and 156 KB indexes including inline locators in the heap.
Alias and Session relations totaled 229 KB. These are PostgreSQL file
lengths. [Ordinary vacuum](https://www.postgresql.org/docs/17/routine-vacuuming.html)
can truncate empty tail pages. Interleaved hot rows can strand reusable
space. This run evacuated the entire old TOAST heap. Don't budget for
immediate filesystem recovery or assume that APFS allocation equals file
length. No full vacuum ran.

| G target | Frames | Fresh MB | After vacuum MB | Sparse decoded/requested | Sparse p95 / p99 ms | Session p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 256 KiB | 280 | 40.182 | 41.918 | 1.01× | 5.87 / 6.54 | 177.3 |
| 1 MiB | 240 | 39.133 | 40.878 | 1.13× | 6.20 / 6.54 | 142.1 |
| 4 MiB | 123 | 27.484 | 29.229 | 2.67× | 6.15 / 6.42 | 148.3 |
| 16 MiB | 28 | 12.411 | 14.156 | 11.98× | 7.60 / 8.68 | 121.6 |

**4 MiB is the screening compromise.** At 16 MiB the extra savings
are real but 100 sparse reads decode 1,743 neighbors versus 491 at 4 MiB.
A's paired p95/p99 were 8.78/10.60 ms for 100 random complete calls and
151.6/151.6 ms for 12 Session reads without raw. Both Session percentiles
are the maximum at this sample size. The writer appends a small call then
waits 20 ms. Random and Session hashes match across layouts. This is a
paced overlap check, not a throughput ceiling.

| Profile | Calls | A MB | G after vacuum MB | G fresh MB |
| --- | ---: | ---: | ---: | ---: |
| smoke | 60 | 0.909 | 0.401 | 0.295 |
| long | 600 | 17.367 | 2.195 | 1.442 |
| small | 1,200 | 0.909 | 1.376 | 1.180 |
| compact | 40 | 0.410 | 0.328 | 0.238 |
| independent | 50 | 5.210 | 2.081 | 1.966 |
| edge | 1 | 0.852 | 0.180 | 0.123 |
| allowance | 32 | 3.465 | 0.401 | 0.311 |

A here uses the archived [#524 profiles](inference-storage.md). Independent
content still repeats within calls. G gains only 0.033 MB after vacuum
against D's 2.114 MB on that profile. Packing every small call fails
the gate. The follow-up keeps these calls on the existing TEXT path.

## Selective reads

Two rotated trials used the [instrumented PostgreSQL build](inference-storage.md#cold-and-warm-qualification),
100 calls from the first two large Sessions, the training witnesses and
50,001 unrelated rows. Cold means a fresh server on an APFS clone with
observed backend disk reads. Warm repeats the request. The native trace
includes 4,896 startup bytes for the cold output probe. Zero application
frames were needed for G or H output or model reports.

| Layout | Cold output KiB | Cold expanded bytes | Warm output ms, two trials | Busy output p95 ms | Busy p99 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 112 | 4,896 | 1.22 / 1.26 | 3.08 / 2.86 | 3.41 / 3.24 |
| F | 768 | 4,358,487 | 4.14 / 3.43 | 5.04 / 5.25 | 5.65 / 6.02 |
| G | 112 | 4,896 | 1.93 / 1.28 | 2.84 / 3.20 | 3.39 / 3.63 |
| H | 112 | 4,896 | 1.10 / 1.22 | 2.87 / 3.16 | 3.21 / 3.58 |

The 253-byte output costs 19.35× cold expansion on A/G/H and 17,227×
on F. This oversize target stands alone. At 4 MiB G's first cold/warm
input times were 15.2/6.1 ms versus A's 14.8/7.5 ms. G read 784 KiB
versus A's 1,200 KiB. It expanded 4.35 MB for 2.17 MB requested.
H expanded 2.17 MB. The selected Session needed 44 application frames
for 50 calls, with G expanding 145.2 MB for 72.5 MB and H 72.5 MB.
Each missed block adds one SQL lookup. G's Session required 47 queries
versus three on A. Publication required 123 versus 35. Neighbor counters
count other records at decode time. A later cache hit can consume one.

The separate paired warm SQL probes compare recent TEXT with relocated G
on the same database, 100 samples each. Metadata p95 was 1.061/1.067 ms,
alias 0.123/0.113, model identifier 0.074/0.094, input 1.572/1.400,
raw 1.612/1.436 and output 0.076/0.151. The model identifier and output
regressions warrant investigation despite tiny absolute times. The adapter
converts TEXT to bytes. The pair also includes maintenance and cache
effects. These tails cannot isolate codec cost. G expanded 349.7 MB for
75.1 MB input or 75.6 MB raw. No block fetch occurred on metadata or
preflight refusal. Counters cover projected payload values and frame
lookups, excluding protocol overhead and unrelated scalar result bytes.

Model reports, evidence parts, context, refusals, v5 files and online and
offline projections matched A in both trials. The scoped check matched one
DPO pair and one SFT row. Offline SFT skipped one explicit reject. This
small oracle checks ordering and provenance through artifact hashes.
It cannot establish representative training distributions or historical
report performance.

## Physical contract and failure boundaries

The scratch schema keeps lengths, two bigint foreign keys and a zero-based
slot alongside the call. One primary-key lookup addresses a block. No
secondary locator relation or per-message graph is needed. The second
key duplicates the first for F/G to hold the comparison constant. H uses
one key per stream. Lengths come from a trigger on the existing receipt
insert. Only the sandbox permits updates. Runtime roles remain unchanged.

Each immutable body stores compressed and decoded lengths and an S1
checksummed Zstandard frame. The decoded B1 header contains SHA-256 of
the JSON tuple of organization, Session and stream plus a big-endian
uint32 count. Each entry carries the hash of the call ID tuple, three
big-endian uint32 lengths and ordered exact bytes. Absent streams have
zero length. Sequential validation avoids trusting external byte offsets.
The reader checks the slot, ownership, field size, frame boundaries,
window, version, count and checksum. Checksums detect accidents, not a
malicious database. A cursor retains at most two frames. A corrupt frame
fails the whole dependent read, including a requested healthy neighbor.
G leaves output independent. Damage affects one Session and up to 18
calls or 4.35 MB decoded on large G. The largest single edge record
requires about 63 MB. Above-target calls stand alone. Calls too close
to the 64 MiB ceiling for framing stay in TEXT.

A bounded transaction locks up to 256 candidates with SKIP LOCKED,
takes one Session prefix by observation time and ID, verifies exact
reconstruction, inserts blocks and switches locations atomically.
Existing snapshots retain the prior tuples. Late arrivals can form new
groups. Replaying a keyed call still uses database uniqueness. There
is no closed-Session assumption. The reader uses synchronous libpq on
the same connection after FETCH to avoid reentering psycopg's cursor
lock. This benchmark-specific adapter and a repeated ordered scan for
eligible rows are unsuitable for deployment at unmeasured scale.

The opt-in recovery trial killed a backend before construction, after
verification and after locator update before commit (57P01). Each left
zero blocks and all 60 acknowledged calls intact. A forced temporary
spill under a zero temp-file allowance (53400) also rolled back. This
doesn't test data-volume or WAL ENOSPC. An immediate PostgreSQL restart
after two committed groups recovered all 60 and resumed 40. A dump
during the second transaction restored ten packed and 50 recent calls.
Replay was a duplicate. Two writers then added 240 calls over four
cycles. One batch roughly every 50 ms during capture left 32–42 calls
to drain per burst. Sampled peaks reached 50. Total schema size grew
from 1.23 to 1.68 MB as the live population grew. Four cycles cannot
establish steady-state fragmentation.

In a separate 60.17 s paced trial, two writers added 1,200 calls from
the smoke template to 60 existing calls. Maintenance ran at most two
Session batches every 500 ms. The sampled backlog started at 71 and
settled at 9–11 after 3.5 s. The last tick left zero. Insert p95 was
15.47 ms and maintenance tick p95 was 5.86 ms. A pinned snapshot kept
returning the initial 60. Historical model reports ran every five seconds
without decoding blocks. The final reader matched all 1,260 calls against
the generated Facts. Schema size fell from 19.68 to 5.67 MB after release
and vacuum. A periodic command suffices at this demonstrated 20 calls/s
on small histories. This says little about peak rates on large histories.

Tests cover rollback, a competing packer, overlapping capture, an old
snapshot, same-Session Quarantine and release, cross-org reuse, a denied
Session before storage access, changed identities, bad locators, decoder
counts and content limits. The scoped test calls the API worker function
with the adapter. The CLI/API demo and original reliability smoke exercise
unchanged production storage. They don't qualify packed service roles,
all logging surfaces, long mixed snapshots or complete worker recovery.

## Operational decision and handoff

An operator can run a finite number of batches and stop between commits.
A periodic job can use the same transaction and retry after a missed run.
Opportunistic work risks starvation when idle opportunities vanish.
A continuous worker adds scheduling, credentials and contention without
evidence that it is needed. No mode has proven sustainable peak catch-up.
Keep capture independent of all four. Retaining A avoids the extra WAL,
backlog and deployment state entirely.

Before reconsidering relocation, require an approved exception to
[Fact immutability](../docs/adr/0001-facts-not-derived-state.md), a
least-privilege maintenance role, authenticated length handling, aggregate
neighbor work limits, a bounded indexed candidate scan, mixed-version
readers and a tested reverse migration. The scratch setup requires empty
tables. It doesn't price online DDL, historical length backfill, replica
lag or reversing publication. Restoring a packed dump still needs the
matching decoder. Keep the sender, Quarantine, scoped selection, Mirror
locks, Policies and v5 contracts independent of physical order.

- **Agent 7, #526.** Defer object storage. First establish an unmet
  PostgreSQL retention, backup or recovery objective and observe cold
  fractions, reads, replica costs and restore deadlines.
- **Agent 8, #528.** Before rollout, repeat the sustained qualification
  with overlapping packing, grants, reports, Quarantine and publication.
  Include writer saturation, slow replicas, real volume exhaustion on a
  quota-limited device, WAL recovery, prolonged snapshots, damaged blocks
  and rollback to TEXT. Keep #536 independent.

## Reproduce

Use the [disposable setup](capacity.md#reproduce) and a fresh output
directory. Never use a shared cluster. Separate WAL trials by cluster.
The host had about 16 GiB free. For one large trial allow 0.2 GB for
source and blocks, 0.1 GB for dump, 0.2 GB for restore, up to several
GB for WAL, clones and temporary files and several GiB RAM. Allow minutes
per large sweep. Skip the enterprise pilot. The screen peaked at 1.98 GB
process RSS. G at 4 MiB peaked at 502 MB. Neither measures total host
memory. The archive includes PostgreSQL settings and per-process peaks.

Apple M4 Pro, 24 GiB, local APFS, Python 3.12.16, zstandard 0.26.0
(libzstd 1.6.0), PostgreSQL 17.12, UTC, C locale, 128 MiB shared buffers,
replica WAL without compression, fsync, full-page writes and synchronous
commit enabled. Other tests and separate clusters shared this host.
Treat latency as screening evidence. The clone runner disables autovacuum.
The physical runners use defaults. Seeds 520, 524 and 525 drive generation,
independent content and ordering. The busy output probe uses seed 535.
The large fixture has six Sessions of 50 turns with 20,480 nominal tool
bytes. See [the profiles](inference-storage.md#reproduce) for the others.

```sh
R=$(mktemp -d)
uv sync --locked
for p in smoke large; do
  uv run python -m sim.inference_storage "$p" "$R/baseline-$p.json"
done
uv run python -m sim.storage_scope "$R/baseline-scope.json"
uv run python -m sim.packing_screen "$R/screen.json"
for l in pglz F G H; do
  uv run python -m sim.trace_packing large "$l" "$R/control-$l.json"
done
for k in 256 1024 16384; do
  uv run python -m sim.trace_packing large G "$R/large-G-$k.json" --kib "$k"
done
for p in smoke long small compact independent edge allowance; do
  uv run python -m sim.trace_packing "$p" G "$R/$p-G-4096.json"
done
uv run python -m sim.packing_points "$R/points.json"
uv run python -m sim.storage_scope --packing "$R/scope.json"
uv run python -m sim.packing_recovery "$R/recovery.json"
uv run python -m sim.packing_paced "$R/paced.json"
uv run pytest -q sim/tests/test_packing.py sim/tests/test_inference_storage.py
```

For cold trials use macOS with the instrumented binaries first on PATH.

```sh
uv run python -m sim.storage_reads --packing --large "$R/cold.json"
uv run python -m sim.storage_reads --packing --large --rotation 2 "$R/cold2.json"
```
