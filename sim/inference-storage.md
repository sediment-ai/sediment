# Inference call storage

## Decision criteria

Require 30% lower total schema growth for a new codec or table, at most
15% lower ingest throughput, 10% higher metadata p95 and 20% higher
point p95 against the same fresh control. Investigate any backup or
restore regression. Require bounded memory, equivalent evidence and
durability and no new service. Treat noisy microbenchmarks as screening
evidence only. Require representative replication before adoption.

## Recommendation for #524

Keep [ADR 0012](../docs/adr/0012-postgresql-fact-store.md) and Alembic
0017 unchanged. PostgreSQL already keeps wide values out of the metadata
scan. Compression across fields saves substantial space but makes a
common output projection expensive. Splitting the same frame into a
second table buys no additional metadata pages on the large control.
Keep the existing FactStore interface through #525. No change to Policy,
grants, retention, the sender or the v5 bundle.

## Reproduce

Use the [capacity setup](capacity.md#reproduce) on a disposable PostgreSQL
17 cluster with LZ4 support. Never use a shared cluster. Check free space
first. The runners migrate new random databases, alter only these scratch
schemas, restore into new databases and drop them on exit. The large
profiles can consume several GiB of memory and temporary space.

```sh
mkdir -p /tmp/layouts
for p in smoke large small long compact independent edge allowance
do
  uv run python -m sim.inference_storage "$p" "/tmp/layouts/$p.json"
done
uv run python -m sim.storage_scope /tmp/layouts/scope.json
uv run python -m sim.storage_scope --large /tmp/layouts/scope-large.json
uv run pytest -q sim/tests/test_inference_storage.py
```

See the [large control](inference-storage/large.json.gz) and
[scoped measurements](inference-storage/scope-large.json) for exact revisions,
settings, per-column sizes, timings, plans and SHA-256 digests. The
physical fixture digest covers ordered call IDs and length-prefixed,
redacted input, output and raw bytes. Each restore must also match the
physical row fingerprint including Sessions and aliases. Seed 520 controls
the six-Session [capacity workload](capacity.md), including changing files,
branching, retries, tools, terminal output, repeated bytes and high entropy.
Seed 524 selects random points and independent content. Dimensions are
Sessions, turns and nominal tool bytes, except for the fixed small control
(1,200 empty calls in 24 Sessions). Compact keeps a moving suffix after
the initial pair. Independent replaces history with fresh base64 data.
Edge adds 30 MiB to one message. Allowance uses 32 large synthetic prompts.
These stress storage directly, bypassing HTTP body limits.

Measurements ran on an Apple M4 Pro, 12 CPUs, 24 GiB RAM, local APFS SSD,
macOS 26.5.2, Python 3.12.16, PostgreSQL 17.12 Homebrew, UTC, C locale,
UTF-8, 8 KiB pages and 128 MiB shared buffers. Durability settings stayed
on, with replica WAL and WAL compression off. Each population starts
fresh, in fixed order, on a dedicated cluster for the physical runs.
Other checks ran on the same machine. Treat absolute times and especially
tails as noisy. These single runs cannot rank close results.

## Integrated physical repeat

After merging 89161f4, I repeated all five 300-call populations at
8d0882531788bcf14fe9be5c150c5c66616e438d. The [second run](inference-storage/large-integrated.json.gz)
matched the first run's payload digests, requested, returned and processed
bytes and row counts for all six content probes. A grew one 8 KiB page
less. B–E matched exactly. The repeat had less competing host work.
Use it for the integrated comparison. The detailed first run below
retains the original accounting and shows timing variability.

| Layout | Growth MB | WAL MB | Calls/s | Insert p95 / p99 ms | Metadata / full / output p95 ms | Dump MB | Dump / restore s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A pglz | 135.823 | 140.113 | 12.49 | 215 / 252 | 1.23 / 3.68 / 0.178 | 80.887 | 4.43 / 3.64 |
| B LZ4 | 120.955 | 124.793 | 13.76 | 197 / 229 | 1.20 / 1.92 / 0.148 | 80.887 | 4.30 / 1.55 |
| C fields | 75.440 | 77.896 | 14.01 | 192 / 224 | 1.25 / 1.92 / 0.150 | 81.609 | 3.13 / 0.61 |
| D whole | 40.108 | 41.406 | 14.26 | 188 / 223 | 1.15 / 1.21 / 1.202 | 43.106 | 1.65 / 0.35 |
| E split | 40.198 | 41.589 | 14.35 | 185 / 221 | 1.20 / 1.18 / 1.167 | 43.079 | 1.70 / 0.35 |

C clears the large direct probe budgets. Its weaker small-call,
archive and scoped results still argue for comparison with #525
before committing to a permanent core format. D and E again exceed
the output budget by a wide margin. Their relative timing reversed.
There is no repeatable latency advantage for a second relation.

## First large control

The 300-call physical run times serial FactStore receipts after fixture
generation. It includes Basic redaction of the already sanitized control,
serialization, codec, commit, Session upsert and aliases. It excludes
callback delivery, mirror setup and training Facts. The separate capacity
run includes those paths. CPU is client process time during inserts.
Throughput divides stored calls by summed receipt duration. MB is decimal.

| Layout | Growth MB | TOAST incl. indexes MB | Other index growth MB | Call heap pages | WAL MB | Calls/s | CPU s | Insert p95 / p99 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A pglz | 135.832 | 135.324 | 0.197 | 22 | 139.918 | 10.35 | 22.98 | 256 / 303 |
| B LZ4 | 120.955 | 120.439 | 0.197 | 23 | 125.034 | 12.28 | 22.27 | 212 / 382 |
| C fields | 75.440 | 74.875 | 0.197 | 29 | 77.975 | 13.19 | 21.60 | 200 / 234 |
| D whole | 40.108 | 39.698 | 0.197 | 10 | 41.480 | 13.76 | 21.50 | 193 / 228 |
| E split | 40.198 | 39.698 | 0.229 | 10 | 41.494 | 11.87 | 24.42 | 223 / 261 |

| Layout | Bytes/call | WAL/call | Dump MB | Dump s | Restore s | Duplicate ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 452,772 | 466,394 | 80.887 | 4.88 | 5.81 | 114 |
| B | 403,183 | 416,781 | 80.887 | 4.54 | 4.90 | 108 |
| C | 251,467 | 259,916 | 81.609 | 3.35 | 2.14 | 106 |
| D | 133,693 | 138,267 | 43.106 | 1.87 | 0.56 | 108 |
| E | 133,994 | 138,315 | 43.079 | 2.73 | 1.37 | 134 |

Use the change in summed public table `pg_total_relation_size` for growth.
This includes forks and all indexes. Exclude catalogs, WAL and backups.
The per-table inventory gives absolute sizes before, after, after VACUUM
ANALYZE and after pg_dump -Fc / pg_restore. Main forks, TOAST and indexes
overlap table totals. Never add them again. WAL is the insert LSN delta
over the load including incidental cluster activity. Duplicate timing
covers one retry of the last call after the delta. The dump serializes
logical values, explaining identical native archive sizes and why C can
save relation space without saving backup bytes.

### Where the bytes go

A uses 135,659,520 bytes of call growth, 155,648 for 594 aliases and
16,384 for six Sessions. Input, output and raw account for 64,660,658,
75,720 and 65,451,460 stored value bytes by pg_column_size. That is
47.66% normalized and 48.19% raw. Other call values total 55,840 bytes.
Index growth is 196,608 plus 1,474,560 in TOAST indexes. The residual
3,916,706 bytes includes tuple headers, pointers, alignment, page space,
auxiliary forks, chunk overhead and non-call heap data. Catalog sizes
cannot isolate exact tuple padding or WAL per Session update. Activity
counters are asynchronous. All 292 reported Session updates were HOT.

The main call heap occupies 180,224 bytes. Its primary, natural-key,
organization-time and Session-time main index forks occupy 40,960,
40,960, 16,384 and 65,536 bytes respectively. Alias primary and lookup
forks occupy 65,536 and 32,768. The TOAST main fork alone occupies
133,791,744. A metadata scan hit 22 shared blocks, read zero from disk
and wrote no WAL. Warm buffers and narrow projection matter.

| Column group | Physical contract and access | A median / maximum stored bytes per non-null value |
| --- | --- | --- |
| schema_version, call_alias_count | Plain bigint, full validation and alias accounting | 8 / 8 each |
| inference_call_id | Extended text, primary and Session order, joins and receipts | 37 / 37 |
| org_id, session_id | Extended text, time indexes and scope | 9 / 9 and 37 / 37 |
| user_id | Extended text, ownership and full reads | 24 / 24 |
| gateway_provider, model_call_id | Extended text, partial unique key and replay | 8 / 8 and 27 / 27 |
| model_provider, model | Extended text, report dimensions | 7 / 7 each |
| input_tokens, output_tokens, duration_ms | Plain bigint, report summaries | Tokens absent, duration 8 / 8 |
| observed_at | Plain timestamptz, both time indexes | 8 / 8 |
| input_messages | Extended text, ordered typed context | 143,518 / 1,163,778 |
| output_messages | Extended text, attribution and tool arguments | 257 / 386 |
| raw | Extended text, complete provider evidence | 145,652 / 1,167,636 |

Scalar parameters use native bindings. Only the last three columns use
compact ASCII-escaped JSON with unusual numeric values preserved. None is
indexed. The gateway keeps the original provider object alongside typed
parts. FactStore redacts both before writing. A compressed 245 inputs,
zero outputs and 252 raw values out of 300. Logical lengths were
202,089,043, 74,538 and 203,579,346 bytes. Native compression works within
one value. C and D use the same Zstandard level 3 and checksums. Combining
the fields cuts a further 35.33 MB of physical growth, a practical
measure of within-call reuse including framing and page effects. It
doesn't imply that any provider field can be reconstructed or dropped.

[PostgreSQL TOAST](https://www.postgresql.org/docs/17/storage-toast.html)
allows EXTENDED compression and out-of-line placement. EXTERNAL avoids
a second compression attempt on BYTEA. MAIN favors inline placement and
PLAIN rules out large values. Neither fits the goal. B sets column
compression on empty tables. [ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html)
doesn't recode history and LZ4 requires a compatible build and restore
target. Its 11% saving disappeared on the 100-turn control. No global
setting or superuser extension is required. See also PostgreSQL's
[size functions](https://www.postgresql.org/docs/17/functions-admin.html),
[checkpoint effects](https://www.postgresql.org/docs/17/wal-configuration.html)
and [EXPLAIN](https://www.postgresql.org/docs/17/using-explain.html).

## Read amplification

Direct psycopg binary probes use one statement each, 31 seeded points
with replacement and three sequential Session reads (only three points
on edge). The table shows milliseconds at p95, so the Session value is
the slowest of three. These include decoding back to field bytes, before
domain parsing. Native probes re-encode text for byte accounting.

| Layout | Metadata | Full | Input | Output | Raw | Both sides | 50 full calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 3.23 | 4.80 | 2.96 | 0.41 | 3.32 | 2.06 | 369 |
| B | 1.31 | 1.93 | 0.92 | 0.14 | 0.92 | 0.74 | 62 |
| C | 1.27 | 2.10 | 1.10 | 0.10 | 1.06 | 1.16 | 73 |
| D | 1.50 | 1.33 | 1.38 | 1.41 | 1.40 | 1.40 | 55 |
| E | 4.06 | 2.40 | 1.73 | 2.33 | 2.29 | 2.21 | 61 |

Metadata, natural identity and alias probes returned no content. The
small control reads 1,000 summaries per query. The large control has
300. Across the same 31 large points, output requested 7,589 bytes.
C delivered 6,071 and decoded 7,589. D and E each delivered 5,014,624
and decoded 50,424,900, including 25,134,930 input and 25,282,381 raw
bytes. Native reads delivered exactly the requested text. For full
calls C delivered 9,800,218. Returned bytes count logical driver values
including length words, excluding protocol and BYTEA text-mode hex
expansion. Logical processed counts field bytes, excluding framing.
It cannot measure PostgreSQL internal detoast work. Values count selected
fields or combined frames. Maximum query bytes describe logical demand.
Peak RSS is process high water in bytes on macOS, cumulative across
layouts within a profile. Neither measures retained objects per query.

### Exact overlap after Basic redaction

Of 195,125,741 UTF-8 bytes in normalized input string values,
194,870,861 (99.87%) also occurred as exact string values in raw on
the same call. Output matched 25,522 of 31,696 bytes (80.52%).
This counts occurrences including role and type labels, ignores keys
and JSON escaping and permits repeated matches against one raw value.
It is neither a safe deduplication rule nor a physical saving. Reproduce
with this script under `uv run python` at the repository root.

```python
from collections import Counter
from sim.inference_storage import fixture

def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from strings(item)

totals = Counter()
for call in fixture("large"):
    raw = set(strings(call.raw))
    for side in ("input_messages", "output_messages"):
        for message in getattr(call, side):
            for value in strings(message.model_dump(mode="json")):
                totals[side, value in raw] += len(value.encode())
print(totals)
```

### Integrated reads

The [scoped runner](storage_scope.py) uses production selection, training
and report code with a test-only SQL adapter for the specific projected
columns. It substitutes logical lengths for octet_length and decodes
only selected records. Its SQL matching depends on the pinned driver
and compiler. Never use these hooks on a deployed store. The split
runner uses a correlated lookup here and a left join in the direct probe.
Each scope adds 50,001 older keyless calls in one unrelated Session by
bulk copying the empty control. This tests selection, not historical
ingestion. Smoke selects ten of 60 calls. Large selects one 50-call
Session with 145,217,929 logical bytes. Times below are single executions
in seconds, each export producing one row. Output digests match across
all layouts for each objective and the model report.

| Layout | Model s | Model delivered MB | Model processed MB | DPO s | SFT s | Each export delivered / processed MB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 0.131 | 0.025 | 0.025 | 2.02 | 2.03 | 217.72 / 217.72 |
| B | 0.142 | 0.025 | 0.025 | 1.93 | 2.04 | 217.72 / 217.72 |
| C | 0.215 | 0.020 | 0.025 | 2.55 | 1.98 | 32.66 / 217.72 |
| D | 0.499 | 24.848 | 290.44 | 2.53 | 2.49 | 37.27 / 435.65 |
| E | 0.391 | 24.848 | 290.44 | 2.29 | 2.38 | 37.27 / 435.65 |

The model path reads output twice per call. Each export reads output
three times, input twice and raw once across 150 records. Investigate
repeated output hydration before adding storage machinery. These counts
describe the fixture only. Output independence matters for attribution.
Session replay and grant-scoped context need both sides without raw.
Full individual reads and the v5 evidence pass include raw. There is
no demonstrated standalone raw or input demand in these paths. C already
isolates raw and both sides. Another raw-only split would preserve the
expensive output-to-input coupling and lose the measured input-to-raw
reuse. Defer that hybrid.

Session listing, alias resolution, duplicate receipt lookup and Quarantine
selection need identities or summaries. Replay still pays redaction,
serialization and in C–E compression before uniqueness resolves. Never
short-circuit on a speculative prelookup. Duplicates cannot release a
hidden Fact. Backup reads everything. Concurrent probes compare typed
Session contents during a burst of 50 unrelated inserts. They are short
correctness checks, without a guaranteed overlap duration or throughput
claim. The JSON counts SELECTs in the adapter, while capacity counts
all statements.

## Decision and migration boundary

- A retains independent projections and native length checks with no
  deployment work. The cost at this mix would be about 1.13 TB of new
  relations and 1.17 TB of WAL per 2.5 million calls. At 240,000 calls
  even this linear estimate is 109 GB before replicas, dumps and staging.
  These are planning examples. The actual 100-turn mix can differ sharply.
- B requires compatible PostgreSQL builds and changes only new writes
  unless history is rewritten. It regresses slightly on long and compact.
- C saves 44.5% on large, 30.8% on long and 26.9% on independent. It
  grows empty calls by 8.1%. The archive barely changes and the measured
  scoped model and DPO times rose. Retain C as the strongest independent
  field control. Repeat under isolated load before considering adoption.
- D saves 70.5% on large and 59.4% on independent. It fails output p95
  and forces unrelated raw decoding for typed evidence. E adds 90,112
  bytes, a second insert and a join to D. Both use 10 metadata pages,
  versus 22 in A. On empty calls E grows 29.7% over A. Neither earns
  rollout even if all apparent full-read speedups reproduce.

The prototype uses three checked integer lengths from canonical bytes,
EXTERNAL BYTEA, an S1 marker, one checksummed Zstandard frame per field
or call and, for complete calls, three big-endian uint32 boundaries inside
the frame. E keys the body by the call primary key with a foreign key.
The FK alone cannot require a child. Missing results must fail closed.
Validate version, declared content size, window, checksum, boundaries
and trailing data. Enforce the projection budget from trusted lengths
before transfer and cap actual expansion independently. Core allows
64 MiB per encoded row and 256 MiB per Session or projection where
applicable. The experimental whole frame charges its extra 12 bytes
against the cap and cannot represent every valid independent projection.
Checksums detect damage, not malicious rewriting. No prototype qualifies
as a drop-in format.

If reconsidered, amend ADR 0012 first. Preserve exact serialized bytes
(0015), bounded reads (0020), separate aliases (0023), authorized
selection before decode (0026) and migrator-only DDL (0027). Start from
a verified restore. Add nullable shadow storage in a forward Alembic
revision with a short lock timeout. Deploy compatible readers before
atomic dual writes. Keep runtime append-only. An authorized migrator
would copy key ranges in byte-limited transactions, verify exact decoded
bytes and lengths, checkpoint progress and recheck gaps after draining
old writers. Publish only complete verified rows in the same snapshot.
Abort on corruption. Keep originals for recovery until validation,
backup restore and a separate forward cutover succeed. Retire old
storage after readers drain. A+D alone imply at least 176 MB for these
two fresh populations if fully duplicated. This is a planning proxy,
not measured migration headroom. Measure dead tuples, page rewrites,
WAL, replica lag, long snapshots, restart and lock time on a clone before
approval. No relocation, worker, new grants or schema change ships here.

## Controls and recovery

Decompress each aggregate with `gzip -dc`. The scope files are plain
JSON. Growth below is in bytes for all public relations.

| Fixture | Calls | A | B | C | D | E |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Empty | 1,200 | 909,312 | 909,312 | 983,040 | 958,464 | 1,179,648 |
| Smoke | 60 | 909,312 | 942,080 | 696,320 | 507,904 | 524,288 |
| Compact | 40 | 409,600 | 425,984 | 344,064 | 303,104 | 319,488 |
| Independent | 50 | 5,210,112 | 5,029,888 | 3,809,280 | 2,113,536 | 2,129,920 |
| Long | 600 | 17,367,040 | 17,596,416 | 12,025,856 | 7,987,200 | 8,085,504 |
| Edge | 1 | 851,968 | 368,640 | 90,112 | 90,112 | 106,496 |
| Allowance | 32 | 3,465,216 | 1,392,640 | 270,336 | 270,336 | 253,952 |

All 40 populations matched after restore, including 62,923,567 bytes
in one call and 262,003,756 bytes in one Session. Both use deliberately
compressible input. Peak client high water reached 1.31 GB in the edge process including fixture construction. The 100-call Session p95 was 9.22, 10.65, 12.24,
9.89 and 7.21 ms in A–E order. C's apparent regression and D's sparse
read cost warrant dedicated alternating-order trials. Test cold caches,
larger random samples, noisy neighbors and sustained open-loop arrivals
before using any tail as a service objective.

The first large physical run started at e3d841a on 6066a9a. PR #532 merged
during measurement at 89161f4. It changed disposable export storage and
left the physical experiment's store and codecs untouched. Repeated
the four [capacity commands](capacity.md#reproduce), both scoped
comparisons and [reliability smoke](reliability.md) on integrated code.
[Export staging](export-staging.md) now uses Zstandard as an export
runtime dependency. Core still has no codec dependency. A persistent
format would require declaring it in core and supporting decoding over
the entire retention horizon. Private frames can be discarded and
rebuilt. They never enter the relation or backup totals.

The integrated 300-call capacity run grew 136,044,544 bytes and staged 22,637,732
instead of 147,461,657 bytes for the same DPO digest. The regression
selected one pair in 36 statements and 94 rows across 50,061 calls.
Groups produced 16 pairs. Reports succeeded throughout. The observed
12.26 live accepted calls/s on large doesn't qualify 87/s sustained
or 870/s bursts. The 395 GB pilot estimate exceeded 18 GiB available.

Reliability smoke passed 11 scenarios. Disk-full remains untested.
A logical dump restored all 94 cutoff calls, excluding the two later
acknowledgments as expected. Capture resumed. Observed recovery time
was 473 ms with a 141 ms gap. This exercises A. B–E have cold restores,
duplicate races, alias-failure rollback, tenant filtering, Quarantine
and release checks, repeatable reads across Quarantine and budget refusal before decode. No claim of production parity for role provisioning,
granted API evidence, crash recovery, bundle publication or upgrades
on the experimental schemas. Those remain mandatory before adoption.

## Handoff

Proceed with #525 as an experiment. [Trace packing](https://www.braintrust.dev/blog/the-bitter-lesson-of-trace-storage)
motivates testing locality without parsing messages into a dependency
graph. Sediment's [offline controls](baseline.md) used 38,601,722 bytes
for independent calls versus 15,342,135, 13,206,372 and 12,496,854 for
1, 4 and 16 MiB Session-local targets. Repeated prior exchanges and
slightly edited files remain across record boundaries. Four MiB captured
65.8% savings with only 0.71 MB left to gain at 16 MiB. The comparison
doesn't isolate ordering from frame size. Include shuffled order and
independent controls. Compare with A, C and D including locators and
a separately readable output. Avoid double compressing opaque frames.

Start at 4 MiB and measure actual decoded block size, sparse p95/p99,
Session scans, output-only reports, backlog, write amplification, vacuum,
replay and restore. Keep oversized calls independently readable. Partition
by tenant and Session, order by observation and stable ID, verify before
publication and retain readable sources for old snapshots. Charge every
decoded neighbor against a bounded work budget without leaking hidden
evidence or changing deterministic refusals. Test late writes, retries,
interrupted publication and corrupt neighbors. Require explicit relocation
approval and a measured recovery plan before a worker or locator table.

Defer #526 until PostgreSQL-only blocks still miss a documented retention,
backup or recovery budget. Measure the cold fraction and retrieval rate,
then compare replicated storage, WAL, dumps and restore against object
storage, requests, egress, cache, recovery and operator time over several
retention windows. Require positive savings at observed rates, verified
uploads, snapshot-safe cleanup, coordinated restore within recovery
targets, isolated grants and tested outage behavior. Keep local operation
self-contained.
