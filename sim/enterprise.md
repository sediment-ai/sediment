# Concurrent PostgreSQL qualification

This is an opt-in extension of the [capacity fixture](capacity.md) and
[reliability runner](reliability.md). See the [measurements](enterprise/results)
and [assessment](enterprise/assessment.md). See the [multi-worker qualification](enterprise/workers.md) for the API pool settings and revised instrumentation.

## Run on an isolated host

Use Python 3.12, uv, Git, an unprivileged account and PostgreSQL 17 server
and client binaries. Put the matching pg_config and clients first on PATH.
Use an idle host with private local scratch under /tmp. All disk and RSS
arguments are GiB. No existing URL or server is required. Each process
owns a new authenticated cluster, role set, Git mirror, API and spool.
Use new paths for output. Keep stderr local. Plans do no database work.

```sh
uv sync --locked
uv run pytest -q sim/tests/test_enterprise.py
uv run python -m sim.enterprise
uv run python -m sim.enterprise --execute --output smoke.json
uv run python -m sim.enterprise --mode mixed --duration 300 --rate 87 --writers 8 --disk-gib 13 --setup 900
uv run python -m sim.enterprise --mode mixed --weeks 24 --weekly 100 --turns 100 --rate 87 --duration 300 --setup 86400 --disk-gib 512 --memory-gib 16
```

Review each plan and available resources before adding `--execute --output FILE`.
If the planned disk or memory exceeds the budget, execution refuses. Adjust
duration, budget or host explicitly. The watchdog samples the owned process
tree and scratch every second and keeps 2 GiB disk free. Reserve at least
1 GiB additional available memory. The timeout is duration plus setup plus
180 seconds, including verification. These are sampled limits. Allow for
other host users and short allocation spikes.

For the sweep, choose one rate and writer count per invocation. Only the
capture lane is open loop. The following commands show the parameter sets
for the measured screens. Output paths are omitted for brevity.

```sh
for rate in 1 5 10 20 40 60 87 100 150 200; do
  uv run python -m sim.enterprise --rate "$rate" --writers 8 --duration 5 --disk-gib 5 --execute --output "rate$rate.json"
done
for writers in 1 2 4 16 32 64; do
  uv run python -m sim.enterprise --rate 87 --duration 5 --writers "$writers" --inflight 64 --disk-gib 5 --execute --output "w$writers.json"
done
for mode in capture reads mixed; do
  uv run python -m sim.enterprise --mode "$mode" --rate 87 --writers 8 --duration 10 --disk-gib 5 --execute --output "compare$mode.json"
done
uv run python -m sim.enterprise --mode transport --rate 870 --duration 1 --writers 16 --disk-gib 5 --execute --output transport.json
uv run python -m sim.enterprise --rate 870 --duration 1 --writers 16 --retry 0.1 --recovery --disk-gib 5 --execute --output burst.json
uv run python -m sim.enterprise --mode mixed --weeks 4 --weekly 5 --turns 100 --rate 20 --duration 10 --disk-gib 6 --setup 600 --execute --output weekly.json
uv run python -m sim.reliability --profile smoke --output recovery.json
```

For the minute repeats use the comparison loop with duration 60,
setup 600 and modes capture and mixed. For the finer sweep run rates
120 and 130 twice each with the five-second settings. For a single
lane use `--sessions 1`. Run 2× and 5× using 174/s for five seconds
and 435/s for two seconds with 16 writers and no extra retries.

Use `--held` for the repeatable-read control, `--metadata 50001` for
unrelated empty calls and `--size 512` or `--size 20480` for content
sensitivity. See `--help` and each result's manifest for exact settings.
The [original 300-call fixture](capacity.md) has different Session lengths.
Use `--mode driver` for preparation only and `--mode transport` for the
installed sender against a local stub. Neither persists timed requests.
Use `--recovery` to crash and restart the owned cluster after drain, retry
one acknowledged request, recheck the ledger and dump and restore a
quiescent database. The separate reliability suite covers in-flight
failure, durable enqueue, expiry and a moving snapshot cutoff.

## Five-minute isolated repeats

Run sequentially with fresh output files. Check preflight without
`--execute` first. The sender, reader, Uvicorn and PostgreSQL run in
separate processes on one host. The sender opens the prepared spool
read-only and signals readiness before the shared monotonic start.
`--isolated` adds 256 MiB and 1 KiB per attempt to the memory plan for
the interpreter and transfer of event data. The watchdog covers the
whole tree. The interruption probe uses in-process replay state and
cannot use this option.

```sh
for mode in mixed transport capture; do
  for seed in 539 540 541; do
    uv run python -m sim.enterprise --isolated --mode "$mode" --duration 300 \
      --rate 86 --seed "$seed" --writers 8 --disk-gib 13 --setup 900 \
      --execute --output "$mode-86-$seed.json"
    if [ "$mode" != mixed ]; then break; fi
  done
done
uv run python -m sim.enterprise.repeats transport-86-539.json mixed-86-*.json
```

