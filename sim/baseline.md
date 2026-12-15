# Agent trace baseline, December 15, 2026

**Fix scoped selection first.** At 50,061 calls, a 10-call DPO export
read 50,069 result rows and refused. Session packing reduced offline
payload bytes. The experiment measures no database speedup from packing.

[Commands and measurement definitions](capacity.md) apply to all runs.
Benchmark `5107ea9` uses unchanged production code at `7f8ba75`. The
one-group comparison at `6647b66` uses the same benchmark code. The
machine ran Homebrew PostgreSQL 17.12 and Python 3.12.16 on macOS 26.5.2
arm64, Apple M4 Pro, 12 logical CPUs and 24 GiB RAM. Each run used three
writers, seed 520 and a one-Session warmup. These are single observations.
Tests ran on a separate PostgreSQL cluster on the same host during part of
the rehearsal. Shared CPU and disk can affect timings.

## Fixed cohort and growing history

The [regression](baseline/regression.json) starts with 10 selected calls.
The final snapshot includes 50 other full calls plus 50,001 metadata-only
calls outside the seven-day attribution window.

| Operation | 10 calls | 50,061 calls | Result rows before → after |
| --- | ---: | ---: | ---: |
| First call | 2.48 ms | 1.76 ms | 2 → 2 |
| Typed Session | 4.82 ms | 3.98 ms | 12 → 12 |
| Scoped model report | 70.10 ms | 74.77 ms | 49 → 99 |
| Scoped DPO export | 92.86 ms, one pair | **refused** at 714.67 ms | 101 → 50,069 |

`packages/export/sediment_export/derived_bundle.py::_build_derived_bundle`
loads organization summaries before filtering. The store rejects the identity
population over 50,000. The 17 statements on refusal end before projection.
At 60 full calls the [smoke export](baseline/smoke.json) still succeeds in
147.58 ms with 49 statements and 514 result rows. The report difference is
too small to establish a trend.

