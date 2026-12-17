# Operating envelope on one Mac, 17 December 2026

Production revision `3344a78c442a6af35b4f4cd128c9a06b37fb68ef`.

**86 offered calls/s passed three five-minute mixed trials.** This is
the highest whole-number rate below 87. The lowest in-window rate was
85.987 new calls/s. At 87/s the earlier shared-driver trials split
one pass and one admission failure. There is no demonstrated engineer
population or long-run ceiling. Keep PostgreSQL TEXT and native TOAST.

## Repeated five-minute mixed workloads

[Reproduce the series](../enterprise.md#five-minute-isolated-repeats)
with runner `79d398ddc028197eacef62328c24c65095cf3f3c`. Each trial used
a fresh cluster, six history lanes, eight sender threads, 64 queue
places, no retries and one serial reader. The reader ran 488–490 cycles
and 55 ten-call exports per trial. Each export reopened the training
output. The three fixtures generated 617–647 distinct owners per trial,
with mean HTTP bodies of 54.3–54.9 kB. All 77,400 scheduled calls
reconciled including aliases and Session ownership. No drops, duplicates
or refusals occurred. Latency runs from due time to receipt, including
drain. The rate column excludes drain.

| Mixed seed | New/s in window | Ack p50 / p95 / p99 ms | Peak queued | Pending at 300 s | Drain ms | Ack p95 during reports / exports ms |
|---|---:|---:|---:|---:|---:|---:|
| [539](results/mixed-86-539.json) | 85.987 | 10.8 / 39.4 / 121.5 | 17 | 4 | 21.9 | 50.1 / 51.5 |
| [540](results/mixed-86-540.json) | 86.000 | 10.7 / 41.4 / 108.8 | 10 | 0 | 0 | 62.8 / 38.8 |
| [541](results/mixed-86-541.json) | 86.000 | 10.9 / 47.1 / 122.0 | 13 | 0 | 0 | 81.0 / 105.4 |

All three passed the half-window backlog check. At most 15 calls were
pending at a 15-second boundary, with up to seven still waiting. All four
pending at the first run's deadline had started. Summary p95 stayed below
1.3 ms and point p95 below 2.5 ms. Longer requests have more opportunity
to overlap reads, so the conditional percentiles alone cannot establish
an export penalty.

### Sender isolation and resource accounting

A spawned sender owns scheduling and HTTP delivery. Reads, exports and
sampling run in the coordinator. Uvicorn and PostgreSQL have their own
processes. All shared the Mac, disk and loopback. The five trials ran
sequentially without concurrent test suites. The following CPU seconds
use the before-to-deadline samples. PostgreSQL deltas exclude work by
backends that exited between samples and can lose their prior CPU totals.

| Trial | Sender | Coordinator | API | Live PostgreSQL | Wake / dispatch / response p99 ms |
|---|---:|---:|---:|---:|---:|
| [HTTP stub 539](results/transport-86-539.json) | 32.5 | 21.8 | 0.4 | 0.2 | 4.2 / 4.3 / 4.8 |
| [Capture 539](results/capture-86-539.json) | 14.9 | 5.1 | 197.0 | 6.3 | 2.9 / 136.7 / 102.7 |
| Mixed 539 | 14.4 | 32.8 | 189.1 | 11.6 | 2.9 / 26.9 / 88.1 |
| Mixed 540 | 13.9 | 32.6 | 187.1 | 9.9 | 2.9 / 15.5 / 91.0 |
| Mixed 541 | 14.2 | 32.9 | 191.0 | 6.5 | 2.9 / 29.3 / 98.9 |

The stub completed 25,800/25,800 in-window with peak queue two and
zero timed writes. This confirms sender capacity at the offered rate.
The API path had longer response times and occasional waits for free
sender slots even with prompt scheduler wakeups. Seed 539 used identical
bodies in all three modes. Capture alone reconciled all 25,800 with
two still in flight at the deadline, peak queue 36 and acknowledgment
p95/p99 of 52.3/228.5 ms. Mixed p95 was 25% lower in this pair. That
does not show a benefit from reads. A single sequential control cannot
separate host variation from workload effects.

API CPU averaged 0.62–0.64 cores under mixed load. CPU totals cannot
resolve API work, pool waits, database contention or shared-host stalls
during individual spikes. No component was shown to saturate at 86/s.
The earlier 87/s failure filled the client queue. Changing both sender
isolation and rate prevents attributing that difference to either one.

Mixed post-drain relation growth was 846–875 MB and WAL 927–959 MB.
Sampled tree peaks were at most 2.45 GB scratch and 875 MB summed RSS.
From 150 to 300 seconds API RSS rose by at most 3 MB, coordinator RSS
by under 1 MB. The sender retained timing records and grew by up to
7 MB over that interval. Live PostgreSQL RSS fluctuated up to 506 MB
and can double-count shared pages. The one-second guard can miss peaks.
These observations cover five minutes only. Three successes on one
machine give no availability guarantee or basis for interpolating a
fractional rate, qualifying 87/s or projecting a working day.

## Adversarial review of the original results

The original version 1 records are preserved. Rechecking the published
counters under the stricter deadline threshold left the pass/fail split
unchanged. A stored aggregate cannot establish missing per-event details.
The five-minute fixture generated **630 distinct owners**, reconstructed
from its seed and lane sequence. The 5,000 setting specifies the range of
owner identifiers. Only six histories could advance concurrently.
In particular, this did not measure a workday for 5,000 engineers.

The original projection code could accept a failed recovery with valid
capture totals. The revised checks require a completed PASS, consistent
storage components, positive total growth and WAL, and recovery evidence
when requested. Both published projection tables regenerate exactly.
The original out-of-window Quarantine control proved point visibility
only. The new test hides an eligible call inside the week as well.
Mixed reads and exports remain DB-direct driver background load.

| Version 2 check | Observed outcome |
|---|---|
| [Six-second mixed](results/review-mixed.json) | 240/240 new calls, six generated owners, 21 ms p95 |
| [Two weeks](results/review-retained.json) | 20 of 40 historical calls selected, all 80 new calls stored |
| [Restart and restore](results/review-restart.json) | 60/60 reverified with a matching backup fingerprint |
| [In-flight interruption](results/review-interrupted.json) | Direct FAIL, 107 stored and 13 replayed, 120 verified |
| [Deliberate overload](results/review-overloaded.json) | FAIL, 453 drops, 268 stored and three duplicates despite 59 ms acknowledged p95 |

The last control shows why successful-request latency alone is misleading.
The version 2 smoke files identify the checkout before the review edits
were committed. The reviewed runner is in `c142e6e`. See the
[changed method and commands](../enterprise.md#review-controls).

## Deployment

Apple M4 Pro, 12 logical CPUs, 24 GiB RAM, Darwin 25.5 arm64, APFS,
approximately 16 GiB free on the internal volume. Python 3.12.16, PostgreSQL
17.12, schema 0017_session_commit_lookup. One Uvicorn worker, 5 pooled
connections plus 5 overflow, 30 s checkout timeout, 25 MiB API body limit
and 8 MiB sender limit. The [archive control](results/archive.json) records
the effective disposable settings including 32 MiB shared buffers, 128 MiB
max WAL size, pglz, autovacuum, fsync and synchronous commit. These are
the reliability harness settings. Production hardware and defaults may differ.

Over the one-second idle interval following warmup, API CPU increased by
0.00046 s and live PostgreSQL CPU by 0.0063 s. RSS started near 113 MB
and 79 MB respectively. The host was shared. Some screens overlapped
other local setup or verification. This limits fine comparisons.
See the [method and pass criteria](../enterprise.md) and [raw aggregate
records](results). Early sweep files predate the additional backlog,
relation and settings samples and post-load alias checks. Their planning
estimates were more conservative. Replay the declared parameters using
the current preflight.

## Five-minute mixed rerun

The [review repeat](results/review-target.json) on `db9a21c` ran after
the local suite exited. The original and revised drivers produced the
same SHA-256 request digest. Both offered 87/s for 300 seconds using
eight writer slots, six history lanes, a 64-place queue and ten-call
exports. The API, schema and storage were unchanged. The runner revisions
differ in reader scheduling, Quarantine controls and accounting. The
host was shared. This comparison tests repeatability of the operating
claim. It cannot attribute the change to any specific component.

| Observation | Original | Review repeat |
|---|---:|---:|
| Scheduled | 26,100 | 26,100 |
| New receipts verified | 26,100 | 26,077 |
| Dropped before dispatch | 0 | 23 |
| New/s inside window | 87.000 | 86.923 |
| Peak queue / 64 | 21 | 64 |
| Dispatch lag p95 / p99 ms | 4.9 / 22.7 | 79.2 / 418.6 |
| Acknowledged p50 / p95 / p99 ms | 11.3 / 40.1 / 115.7 | 13.6 / 171.4 / 513.6 |
| Export cycles | 55 | 54 |
| Overlapping capture p95 ms | 48.5 | 471.3 |
| Direct verdict | PASS | **FAIL** |

The repeat exceeded the zero-drop allowance despite satisfying the
aggregate latency thresholds and ending empty. The 23 rejected attempts
never reached HTTP. All 26,077 acknowledged calls reconciled with their
aliases and owners. No acknowledged loss was observed. The slowest dispatch
wait was 996 ms. At 87/s even a brief stall can exhaust the queue.
Fifteen-second samples showed at most 11 outstanding calls and would have
missed the peak. One sampled PostgreSQL backend waited on a transaction
ID. That alone cannot explain the incident.

The repeat measured 476 read cycles and 1,223 requests overlapping
exports. Their p99 was 1,001 ms. Long requests are more likely to overlap
a read, so conditional latency does not identify the cause. At 300.017 s
the deadline sample showed 852.02 MB of public relation growth and
937.18 MB of generated WAL. The failed repeat is excluded from the
resource projection inputs. The new series changes the sender process
boundary, so the earlier 87/s result remains unresolved.

## Original five-minute mixed checkpoint

[26,100 scheduled arrivals](results/target.json) produced 26,100 new
receipts inside the window. All redacted Facts and their aliases and
Session owners reconciled. No duplicate, refusal, drop or ending backlog.
Scheduled p50/p95/p99 were **11.3/40.1/115.7 ms**. The maximum was 354 ms.
Dispatch lag p95 was 4.9 ms. Eight writers were simultaneously active at
peak. The queue peaked at 21 and outstanding work at 15-second boundaries
ranged from zero to three. Six lanes generated 689 Sessions over the run.
HTTP bodies averaged 54,961 bytes with p99 157,501 and maximum 230,520.

There were 491 read cycles. Those reads and exports are DB-direct
background load in the driver process (in-process FactStore and export
libraries), not requests through the API worker. Point, metadata, Session
and model report p95 were 2.5, 1.2, 5.0 and 75.2 ms. All 55 exports of
the ten-call control reproduced one DPO pair and one SFT row. Export p95
was 212 ms. Across 1,032 overlapping captures p95 was 48.5 ms and p99
301 ms. Investigate that tail with repeated matched runs before
attributing it to exports. Do not read mixed latency deltas as
API-path retrieval cost.

The version 1 resource interval includes drain, aggregation and a
statistics delay. API CPU grew by 188.7 seconds, driver plus reader by 49.0 and live
PostgreSQL processes by 14.1. Sampled API RSS leveled near 136 MB.
Driver RSS went from 130 to 137 MB and summed PostgreSQL RSS from 234
to 452 MB. Peak tree RSS was 825 MB. The database memory plateau needs
a longer run. Sampled connections ranged from six to eight, with zero
blocked at those instants. Scratch peaked at 2.45 GB.

Public relations grew by 852.53 MB including 809.56 MB TOAST and 16.55 MB
non-TOAST indexes. Alias relations grew 13.10 MB and Sessions 0.21 MB.
WAL increased 935.79 MB (3.12 MB/s, 35.85 kB/call, 1.36 MB/generated
Session), with 14 requested checkpoints and 9,017 additional full-page
images reported. Session statistics advanced by 688 inserts and 25,368
updates including 25,323 HOT. Three autovacuums and five autoanalyzes
ran. Estimated dead tuples peaked at 234 in samples and ended at 67 before
explicit vacuum. PostgreSQL statistics lag the independent ledger.

A [60-second capture control](results/minutecapture.json) and
[60-second mixed repeat](results/minutemixed.json) had the same request
digest and 137 Sessions each. Both stored all 5,220 calls, one in drain
(12 and 11 ms respectively). Capture p50/p95/p99 were 12/104/247 ms.
Mixed measured 13/90/240 ms. Across 232 captures overlapping 11 exports,
p95 reached 210 ms. Overall p95 moved in the opposite direction from
the ten-second comparison. The near-identical API CPU totals (38.3 and
38.7 seconds) and variable tails warrant repeated controlled trials.
The short repeats do not resolve the five-minute admission failure.

## Capture screens

![Throughput plateaus near 130 receipts per second while p95 rises above 600 ms at 150 offered.](screen.svg)

Five seconds per point, eight writer slots. Rates are per second inside
the window. Stored counts include drain. Latencies in ms include scheduled
waiting. Each point starts with empty histories so slower runs also have
shorter prompts. Small samples give weak tails.

| Offered | New/s | Stored | Dropped | p50 | p95 | p99 | Result |
|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | 1 | 5 | 0 | 17.7 | 23.5 | 23.5 | PASS |
| 5 | 5 | 25 | 0 | 16.3 | 22.2 | 24.2 | PASS |
| 10 | 10 | 50 | 0 | 16.5 | 23.9 | 27.8 | PASS |
| 20 | 20 | 100 | 0 | 13.3 | 22.7 | 31.5 | PASS |
| 40 | 40 | 200 | 0 | 12.7 | 19.1 | 20.3 | PASS |
| 60 | 60 | 300 | 0 | 11.2 | 18.3 | 27.3 | PASS |
| 87 | 87 | 435 | 0 | 9.9 | 25.1 | 35.3 | PASS |
| 100 | 100 | 500 | 0 | 10.1 | 42.0 | 66.7 | PASS |
| 150 | 128 | 712 | 38 | 389 | 635 | 657 | FAIL |
| 200 | 129.2 | 716 | 284 | 529 | 674 | 688 | FAIL |

A finer five-second sweep with the same eight writer slots repeated
120 and 130/s twice during post-run verification. Both 120/s screens
passed at p95 192 and 171 ms, with up to 19 queued. Both 130/s screens
failed at p95 289 and 397 ms, with up to 46 queued. No drops occurred
in those four runs. This narrows the short latency boundary only.

At 87/s, configured writers 1, 2, 4, 8, 16, 32 and 64 reached actual peaks
of 1, 2, 4, 4, 16, 4 and 7 respectively. Corresponding p95 values were
34, 26, 26, 25, **507**, 26 and 38 ms. The 16-writer run failed latency
and sampled transaction and tuple waits. It drained all 435 calls.
The outlier prevents any claim that 87/s is reliably safe at every
concurrency. Only 16 simultaneous requests were demonstrated in this series.

The [single-lane control](results/one.json) reached p95 147 ms versus
25 ms for six lanes at 87/s. Its mean body was also larger (61 versus
51 kB), so this cannot isolate row contention.

The [HTTP stub](results/transport.json) handled 870/870 through the
installed sender in one second, p95 dispatch lag 0.27 ms. At 150 and
200/s against Sediment, all eight slots and all 64 queue places filled.
API CPU rose by 5.99 and 6.43 CPU seconds respectively including drain.
The observed throughput near 130/s and CPU near one core make the API
a bottleneck candidate. The HTTP stub used a different concurrency and
duration, so it does not isolate the client under sustained pressure.
This does not isolate normalization, Basic redaction, serialization,
authentication, the GIL or SQL waits. No evidence establishes disk or
WAL saturation. Profile the API and compare two workers with the same
aggregate pool budget before changing storage or Session writes.

## Matched content and interference

The ten-second 87/s comparison used identical 870 intents. HTTP body
mean was 50,912 bytes, p10/p50/p90/p95/p99/max were
12,713/46,496/97,270/108,185/119,488/127,702. Mean normalized input,
output and raw were 44,761, 247 and 50,046 bytes. Raw overlaps input.
The [capture control](results/comparecapture.json) includes all byte totals.

| Traffic | Stored | New/s | p50 ms | p95 ms | p99 ms |
|---|---:|---:|---:|---:|---:|
| Capture | 870 | 86.9 | 9.9 | 26.4 | 39.5 |
| With DB-direct reads | 870 | 86.9 | 10.2 | 29.1 | 46.6 |
| With DB-direct reads and exports | 870 | 86.9 | 10.8 | 34.0 | 52.8 |

Mixed p95 was 29% higher under DB-direct background load in the driver
(not API-worker retrieval). The two exports averaged 203 ms. The 37
overlapping captures had p95 23.6 ms, so export interference alone
does not explain that change. The mixed run overlapped setup of a
separate history fixture. Repeat on an idle host. Early control attempts
incorrectly held Quarantine provenance constant across release and
re-quarantine. Final runs compare at a fixed revision and check both
revision increments separately.

At 512 nominal tool bytes p95 fell to 10.7 ms and growth to 11.7 kB/call.
At 20,480 nominal bytes, 300 calls averaged 369 kB on the wire and
213 kB physical. Even 30/s failed with 22.9/s inside the window and
2.84 s p95. All 300 eventually arrived. These are different payload
populations from the storage layout experiments.

## Maintenance and recovery

The [held snapshot](results/held.json) lasted 11.19 s. With 870 new calls,
estimated dead Session tuples reached 769 versus 51 with short reads.
Reported update deltas were 778 in each and HOT deltas were 745 versus
778. These counters lag actual writes. After release and explicit VACUUM
ANALYZE both estimates were zero. Reusable space does not imply a smaller
file. Keep transactions short. No Session redesign follows from this pair.

| Burst | Seconds | Attempts | Stored | Duplicates | Dropped | Verdict |
|---|---:|---:|---:|---:|---:|---|
| 174/s | 5 | 870 | 731 | 0 | 139 | FAIL |
| 435/s | 2 | 870 | 371 | 0 | 499 | FAIL |
| 870/s + retries | 1 | 956 | 214 | 13 | 729 | FAIL |

Drops occurred at admission to the driver. These experiments did not
queue the excess in SQLite. The last case drained admitted requests in
537 ms. After immediate PostgreSQL shutdown the first direct read succeeded
at 130 ms and the first duplicate HTTP receipt at 139 ms including stop.
All 214 new keys reverified. A separate 870-call control reverified all
870 and dumped 13.03 MB in 0.74 s, restored in 0.78 s. The quiescent
fingerprint covers calls, Sessions, aliases, Decisions, Pushes and commit
observations. It excludes separate Git storage and other tables.

An [in-flight PostgreSQL restart](results/outage.json) at 40/s over
ten seconds intentionally failed direct availability. Of 400 intents,
377 succeeded immediately and 23 returned retryable HTTP. A read
succeeded 645 ms after stopping, including a 500 ms forced outage.
The driver explicitly enqueued 926,888 bytes and held them until the
window ended. All 23 were absent before replay and stored on retry.
Drain took 173 ms including the pre-replay lookup. All 400 reconciled.
That is a bounded retry result for this injected outage only.

The [reliability smoke](recovery.json) passed eleven scenarios. Its pinned
backup restored 94 calls and excluded two later acknowledgments. Disk
exhaustion was untested. These small recovery probes establish neither
host-loss coverage nor an RPO or RTO at sustained load.

## Weekly pilot

[Four weeks](results/weekly.json) of five complete 100-call Sessions
each produced an exact 500-call final cohort over 1,500 unrelated calls.
The report took 159 ms. Building, projecting, publishing, reopening and
reprojecting took 22.8 s. 192 of 200 new calls overlapped it. Capture
p95 was 51.5 ms. Sampled staging was 20.03 MB and destination 160.61 MB.
One DPO pair and zero scoped SFT rows matched offline. The ten-call mixed
control produced one of each. The weekly result gives no scoped SFT
coverage; revised screening requires a separate seed-cohort positive SFT
control measured before weekly CI. These published weekly records lack
that field.

The [24-week reduced control](results/history.json) selected exactly
300 of 7,200 full calls (three Sessions per week). The report took
141 ms, bundle cycle 15.47 s, staging sample 15.85 MB and destination
105.61 MB. One DPO pair and zero scoped SFT rows reopened exactly. 192 of
200 arrivals overlapped export. This run overlapped local suite work,
so treat its timings as descriptive only. Reads and exports here are
also DB-direct background load, not API-worker traffic. Separately the
scoped regression passed with 50,001 unrelated metadata calls and 60 full
calls. Older million-call evidence remains metadata-only.

The 100-Session weekly selection over 240,000 full calls is UNTESTED.
The revised combined plan is **427.37 GB** decimal (`disk_bytes`), about
**398 GiB** of planned scratch plus the **2 GiB** watchdog reserve; the
documented operator flag is still `--disk-gib 512`, which needs at least
**514 GiB** free on the host. That is roughly 410 GB beyond local free
space. Provision a dedicated host accordingly, with 32 GiB RAM as a
starting budget, PostgreSQL 17 and separate CPU capacity for load
generation. These are experiment budgets. Production sizing requires
hardware-specific measurement. Test actual export limits unchanged,
including offline validation, cross-window identity and authorization
controls.

Published `weekly.json`, `history.json` and `review-retained.json` still
carry historical PASS labels for retained-week selection and DPO, but
they predate the required seed-cohort positive SFT control. Under the
revised mixed screening they no longer validate as PASS until re-run.

## Resource model

The [five-minute reference](target-projections.json) gives **16.33 MB per
standard engineer-day** (32,664 bytes/call). At 5,000 engineers that
projects to 81.66 GB/day, 1.80/5.39/21.86 TB over 30/90/365 days,
89.64 GB/day WAL and 11.20 GB of WAL for one active hour. Regenerate
with `uv run python -m sim.enterprise.projections sim/enterprise/results/target.json`.
The shorter archive reference below includes an actual backup and
illustrates sensitivity to the sampled histories.

Regenerate [the 18 archive scenarios](projections.json) with
`uv run python -m sim.enterprise.projections sim/enterprise/results/archive.json`.
These are PROJECTED. Average demand divides daily calls by 28,800 seconds.
A burst is ten times that average. Multiply daily bytes by 22 working days
per 30 calendar days. The following matrix holds content cost fixed at
the archive control, about 29,727 physical bytes per call including
indexes. It prices the traffic assumption in bytes only.

| Engineers | Standard calls/day | Average/s | 10×/s | Light GB/day | Standard GB/day | Heavy GB/day | Standard TB/365 days |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | 50,000 | 1.74 | 17.4 | 0.30 | 1.49 | 5.95 | 0.40 |
| 500 | 250,000 | 8.68 | 86.8 | 1.49 | 7.43 | 29.73 | 1.99 |
| 1,000 | 500,000 | 17.36 | 173.6 | 2.97 | 14.86 | 59.45 | 3.98 |
| 2,500 | 1,250,000 | 43.40 | 434.0 | 7.43 | 37.16 | 148.63 | 9.95 |
| 5,000 | 2,500,000 | 86.81 | 868.1 | 14.86 | 74.32 | 297.27 | 19.89 |
| 10,000 | 5,000,000 | 173.61 | 1,736.1 | 29.73 | 148.63 | 594.53 | 39.78 |

Light assumes 5 × 20 calls, standard 10 × 50 and heavy 20 × 100. These
multipliers vary volume alone. At 500 calls/day the small, representative
and large screens imply 5.9, 14.9 and 106.5 MB per engineer. Longer
Sessions repeat earlier tool results more often. Compaction reduces
prefix length, while high entropy weakens TOAST savings. This fixture
does not establish the customer's mix of those effects.

For 5,000 standard users the same projection yields 127 GB HTTP/day,
1.51 GB/day of non-TOAST indexes included in 74.32 GB/day storage,
76.27 GB/day cumulative WAL and 37.44 GB/day equivalent logical archive
including seed overhead. This archive factor is specific to that small control. One hour of average WAL is 9.53 GB. Size retained
WAL separately for checkpoints, replication and outages. At 90 days allow
4.90 TB live plus a second such population for restore, archive space,
WAL, maintenance and separate staging and destination volumes. Do not
scale the short restore timings into recovery promises.

## Decisions and next tests

1. Move the sender to dedicated hardware. Repeat 86 and 87/s with the
   same isolated runner, then probe 100–150/s varying replicas and limiting
   total pool connections. Capture pool wait, request CPU breakdown,
   device latency and actual API retrieval worker refusals. A second API worker is a
   diagnostic experiment. Its benefit has not been established. First rule out
   same-Session contention with matched single and many-lane controls.
2. Budget direct senders for admission failure. Test bounded sender
   persistence during synchronized bursts and replay under concurrent
   restart. Separate unknown commits from client overload. Avoid long
   snapshots and monitor oldest xmin and dead tuples.
3. Reprice retention with customer-approved synthetic distributions.
   The archive control attributes 24.40 of 25.86 MB growth to TOAST
   including its indexes. [Field compression](../inference-storage.md)
   saved roughly 45% on a different large fixture. Revisit only against
   a specific retention constraint. [Packing](../trace-packing.md)
   saved roughly 79% there but [increased WAL](../packing-checkpoints.md)
   about 2.33× in one configuration. Neither result demonstrates a
   better sustained tradeoff here. Defer #526 until local retention,
   backup or recovery constraints survive a measured deployment test.

## Known gaps

- The full eight-hour day, 15-minute and one-hour runs at 87/s are
  UNTESTED. The latter two require roughly 37.7 and 149.3 GB under
  this preflight before reserve. Keep the 87/s plan, set duration to
  900 or 3600 and allow 40 or 160 GiB scratch respectively, plus
  reserve. Increase setup to 7200 seconds and RSS allowance to 8 GiB.
- Hardware-isolated repeats, historical unscoped reports, replay through
  an API process replacement, autonomous client retry storms, controlled
  pool exhaustion during open-loop capture, same-Session versus many-owner
  contention and a full authorization matrix remain open.
- Query transfer bytes, exact worker admission and pool waits, full
  autovacuum durations and physical disk I/O attribution need further
  instrumentation. No sustained CPU or RAM scaling law is established.
- The seeded histories model interleaving and compaction. They do not
  calibrate real developer activity or all cross-window identity collisions.
  Repository evidence is sparse. No private prompts or customer data
  were used.


## Readiness

AMBER applies only to short screens. Sustained admission and engineer
populations remain RED or UNTESTED. No row below qualifies an engineer
ceiling.

| Scope | Classification | Boundary |
|---|---|---|
| 1–100/s capture screens, two 120/s screens | GREEN | Five seconds each, small samples at lower rates |
| 86/s isolated mixed | GREEN for five minutes only | Three passes, six lanes, ten-call exports; not a sustained day rating |
| 87/s mixed five-minute runs | RED | One pass and one admission failure; not a sustained rating |
| 87/s at 16 writer slots | RED | One latency failure, variable active count |
| 130–200/s capture, 2× to 10× bursts, 30/s large | RED | Latency or admission failure |
| 100–2,500 engineer populations | UNTESTED | Short screens only; no sustained day or burst qualification |
| 5,000 engineers (modeled 87/s average and 10× burst) | RED | Average-rate repeat lost arrivals; burst failed |
| 10,000 engineers | RED | 174/s for five seconds dropped arrivals; population untested |
| 24-week weekly export | RED / UNTESTED | Three Sessions/week descriptive; 100-Session path untested; published retained PASS records lack positive SFT control under revised screening |