The series check requires at least three passing mixed trials with
distinct seeds and request digests, matching settings and revision,
and a five-minute stub run matching one digest. All scheduled calls
must succeed without retries. The stub must finish at least 99% within
the window and drain in under one second. Its storage verdict stays
INCONCLUSIVE. To screen for accumulating work, compare ten 15-second
samples per half. Require median pending in the second half within one
call above the first half or lower, median waiting zero in the second
half and no waiting at the deadline. Inspect peaks and RSS separately.
These samples can miss stalls between boundaries.

`scheduler_lag_ms` measures from due time to scheduler wakeup for every
arrival, including drops. `lag_ms` runs through dispatch for admitted
work. `response_ms` includes spool access, request preparation, local
HTTP and response handling. Compare the stub to the same seed through
the API and then add mixed reads. Subtracting percentiles cannot
identify the cost of a particular stage.

## What is measured

The CLI uses a single production Uvicorn process with lifespan, restricted
runtime role and bearer authentication. It rejects an anonymous probe.
The first ten gateway calls warm the process. Two keyless controls and
training evidence come from the reliability ledger. One control is hidden.
Setup generates synthetic LiteLLM histories on disk. Inputs include
structured read, edit and shell tools, repetitive and high-entropy data,
three Session header conventions, failures, retries, rewinds and compaction.
The sender prepares and sends those bytes inside the timer. This omits
provider callback construction, WAN, proxy, TLS and durable sender staging.

Each arrival picks a lane as floor(sessions × U^1.6) for uniform U. The
lane preserves a growing history until a uniformly sampled length between
half the turn cap and that cap. Empty lanes start fresh Sessions. Owners
rotate by the daily grouping parameter. Six lanes, 50 turns maximum,
2,048 nominal tool bytes and seed 539 are defaults. Multiple lanes may
share an owner. This is skewed interleaving with idle gaps. It does not
simulate 5,000 active users or a measured customer traffic distribution.
The count of distinct generated Sessions includes dropped work.

Version 2 records distinct generated owners separately from the configured
owner namespace. It seeds retries independently of lane selection. Version 1
used the same random seed for both. Keep those burst results separate.

The monotonic schedule is i/rate. Retry probability adds a simultaneous
copy with the same key. Either can win. A bounded queue rejects excess
arrivals explicitly. Worker count is capped by inflight. Each event keeps
the intended time, dispatch, completion, retry flag, index and disposition
in memory until aggregation. The CLI caps new calls at 500,000 and copies
at one per call. Prompts stay on private disk, with one growing history
per active lane during setup. Only aggregates survive cleanup.

Rates count operations before the scheduled window ends. Outcomes include
drain. The new rate counts stored receipts received by the deadline. The
ledger separately verifies actual persistence after drain. Lag includes
scheduler and queue delay. Response time includes local read, preparation
and HTTP. Acknowledgment latency starts at the intended arrival and
excludes failures, drops and cancellations. `ack_ms` covers every
acknowledgment including drain; `window_ack_ms` covers only receipts that
finish inside the scheduled window and is the screening latency set.
Screening also requires `ack_ms.maximum` below 1 s so a small post-window
catastrophe cannot pass while in-window percentiles stay flat. The sender
groups timeouts with other transport failures. Backlog samples reconstruct
admitted outstanding requests, including late dispatch. Peak queue counts
submitted tasks waiting for a worker. Percentiles use nearest rank.
Cancelled queued dispatch records an explicit `cancelled` outcome.

One independent reader runs the fixed control sequence, then waits 500 ms
by default. It measures point, summary, Session, inventory, dossier,
context source and scoped model report via the production libraries and
an independent administrative pool in the driver process. Mixed adds
online DPO and SFT projection, bundle publication, offline reopening and
reprojection on the first cycle and after at least five seconds since
the preceding export finished. **These are DB-direct background reads**:
they use in-process FactStore and export libraries against the private
cluster. They bypass the API worker, HTTP admission and retrieval grants.
Capture-versus-mixed latency deltas therefore measure PostgreSQL and
driver-side interference, not API-path retrieval load. An API-path read
lane remains an open gap. Overlap counts stored requests whose
dispatch-to-response interval intersects the operation inside the
scheduled window. Version 2 runs the reader on the main thread so an
interrupt reaches a live export and cancels pending dispatch. A cycle can
finish after the deadline. The original keyless point visibility check
runs after the window. During setup the reader also quarantines a
selected call, verifies exact restricted report and bundle membership,
releases it and verifies the complete selection. Mixed setup always
records a positive seed-cohort SFT control before weekly CI is attached.
Weekly scoped exports may still yield zero SFT rows; screening requires
the separate positive control. These are separate from timed comparisons
at a fixed revision.

The weekly fixture uses direct historical inserts. The seed Session starts
at the inclusive lower bound and extends to the declared turn count.
Other lanes start at seven-day offsets. One real Git repository, Push,
commit link and proposal pair anchor the selection. Additional Sessions
have synthetic Decision and edit evidence. Two CI attempts share the
commit. Current writes precede the selected week by one day in Fact time.
The final week is compared by exact IDs online and offline. The ordinary
mixed control selects only ten calls. Training digests are within-run
controls. Git identities can vary across runs.

