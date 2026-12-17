# Training export staging

The 300-call control selects one 50-call Session. Its DPO export used
147,461,657 bytes of private files on #529. The new execution path uses
22,637,732 bytes, down 84.65%. Both produce one pair. The complete
uncompressed v5 bundle occupies 153,132,082 bytes including its manifest.
These figures describe different operations. The [aggregate results](export-staging.json)
include the [capacity fixtures](capacity.md), selected-only controls and
pilot plan. No production data was used.

## What occupies the disk

The files below coexist at projection completion. Each stage appends once,
so the sum also measures cumulative record writes for a successful probe.
The capacity runner includes three small lock files in the peak. It does
not publish the canonical bundle. A separate replay probe publishes and
reopens it, after releasing the online stage.

| Selected evidence | Before | After | Published v5 |
| --- | ---: | ---: | ---: |
| Inference calls | 145,240,069 | 22,332,144 | 150,810,407 |
| Rollout | 2,215,593 | 299,593 | 2,301,107 |
| Attributed completions | 2,915 | 2,915 | 3,283 |
| Trainer row with split | 3,053 | 3,053 | separate |
| Identities, repository witnesses and manifest | in memory | in memory | 17,285 |

The 50 full calls include typed messages and raw provider payloads with
repeated histories. Rollouts carry new messages and complete Segment
breaks. Attributed completions carry labels and evidence references.
Removing all Rollouts would save only 1.5% and break replay. Projection
already reuses these input files. The capacity metric counts no second
call store. PostgreSQL grew by 136,077,312 bytes across **six** Sessions.
Its TOAST storage and the selected file lengths have different denominators.

The private representation preserves source key order and surrogate code
points. Offline records retain the exact public envelopes. For records
of at least 4 KiB the store keeps a level 1 Zstandard frame only if smaller.
In a separate pass on the upstream selected call lines, zlib level 1 took
29,212,810 bytes against 22,332,144 for Zstandard. That difference and the
existing benchmark dependency motivated making Zstandard a runtime
dependency of sediment-export. Frames share no dictionary or state.
Each indexed read checks SHA-256 against its private span before decoding.
This protects the validated snapshot from subsequent file corruption.
Manifest checks, owner proofs and semantic replay still run independently.
A producer can withhold evidence and its witnesses together under
[ADR 0030](../docs/adr/0030-scoped-training-evidence.md).

| Step | Access, lifetime and memory |
| --- | --- |
| Snapshot and Attribution | Scoped summaries, alias owners, repository and CI witnesses live through assembly. Attribution reads eligible output content. It shares winners across consumers. |
| Rollout | One complete Session of typed history at a time. A full record, encoded bytes and compressor buffers can coexist. The Session input/output cap is 256 MiB. |
| Full calls | Ordered cursor into private frames. Each record has an offset, two lengths and a digest. Raw payloads are discarded from Session replay after decoding each call. |
| Offline reader | Hashes and snapshots each member once. Replays identities, Decisions, CI, Turns and scope. A call index and compact evidence maps survive across passes. Each Session releases its replay inputs before the next hydration. |
| Training | Reuses validated call positions. SFT groups by call, diff-SFT by commit and DPO by exact organization, model and prompt across Sessions. DPO retains up to 1 MiB of exact key objects plus map overhead and falls back to record reads. Group checks count original bytes. |
| Publication | Checks the packed replay footprint while writing original lines into the sibling directory. This costs another compression pass. The manifest follows the six members. Rename publishes the directory without copying it. Outputs and scratch can coexist. |

Limits remain 512 MiB per encoded record, 8 GiB scratch, 64 MiB for
explicit materialization of the three main populations, 128 MiB per
training group and 50,000 identities. The manifest has an 8 MiB ceiling.
Record spans, ordering and evidence maps still scale with selected rows.
Compression cannot guarantee a ratio on high-entropy inputs. Large individual
records still need full JSON encoding and decoding buffers. RSS includes
allocator retention and the benchmark API. Peak minus starting RSS is
incremental resident growth, not an allocation count.

## Measurements

All capacity pairs have equal input hashes, statement and result counts,
skip counts and ordered training digests. Each export used 36 statements.
The extra replay probe matched online and offline ordered rows in every
after run. The two larger controls also matched the upstream manifest
SHA-256, covering member hashes, counts, Policy and Quarantine revision.

