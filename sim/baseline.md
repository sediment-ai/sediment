# Agent trace baseline, December 15, 2026

**Fix scoped selection before changing storage.** A 10-call export failed
after adding unrelated history. For growing conversations, grouping payloads
by Session substantially reduced offline bytes. The experiment measures no
database speedup from changing representation.

[Reproduction commands and metric definitions](capacity.md) apply to all
results. Runs used benchmark revision `429a306` on unchanged production code
at `7f8ba75`, Apple M4 Pro (12 logical CPUs, 24 GiB), macOS 26.5.2 arm64,
Python 3.12.16 and Homebrew PostgreSQL 17.12. Each run used three writers,
seed 520 and a one-Session warmup. These are single observations with warm
caches. The client and API share a process. CPU scheduling and background
activity affect timings.

## Fixed cohort and growing history

The [regression](baseline/regression.json) starts with 10 selected calls.
Its final snapshot includes 50 other full calls and 50,001 metadata-only
calls outside the seven-day attribution window.

| Operation | 10 calls | 50,061 calls | Result rows before → after |
| --- | ---: | ---: | ---: |
| First call | 2.27 ms | 1.80 ms | 2 → 2 |
| Typed Session | 4.17 ms | 3.63 ms | 12 → 12 |
| Scoped model report | 62.25 ms | 60.98 ms | 49 → 99 |
| Scoped DPO export | 94.14 ms, one pair | **refused** at 671.19 ms | 101 → 50,069 |

`packages/export/sediment_export/derived_bundle.py::_build_derived_bundle`
loads organization summaries before filtering. The store rejects the identity
population over 50,000. The 17 statements on refusal end before projection.
At 60 full calls the [smoke export](baseline/smoke.json) still succeeds
in 138.83 ms with 49 statements, 514 result rows and 1,162,602 staged bytes.
The model report's time difference is too small to establish a trend.

A separate [early fixture](https://github.com/sediment-ai/sediment/commit/144c834)
placed metadata one day earlier. With a selected Push, that also triggered
the attribution candidate ceiling. To reproduce, run the regression command
at that revision. Moving history outside that window isolates the identity
failure. The CI-history variant is available for #523 and unmeasured here.

## Growing conversations

Both runs used three synthetic engineers and two Sessions each. The
[larger control](baseline/large.json) increased both turns and nominal tool
bytes. Compare turn medians within that run to see history growth. The
first live turn took 23.1 ms, turn 10 took 72.4 ms and turn 50 took
324.2 ms (five samples each). Each run received six duplicate acknowledgments
and zero missing, failed or refused deliveries. Exact redacted reads and
restores passed.

| Metric | 10 turns, 2 KiB | 50 turns, 20 KiB |
| --- | ---: | ---: |
| Accepted calls including warmup | 60 | 300 |
| Live accepted calls/s | 164.81 | 14.31 |
| Ack p50 / p95 / p99, ms | 13 / 36 / 39 | 145 / 450 / 562 |
| Ingest CPU, s | 0.38 | 17.16 |
| Peak process RSS, bytes | 130,793,472 | 1,446,658,048 |
| Peak pooled connections | 4 | 4 |
| Logical input, bytes | 961,144 | 202,096,567 |
| Logical output, bytes | 13,740 | 74,538 |
| Logical raw, bytes | 1,317,689 | 203,586,870 |
| Heap and forks, bytes | 196,608 | 425,984 |
| Parent indexes, bytes | 139,264 | 303,104 |
| TOAST including indexes, bytes | 720,896 | 135,389,184 |
| PostgreSQL growth, bytes | 1,056,768 | 136,118,272 |
| Growth per engineer, bytes | 352,256 | 45,372,757 |
| WAL bytes / logical byte | 0.363 | 0.346 |
| WAL bytes | 833,304 | 140,397,640 |
| Backup bytes | 349,407 | 80,924,385 |
| Restore, s | 0.074 | 4.560 |

During larger capture, the first call took 11 ms, Session 431 ms, report
1.07 s and export 11.62 s. After capture these took 3 ms, 183 ms, 130 ms
and 1.87 s. The one-pair export staged 147,461,657 bytes. Process peak
includes verification and offline codecs, so it cannot size the API alone.

## Offline compression

The larger control tests [Steere and Goyal's trace packing hypothesis](https://www.braintrust.dev/blog/the-bitter-lesson-of-trace-storage).
Each mode round-tripped the same 405,757,975 payload bytes.

| Zstd frame boundary | Frames | Bytes | Encode CPU ms | Decode CPU ms |
| --- | ---: | ---: | ---: | ---: |
| Field | 900 | 72,051,228 | 368.7 | 141.8 |
| Call | 300 | 38,614,368 | 227.8 | 88.2 |
| 1 MiB compressed | 16 | 15,298,917 | 132.5 | 57.2 |
| 4 MiB compressed | 8 | 13,163,154 | 124.5 | 49.1 |
| 16 MiB compressed | 6 | 12,453,636 | 123.5 | 52.3 |
| Session | 6 | 12,453,636 | 123.3 | 41.9 |

Four MiB used 66% fewer bytes than per-call compression. No Session crossed
16 MiB compressed. The repeated control compressed to 37,255 bytes per
Session and the high-entropy control to 4,685,198. This spread explains
why repeated labels alone are a poor forecast. Physical PostgreSQL includes
metadata, indexes and page costs that these offline frames omit.

## Next experiments

1. For #521 rerun regression after scoped dependency selection. Require the
   same pair, full Session, complete ambiguity checks and bounded transferred
   rows. For #523 vary CI history and attribution windows independently.
2. For #522 measure staging and offline validation with the larger control.
   For #35 increase the number of eligible pairs before attributing costs
   to DPO sorting. This run has one pair.
3. For #524 and #525 compare actual PostgreSQL reads and restores against
   per-call and 1–4 MiB blocks. Include random-call decode amplification,
   redaction, concurrent writers and failure recovery before migration.
   There is no measured need here for object storage or a message graph.

[The pilot](baseline/pilot-plan.json) and [enterprise day](baseline/enterprise-plan.json)
are **unrun**. The planning model gives 1.47 TB and 9.57 TB of scratch space
respectively. Neither projection qualifies a deployment. The keyword scan
from #102, full #91 rehearsal and production network costs remain separate.
