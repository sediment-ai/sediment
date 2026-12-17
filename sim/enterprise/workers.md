# API worker qualification, 17 December 2026

**Two workers with 3 pooled connections and 2 overflow each are the
smallest tested configuration that passed repeated 174/s screens.**
Use this as an **opt-in staging** candidate only. Keep the single-process
5+5 default and managed `sediment server` pin to one worker until the
sustained 87/s × 900 s and 174/s × 300 s gates below pass. Neither
sustained gate ran. These results do not establish an engineer count.
Retain PostgreSQL TEXT and native TOAST and leave #526 deferred.

For multi-worker deployments that refresh mirrors, sticky-route forge
webhooks so one process owns each repository, or keep a single worker
while mirrors are enabled. Push coalescing stays process-local.

## Five-minute comparison

[Two workers at 87/s for 300 seconds](workers/five.json) passed once on
`c197b86`. The fixture digest matches [the single-worker repeat](assessment.md#five-minute-mixed-rerun)
that dropped 23 calls. All 26,100 new receipts arrived in-window and
reconciled without drops, refusals or duplicates. Scheduled p95 was
22.8 ms and p99 was 30.5 ms. The queue peaked at two and sampled outstanding
work ranged from zero to one, with no final backlog or drain. Workers
handled 6,909 and 19,191 requests, with five sampled connections at peak.
Across 488 read cycles and 55 exports, 558, 585, 3,360 and 1,017 new
calls overlapped point, Session, report and export work respectively.
DPO and SFT each produced one matching row per export after reopening.
Host load varied and the distribution was uneven. Repeat before relying
on this result.

## Measured results

Rows one/two alternate one worker at 5+5 and two at 3+2 for five seconds
at 174/s. The control offers 87/s for ten seconds. Rows m1/m2/m4 offer
174/s for five seconds at 6+6, 3+3 and 2+1 per worker. The suffix is the
repeat. A and B include periods of concurrent verification on this shared
host. C and D are additional sweeps during and after the test suite. Preserve the failed two-worker B run
when sizing for contention. There was no CPU isolation.

The steady and peak rows are ten-second mixed runs at 87/s and 174/s
with two workers at 3+2. The remaining controls use that same configuration.
The table reports per-PID response starts, **sampled** peak request
connections (a lower bound from twenty `pg_stat_activity` windows; short
spikes may be missed), new receipts/s before the deadline, unique calls
after reconciliation, driver drops, scheduled ack latency, outstanding
work at the deadline, and direct drain. Newer runs also record exact
in-process checkout peaks. Response share can be uneven across PIDs;
qualification requires participation, not balance. Drops have no latency
sample.

| Run | Responses by worker | Peak DB | New/s | Verified | Drops | p95 / p99 ms | Pending | Drain ms | Direct |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| [control](workers/control.json) | 870 | 5 | 86.9 | 870 | 0 | 42.2 / 66.5 | 1 | 5.2 | Pass |
| [onea](workers/onea.json) | 673 | 8 | 121.2 | 673 | 197 | 702.3 / 770.5 | 67 | 450.0 | Fail |
| [twoa](workers/twoa.json) | 491/379 | 6 | 173.8 | 870 | 0 | 44.6 / 70.6 | 1 | 23.4 | Pass |
| [oneb](workers/oneb.json) | 675 | 8 | 120.6 | 675 | 195 | 666.0 / 709.4 | 72 | 461.7 | Fail |
| [twob](workers/twob.json) | 403/467 | 6 | 173.6 | 870 | 0 | 46.2 / 70.2 | 2 | 9.0 | Pass |
| [m1a](workers/m1a.json) | 662 | 8 | 118.6 | 662 | 208 | 697.9 / 721.1 | 69 | 489.5 | Fail |
| [m2a](workers/m2a.json) | 460/410 | 7 | 173.6 | 870 | 0 | 89.0 / 107.5 | 2 | 13.0 | Pass |
| [m4a](workers/m4a.json) | 228/153/172/317 | 8 | 173.6 | 870 | 0 | 31.9 / 47.6 | 2 | 28.4 | Pass |
| [m1b](workers/m1b.json) | 554 | 8 | 97.2 | 554 | 316 | 1326.2 / 1416.8 | 68 | 507.3 | Fail |
| [m2b](workers/m2b.json) | 379/379 | 8 | 149.0 | 758 | 112 | 1025.4 / 1062.2 | 13 | 89.2 | Fail |
| [m4b](workers/m4b.json) | 122/292/260/196 | 9 | 173.2 | 870 | 0 | 40.2 / 53.3 | 4 | 37.3 | Pass |
| [m1c](workers/m1c.json) | 686 | 8 | 123.6 | 686 | 184 | 676.8 / 730.1 | 68 | 417.4 | Fail |
| [m2c](workers/m2c.json) | 477/393 | 6 | 173.6 | 870 | 0 | 40.6 / 62.0 | 2 | 9.6 | Pass |
| [m4c](workers/m4c.json) | 338/270/70/192 | 8 | 173.6 | 870 | 0 | 26.5 / 36.2 | 2 | 9.7 | Pass |
| [m1d](workers/m1d.json) | 688 | 8 | 124.0 | 688 | 182 | 664.1 / 716.7 | 68 | 407.5 | Fail |
| [m2d](workers/m2d.json) | 359/511 | 6 | 173.8 | 870 | 0 | 39.0 / 58.5 | 1 | 13.0 | Pass |
| [m4d](workers/m4d.json) | 112/332/52/374 | 8 | 173.8 | 870 | 0 | 25.3 / 32.1 | 1 | 11.1 | Pass |
| [steadya](workers/steadya.json) | 276/594 | 5 | 86.9 | 870 | 0 | 27.8 / 39.0 | 1 | 4.5 | Pass |
| [peaka](workers/peaka.json) | 837/903 | 8 | 172.6 | 1740 | 0 | 85.3 / 113.5 | 14 | 55.1 | Pass |
| [steadyb](workers/steadyb.json) | 319/551 | 4 | 86.9 | 870 | 0 | 25.5 / 36.4 | 1 | 3.4 | Pass |
| [peakb](workers/peakb.json) | 900/840 | 6 | 173.9 | 1740 | 0 | 45.8 / 69.3 | 1 | 15.5 | Pass |
| [kill](workers/kill.json) | 173/17/211 | 3 | 39.9 | 400 | 0 | 28.4 / 36.5 | 0 | 0.0 | Fail |
| [mixedkill](workers/mixedkill.json) | 217/70/114 | 2 | 39.9 | 400 | 0 | 26.0 / 33.4 | 0 | 0.0 | Fail |
| [retry](workers/retry.json) | 233/247 | 6 | 40.0 | 240 | 0 | 30.9 / 47.4 | 0 | 0.0 | Pass |
| [large](workers/large.json) | 172/128 | 8 | 29.6 | 300 | 0 | 665.0 / 752.8 | 4 | 41.9 | Fail |
| [burst](workers/burst.json) | 141/150 | 8 | 207.0 | 272 | 676 | 397.6 / 411.3 | 72 | 302.6 | Fail |

At 174/s mixed, all 1,740 scheduled calls in each run were dispatched,
acknowledged and verified. The two runs ended with 14 and 1 outstanding,
including 6 and 0 waiting. The queues repeatedly cleared. Each run
completed two exports. Counts of new calls overlapping point, Session,
report and export were 74/75/300/99 and 48/53/255/81. At 87/s mixed they
were 25/30/136/45 and 22/22/120/37. No control had a service refusal.

In the matched ten-connection runs, API process-tree CPU increased by
about 5.95 seconds in each one-worker window and 6.90 and 7.07 seconds
with two. Checkout p95 fell from 25–28 ms to 1.3–4.1 ms across the two
workers. This includes connection setup and process scheduling. The data
do not isolate a function or demonstrate database exhaustion. Profile the
large-body path next if 30/s for that traffic is required. Separate sender,
request parsing, redaction, pool acquisition and SQL time before changing
storage. For the standard mix, prioritize the long runs on a dedicated
host before deeper profiling.

## Recovery, duplicates and overload

In both ten-second termination runs, the probe armed at three seconds.
The next worker to start a successful gateway response was killed before
it sent headers. Uvicorn replaced it. Each run scheduled and dispatched
400 calls. Exactly 399 were acknowledged directly, one had a transport
failure and none were refused. The missing response corresponded to one
already committed Fact in each run. Each installed sender replayed one
durable pending request, received one duplicate and finished with zero
pending or blocked items. All 400 redacted Facts, aliases and owners
matched. The direct workload remains a failure. Recovery passed. The
401 response starts in each row include the lost response and replay.
Replay took 15.7 ms in capture and 14.6 ms with reads, after about seven
seconds in the buffer. The new worker served 211 and 217 requests
respectively.

Anonymous ingest was rejected at startup. After the fault an ingest-only
token could not read operator Facts. The mixed fault run reopened both
exports successfully with unchanged row digests. The exporter ran outside
the worker process. Killing an exporter mid-publication was outside this
experiment. The retry control dispatched 240 overlapping pairs of keyed
submissions. Each pair produced one stored receipt and one duplicate.

At 30/s over ten seconds, mean request size was 368,989 bytes. All 300
stored, but latency and in-window throughput failed. The one-second burst
scheduled 870 new calls and 97 paired attempts. The driver dropped 676
attempts before dispatch. Of 291 dispatched, 272 stored and 19 were
duplicates. At the deadline 72 remained outstanding. There were no service
refusals, durable pending deliveries or later replay in either overload
case. The burst is diagnostic only.

## Method

See [deployment and rollback](../../docs/operate/deploy.md#opt-in-to-multiple-api-processes)
and the [original workload](../enterprise.md). The [records](workers) include
the Git revision, arguments, digest, deadlines, resource samples and ledger.
The host was a shared M4 Pro with 12 logical CPUs, 24 GiB RAM, macOS 26
(Darwin 25.5), Python 3.12 and PostgreSQL 17.12. Each execution provisioned
a fresh private cluster, migrated it, started Uvicorn with runtime credentials
and sent synthetic authenticated HTTP using the installed sender. The
six lanes advance unevenly. The 870-call fixture digest was
`c4dcb5589e0a8b8e579d296a9e98afe9a743f6075d8e544252c499e7ddf5549e`.

The simulation wraps the production app in each child. It counts successful
gateway response starts after setup, including replay. Checkout time includes
queueing, pre-ping and connection creation, including startup. Each PID has
a cumulative CPU sample and a peak RSS sample. Parent and helper costs are
in the process tree. CPU for a killed PID ends at its last sample.
PostgreSQL counts come from the runtime role, tagged by PID, at twenty
window boundaries plus idle, before and after samples. Those sampled peaks
are lower bounds; short spikes may be missed. Each child also records an
exact in-process checkout peak across both engines. The observer uses a
separate connection. The controls pool handles setup, snapshots, fixed
reads, reports and exports. Those controls still run directly against the
store, so published screens leave the API query/mirror pool mostly idle,
but `check_workers` budgets the full dual-engine ceiling
(`workers × 2 × (pool + overflow)`) so a true dual-engine run does not
falsely fail. The capture caps of ten and twelve imply full API ceilings
of twenty and twenty-four.

A direct pass requires the [existing checks](../enterprise.md), including
99% in-window throughput, full reconciliation, zero drops or refusals,
scheduled p95 below 250 ms and p99 below one second, drain under one second,
and participation by every worker. Mixed runs also require point, Session,
report and export overlap and at least one empty waiting queue in the last
five samples. Inspect the backlog series as well. A short screen cannot
establish long-term stability. An export must reopen with identical DPO
and SFT hashes. The ten-call selection requires one row of each.

## Reproduce

Run on an isolated host with PostgreSQL 17 tools on PATH and a fresh output
directory. Keep the watchdog and free-space reserve enabled. Run each pair
serially. Use a new name for each repeat.

```bash
mkdir worker-results
screen() {
  name=$1
  shift
  uv run python -m sim.enterprise --writers 8 --sessions 6 --seed 539 "$@" \
    --output "worker-results/$name.plan.json" &&
  uv run python -m sim.enterprise --writers 8 --sessions 6 --seed 539 "$@" \
    --execute --output "worker-results/$name.json"
}
capture() {
  name=$1
  shift
  screen "$name" --mode capture --rate 174 --duration 5 --disk-gib 5 "$@"
}
two() {
  name=$1
  shift
  screen "$name" --workers 2 --pool-size 3 --overflow 2 --disk-gib 5 "$@"
}
screen five --mode mixed --rate 87 --duration 300 --workers 2 --pool-size 3 --overflow 2 --disk-gib 13 --setup 900
screen control --rate 87 --duration 10 --disk-gib 5
for i in a b; do
  capture one$i
  capture two$i --workers 2 --pool-size 3 --overflow 2
done
for i in a b c d; do
  capture m1$i --pool-size 6 --overflow 6
  capture m2$i --workers 2 --pool-size 3 --overflow 3
  capture m4$i --workers 4 --pool-size 2 --overflow 1
done
for i in a b; do
  two steady$i --mode mixed --rate 87 --duration 10
  two peak$i --mode mixed --rate 174 --duration 10
done
two mixedkill --mode mixed --kill-worker --rate 40 --duration 10
two kill --kill-worker --rate 40 --duration 10
two retry --rate 40 --duration 6 --retry 1
two large --rate 30 --size 20480 --duration 10
two burst --rate 870 --duration 1 --retry 0.1
```

## Sustained gates remain unqualified

The [87/s × 900 s plan](workers/87.plan.json) needs 37,744,771,072 bytes. The [174/s × 300 s plan](workers/174.plan.json) needs 25,343,721,472 bytes. Both exceed the available 13–16 GiB
before the additional 2 GiB reserve. Use a host with at least 42 GiB free
on the temporary volume and 5 GiB available memory. Run the following
with the function above. Compare both repeats before making a deployment
decision.

```bash
for i in a b; do
  screen sustained$i --mode mixed --rate 87 --duration 900 --workers 2 \
    --pool-size 3 --overflow 2 --disk-gib 40 --memory-gib 4 --setup 1800
  screen sustained-peak$i --mode mixed --rate 174 --duration 300 --workers 2 \
    --pool-size 3 --overflow 2 --disk-gib 26 --memory-gib 4 --setup 1800
done
```