| Total calls and selection | Returned | Pairs | Peak private bytes before → after | Saved | RSS MiB before → after | Elapsed ms before → after |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 60, smoke | 94 | 1 | 1,162,602 → 143,529 | 87.65% | 147.7 → 130.8 | 121 → 201 |
| 50,061, same scope | 94 | 1 | 1,162,602 → 143,529 | 87.65% | 111.7 → 110.8 | 199 → 265 |
| 228, one group | 290 | 1 | 10,260,756 → 1,009,016 | 90.17% | 175.3 → 172.3 | 319 → 1,691 |
| 228, sixteen groups | 410 | 16 | 13,430,872 → 3,086,141 | 77.02% | 194.2 → 199.6 | 530 → 1,253 |
| 300, 50 large calls | 374 | 1 | 147,461,657 → 22,637,732 | 84.65% | 507.2 → 426.4 | 1,757 → 6,213 |
| 200, 100 calls | 724 | 1 | 45,681,025 → 4,002,578 | 91.24% | 245.6 → 247.3 | 2,016 → 2,875 |

Single observations under unequal contention show higher elapsed times.
The large export's peak RSS fell while growth over its starting RSS rose
from 16.8 to 84.2 MiB. No general memory improvement follows from this.
The six-Session logical payload total was 405,742,927 bytes. This is
stored input, output and raw text, not wire traffic. The runner doesn't
measure exact PostgreSQL payload transfer across repeated reads.

For the 300-call replay, online allocated blocks at projection completion
amounted to 147,480,576 → 23,670,784 bytes. Offline projection used
153,132,757 → 22,934,585 bytes of record lengths and
153,153,536 → 22,962,176 allocated bytes. Publication including validation
took 1.13 → 3.36 seconds and opening with validation took 1.02 → 2.24
seconds. These operations overlap encoding or decoding with validation.
They do not isolate pure serialization CPU. No second copy of the final
directory is required on rename.

### Repeated selected-only controls

| Sessions × calls | Groups | Peak bytes before → after | Indexed call reads | Median elapsed ms | Median process CPU ms | Median projection ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 × 10 | 1 | 1,162,602 → 143,529 | 26 → 15 | 347 → 268 | 99 → 93 | 43 → 31 |
| 1 × 38 | 16 | 13,430,872 → 3,086,141 | 210 → 142 | 1,291 → 1,270 | 614 → 536 | 808 → 720 |
| 24 × 10 | 1 | 7,976,173 → 1,191,914 | 486 → 245 | 2,223 → 1,744 | 683 → 617 | 887 → 575 |
| 1 × 50 | 1 | 147,461,657 → 22,637,732 | 106 → 55 | 5,044 → 4,172 | 1,566 → 1,765 | 1,462 → 1,664 |

Large-content elapsed times ranged from 3.46–5.29 seconds before and
3.74–4.23 after. Process CPU rose about 13% there. Median SQL execution
was 43 → 42 ms and server fetch time was 570 → 622 ms. For sixteen
groups these were 58 → 59 ms and 72 → 141 ms. The exact-key allowance
reduces comparison reads but cannot remove them for all long prompts.
The 24-Session result still requires scratch proportional to the packed
selected content. It averages 49,663 bytes per Session in this fixture.

A second pass reversed revision order after the capacity runs finished.
The local test suite still shared the Apple M4 Pro and APFS SSD.
Stage lengths, digests, skips and indexed call reads matched the first pass.
The smaller one-Session cases were slower on this repeat. The large case
still spent more CPU. Neither pass establishes a general latency win.

| Sessions × calls | Median elapsed ms before → after | Median CPU ms before → after |
| --- | ---: | ---: |
| 1 × 10 | 107 → 136 | 62 → 78 |
| 1 × 38 | 507 → 582 | 450 → 485 |
| 24 × 10 | 542 → 538 | 471 → 459 |
| 1 × 50 | 1,677 → 1,637 | 1,300 → 1,439 |

## Reproduce