## Interpretation

A screening PASS requires all new keys, no drops, cancellations or
unacknowledged attempts, exact stored content, in-window acknowledgment
p95 below 250 ms and p99 below 1 s (`window_ack_ms`, falling back to
`ack_ms` on older records), full-run `ack_ms.maximum` below 1 s, and drain
below 1 s. Version 2 also requires at least 99% of scheduled attempts
to complete and 99% of offered new calls to return stored receipts
inside the declared window. This screening tolerance allows a small
boundary effect. It cannot prove queue stability. The maximum bound
closes the case where a ≤1% post-window tail never moves nearest-rank
p95/p99. Reads require report overlap, point p95 below 250 ms and
summary p95 below 100 ms. Mixed also requires export overlap, exact
online and reopened training digests, one DPO row, a positive SFT
control, and for weekly scope zero SFT rows in the selected cohort.
The ten-call seed yields one DPO and one SFT row. The weekly fixture
yields one DPO and zero SFT rows with its two CI attempts; screening
still requires the seed SFT control measured before those attempts.
Inspect status even when the process exits normally. FAIL includes
missed latency or throughput criteria. A failed invariant raises. Driver
controls and resource-aborted runs are INCONCLUSIVE. Plans are UNTESTED.
Treat fewer than 1,000 samples as weak p99 evidence. For sustained claims
additionally require a flat backlog, steady memory and independent
repeats. Investigate mixed p95 changes above 20%. These are investigation
targets.

Version 2 schedules 19 intermediate resource samples at fixed offsets
and records the actual finish time of the deadline sample in
`window_end_s`. Snapshots combine multiple queries and process reads.
They are approximate. `after` also includes drain, unfinished read work,
any replay and a 1.1 s statistics wait. The original measurements also
include driver summary computation there. Use monotonic receipt events
for window throughput. Use post-drain WAL and physical deltas for
per-call planning. The physical delta covers public tables, indexes and TOAST. WAL is insert
LSN distance and includes background work. Cumulative PostgreSQL statistics
can lag. CPU seconds cover sampled live processes and miss exited backends.
Summed RSS can count shared pages repeatedly. Driver CPU includes the
reader unless isolated. In isolated runs the coordinator includes the
reader, sampling and any stub server. ClientRead is an idle backend wait. Sampled connections and locks
cannot establish pool checkout delay. Working bytes sample projection
files while live. They are a lower bound on temporary peak space.

## Additional controls

```sh
uv run python -m sim.enterprise --interrupt --rate 40 --duration 10 --writers 8 --execute --output outage.json
uv run python -m sim.enterprise --rate 87 --writers 8 --duration 10 --recovery --disk-gib 5 --execute --output archive.json
uv run python -m sim.enterprise --weeks 24 --weekly 3 --turns 100 --mode mixed --duration 10 --rate 20 --disk-gib 12 --setup 1200
```

The interruption probe stops its own private postmaster one third of the
way through the window. It reserves the offline port for half a second,
restarts and verifies the seed. Scheduled writes continue. The driver
explicitly enqueues uncertain HTTP attempts for later replay. This leaves
a gap before enqueue if the driver itself dies. It is a test of the
installed replay helper, not a transparent retry guarantee. After arrivals
stop it reads the uncertain keys before replay and checks the resulting
local stored or duplicate receipts and cleared bodies against that boundary.
A direct availability FAIL is expected even if every intent ultimately
reconciles. PostgreSQL CPU totals reset across this restart.

## Planning allowances

For one nominal call use the greater of the operator estimate (100,000
bytes by default) and 16 KiB plus nominal tool size times turn cap.
Version 2 adds the following disk allowances.

- A 512 MiB base and four nominal copies per new call, or six during
  recovery for the archive and second population.
- The larger of the historical capacity plan and four copies per retained
  call, plus 8 KiB per unrelated metadata call. Metadata is counted once.
- In mixed mode two copies of the selected week for working and published
  files, each at twice nominal call size. This supplements the historical
  estimate, which models staging for only one Session. It deliberately
  leaves overlap with other allowances.

After spooling, the runner checks both host free space and the remaining
scratch budget using the observed body total for future copies. The
memory plan includes one GiB base, the retained estimate, active
histories and workers, estimated schedule entries including retries,
and the maximum number of read cycles at the requested delay. These
are planning margins. The one-second monitor can miss transient peaks.

## Review controls

The `review-*.json` records use version 2. Reproduce the short checks
with these arguments and a fresh output path for each.

```sh
uv run python -m sim.enterprise --mode mixed --duration 6 --rate 40 --writers 8 --execute
uv run python -m sim.enterprise --mode mixed --duration 4 --weeks 2 --weekly 2 --turns 10 --rate 20 --execute
uv run python -m sim.enterprise --duration 3 --rate 20 --recovery --execute
uv run python -m sim.enterprise --duration 6 --rate 20 --interrupt --execute
uv run python -m sim.enterprise --duration 2 --rate 300 --writers 1 --queue 4 --retry 0.2 --execute
```