An [earlier experiment](https://github.com/sediment-ai/sediment/commit/144c834)
put metadata one day earlier. With a selected Push, that also triggered the
attribution candidate ceiling. Moving calls back 30 days isolates identity
cost. The unrelated CI outcome variant for #523 remains unmeasured.

## Growing conversations

The [larger control](baseline/large.json) increased both turns and tool
bytes. Within that run, median callback time rose from 28.66 ms on
turn 1 to 65.46 ms on turn 10 and 201.49 ms on turn 50 (five samples
each). Each run received six duplicate acknowledgments and zero missing,
failed or refused deliveries. Exact redacted reads and restores passed.

Version 2 assigns three Sessions to each of two engineers so two branches
can share the same engineer and parent. The earlier three-engineer fixture
had inconsistent fork ownership and chronology. Its per-engineer values
and timings are not directly comparable. Sizes and RSS below are bytes.
Phase RSS includes retained allocations. The process also hosts the API,
so concurrent phases share memory. Sampling every 5 ms can miss short peaks.

| Metric | 10 turns, 2 KiB | 50 turns, 20 KiB |
| --- | ---: | ---: |
| Accepted including warmup | 60 | 300 |
| Live accepted calls/s | 143.98 | 15.55 |
| Ack p50 / p95 / p99, ms | 14.86 / 37.87 / 41.42 | 139.43 / 412.48 / 498.31 |
| Ingest CPU, s | 0.45 | 16.5 |
| Peak pooled connections | 5 | 6 |
| Warmup RSS | 118,652,928 | 201,244,672 |
| Live ingest with probes RSS | 125,124,608 | 529,858,560 |
| Verification RSS | 124,567,552 | 527,040,512 |
| Codec RSS | 141,787,136 | 512,409,600 |
| Final Session read RSS | 142,180,352 | 521,502,720 |
| Final export RSS | 142,213,120 | 556,023,808 |
| Whole process peak RSS | 142,213,120 | 556,023,808 |
| Logical input | 958,900 | 202,089,043 |
| Logical output | 13,740 | 74,538 |
| Logical raw | 1,315,445 | 203,579,346 |
| Heap and forks | 204,800 | 425,984 |
| Parent indexes | 139,264 | 303,104 |
| TOAST including indexes | 712,704 | 135,348,224 |
| Total PostgreSQL growth | 1,056,768 | 136,077,312 |
| Growth per engineer | 528,384 | 68,038,656 |
| WAL | 827,680 | 140,326,528 |
| WAL / logical byte | 0.362 | 0.346 |
| Dump | 340,330 | 80,949,516 |
| Verified restore, s | 0.078 | 3.831 |
| Peak staged file lengths | 1,162,602 | 147,461,657 |

All four probes overlapped real delivery in the larger control. The middle
column counts only the union of delivery intervals within each probe.
The four probes ran together. Final reads ran sequentially.

| Probe | Elapsed ms | In-flight delivery ms | After capture ms |
| --- | ---: | ---: | ---: |
| export | 9684.89 | 9680.95 | 1904.31 |
| report | 8186.54 | 8182.95 | 152.14 |
| session | 571.86 | 570.71 | 139.08 |
| single | 6.11 | 5.16 | 2.13 |

Peak staged file lengths equaled the projection-completion measurement on
these successful exports. The regression refusal still used 9 bytes for
the temporary stage lock. Stage sizes exclude filesystem allocation overhead.

## Multiple DPO groups

The [groups control](baseline/groups.json) selected 38 calls out of 228.
The same 32 attributed completions yielded 16 distinct prompt pairs and
zero skips before, during and after live capture. The final 638.54 ms export
spent 286.91 ms preparing the DPO projection. Peak staging was 13,430,872
bytes. The [one-group comparison](baseline/one-group.json) kept the
same number of calls and Sessions. It produced one pair in 472.13 ms,
including 132.56 ms in projection, and staged 10,260,756 bytes. Both
exports issued 49 SQL statements and 970 streamed fetches. More groups
also change prompt content, Decisions and Git evidence. This comparison
exercises #35's grouping path without isolating comparator CPU.

## Offline compression

The larger control tests [Steere and Goyal's trace packing hypothesis](https://www.braintrust.dev/blog/the-bitter-lesson-of-trace-storage).
Every mode round-tripped 405,742,927 bytes through incremental
frame digests. The CPU figures include streaming codec calls.

| Zstd frame boundary | Frames | Bytes | Encode CPU ms | Decode CPU ms |
| --- | ---: | ---: | ---: | ---: |
| fields | 900 | 72,027,617 | 382.14 | 171.84 |
| call | 300 | 38,601,722 | 238.91 | 108.16 |
| 1MiB | 16 | 15,342,135 | 138.22 | 63.86 |
| 4MiB | 8 | 13,206,372 | 131.72 | 59.41 |
| 16MiB | 6 | 12,496,854 | 131.09 | 59.09 |
| session | 6 | 12,496,854 | 130.85 | 59.31 |

Four MiB used 65.8% fewer bytes than per-call compression. No Session
crossed 16 MiB compressed. Whole-Session bytes ranged from
37,255 on the repeated control to 4,685,198 on seeded base64.
PostgreSQL growth includes metadata, indexes and pages that frames omit.

## Planning only

Pilot and enterprise populations are **unrun**. The two measured controls
and regression RSS delta inform the following planning scenarios. These
extrapolations cannot qualify a deployment or predict production throughput.
The JSON files include both scenarios and the calibration revisions.

| Population | Scratch TB | Process RAM GB | Hours |
| --- | ---: | ---: | ---: |
| [pilot](baseline/pilot-plan.json) | 0.39 | 0.81 | 18.3 |
| [enterprise](baseline/enterprise-plan.json) | 4.11 | 3.16 | 157.6 |

## Handoff

1. For #521 replace the regression refusal expectation and its test with
   successful selection. Preserve the pair, full Session and ambiguity
   checks. For #523 vary CI history and attribution windows independently.
2. For #522 compare peak staging with the larger control. For #35 instrument
   grouping and decoding in the two 38-turn runs before changing fetch sizes.
3. For #524 and #525 measure actual PostgreSQL reads, concurrent writes and
   restores with per-call and 1–4 MiB blocks. Include random-call decode
   amplification, redaction and failure recovery. The current evidence
   does not justify a message graph or object storage.