Use the disposable PostgreSQL 17 setup and dimensions in
[capacity.md](capacity.md). Run the original commands at
`0fb4f5a4b4c953cba08c8102b0343d85cfc491dd`. For the extra replay run,
copy `sim/export_staging.py` to the baseline and substitute
`python -m sim.export_staging` for `python -m sim.capacity`. Use this
wrapper for all after runs at `0bbb29bf1dabcbf5c5639786e0f5d2a378c9db21`.
The long control adds `--developers 1 --sessions 2 --calls 100 --size 2048`.
Seed 520, three writers, local APFS, arm64 macOS, 12 logical CPUs,
24 GiB RAM, PostgreSQL 17.12 and Python 3.12.16. The tests and other
benchmarks shared CPU and storage. Some after runs had documentation
or test edits in progress. Compare hashes and counts before timings.

The stack moved to `3b916934e171d80e3027b24e9aff9d74c1408cb2` during
the run. That revision deduplicates candidate windows when there are no
observation windows. The following additional controls use its core on
both sides. Run from the final checkout after syncing dependencies.

```sh
baseline=$(mktemp -d)
git archive 3b91693 packages/export/sediment_export | tar xf - -C "$baseline"
PYTHONPATH="$baseline/packages/export" uv run python -m sim.staging_controls
uv run python -m sim.staging_controls
```

These controls store the same synthetic redacted Facts directly and select
all generated Sessions over two days. They omit callback delivery and backup.
Each row summarizes three consecutive exports. SQL timing sums cursor
execution and server fetch intervals. Random reads count indexed record
accesses during projection including revalidation. Sequential scans are
excluded. The versioned capacity runner remains unchanged.

## Pilot and storage handoff

The retention plan projects 394,891,996,057 bytes of disk, 806,182,825 bytes
of process memory and 65,887 seconds. Only about 20 GiB of disk was free
before testing. These extrapolations model the capacity runner's single
selected Session. They exclude a complete week's destination and cannot
qualify #91. On a provisioned host run the pilot plan, then
`uv run python -m sim.capacity --profile pilot --execute --output /tmp/pilot.json`
for retention. For weekly qualification distribute the 2,400 Sessions over
24 weeks, select all 100 in the last week, publish and independently reopen
all 10,000 calls. Verify comparison groups, owner collisions, Quarantine
and splits against an oracle. Measure both destination space and private
stages. Keep #91 open. A separate 1,000,060-call checkpoint returned 94 rows in 36 statements
with 143,529 bytes of staging, 121.4 MiB peak RSS and the smoke digest
in 325 ms. Following the [upstream sweep](scoped-selection.md), after
the smoke restore check and before the final operations probe, use
`generate_series(0,999999)` to add one million empty calls, one matching
alias per call and 20,000 Sessions. Use `prior-<index>` for model and
Fact IDs, integer division by 50 for Session numbers, December 2, 2024 UTC
plus the index modulo 50 seconds for observation time. Run `ANALYZE` on
all three tables and verify the population. This varies metadata only.

For #524 and #525 preserve FactStore's repeatable-read
`read_training_sessions`, `read_training_candidates`,
`read_inference_call_identity_witnesses`, `read_inference_call_identities`,
`read_training_pushes`, `read_training_ci` and
`iter_inference_calls_by_ids` paths. Keep aliases and summary selection
independent of raw payloads. Attribution needs output text and tool arguments.
Rollout needs ordered typed input and output. Full v5 evidence later rereads
both with raw payloads. Prefer sequential Session reads with independent
field access. Sparse DPO and SFT lookups happen on private files after
the snapshot. Diff-SFT also reads Git. RLVR consumes complete Rollouts.
Recovery stays on live Facts. The controls cover 10 to 100 calls per
Session, up to 24 selected Sessions together and up to 16 prompt groups
with two proposals each. Measure decompression amplification for sparse
outputs and random single calls before adopting larger physical blocks.
The PostgreSQL growth and repeated histories justify evaluation. These
measurements establish no database speedup or need for migration.

For #528 the publication boundary remains the sibling directory rename.
Inject scratch failures before frame writes and destination failures before
the manifest. A killed process can leave a private sibling for operator
cleanup. A failure after rename can leave a complete destination. Validate
it before retry. Never delete other writers' directories by name alone.
