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

## Disposable AWS rehearsal

Offline draft for #543. Integrated #540 at `c7e2e69` and #542 at
`23cd1acc14d6d04a9469288c81a3d99214e59889`. No AWS measurement, RDS
qualification or engineer ceiling follows from this rehearsal.

The publication sender runs in a separate interpreter from the reader on
the generator host. The sender records scheduler wake delay for every
attempt in SQLite. It passes a digest and concurrency peaks back to the
reader, which verifies the committed ledger. Review both process samples,
in-window and drained latency, worker shares and dual-engine checkout
peaks. The sum of worker peaks can exceed simultaneous use. Nonweekly
SFT controls and exports use the same Quarantine revision.

### Offline commands

Use a fresh mode-0700 directory outside the checkout for PRIVATE. Keep raw
reports, state, plans, credentials, events and approvals private and encrypted.
The provider-free Terraform root previews the same [resource graph](enterprise/aws/workload.json)
the controller submits. CloudFormation owns resource state and deletion
even after losing the client. Never apply a workload directly.

```sh
uv sync --locked
uv run python -m sim.enterprise.aws.control demo
uv run python -m sim.enterprise.aws.bootstrap >/dev/null
uv run pytest -q sim/tests/test_enterprise{,_aws,_day}.py
(cd sim/enterprise/aws && terraform fmt -check && terraform validate && terraform test)
(cd sim/enterprise/aws && terraform plan -refresh=false -var profile=campaign -var scratch=128)
uv run python -m sim.enterprise --mode mixed --workers 2 --pool-size 3 --overflow 2 --rate 20 --duration 5 --execute --output "$PRIVATE/local.json"
uv run python -m sim.enterprise.aws.report <"$PRIVATE/local.json" >"$PRIVATE/aggregate.json"
shasum -a 256 "$PRIVATE/aggregate.json"
```

Only the local smoke needs PostgreSQL 17 binaries. The filter works offline.
Compare scheduled, dispatched and verified counts, latency denominators,
outcomes, backlog, worker rows, training and reopened counts. Preserve failed
verdicts. Null or missing samples mean unavailable. Review aggregates before
sharing. Pair each with revision, repeat number, checksum, machine sizes,
price sheet, actual costs and cleanup counts. Never share stderr or raw JSON.

### Cost worksheet for #544

On 2026-12-17 London on-demand references listed
[m7i.2xlarge](https://cloud-credits.org/prices/ec2/m7i-2xlarge/eu-west-2)
at $0.4662/h and [c7i.xlarge](https://cloud-credits.org/prices/ec2/c7i-xlarge/eu-west-2)
at $0.2121/h. Recheck [London PostgreSQL](https://cloudprice.net/aws/rds?region=eu-west-2)
and all regional provider rates before approval. These [planning floors](enterprise/aws/guard.py)
are estimates. Charge both profiles at the larger envelope.

| Exposure per started hour | US cents |
|---|---:|
| Single-AZ db.m7g.xlarge, API, generator | 70 + 55 + 30 |
| Up to 512 GiB RDS, 544 GiB EBS, baseline gp3 I/O | 38 + 5 |
| Two endpoints, transfer, logs | 8 + 10 + 5 |
| Snapshots, overlapping restore | 12 + 100 |
| Watchdog, alerts, ledger and secrets | 7 |

**The full matrix is infeasible.** The demo emits JSON in cents. Each
slot costs $1 plus $3.40 per started hour including 15 minutes for normal
deletion. Separate emergency cleanup reserves at least $10. These are
fixed planning assumptions, not actual prices or a forecast of measured
usage. The earlier $42 example omitted four sustained trials and other
controls. Do not use it for approval.

| Modeled exposure | USD |
|---|---:|
| $1 overhead and two 45-minute setup/smoke slots | 9.80 |
| Eight 60-minute mixed slots, 2/4 workers × 87/174 per second × two repeats | 62.40 |
| Three matched controls, worker loss, large content and burst | 46.80 |
| Retention and restore, four hours each | 36.00 |
| Eight hours at 2.5 million calls plus one hour setup and verification | 35.00 |
| One failed one-hour build | 7.80 |
| Emergency cleanup | 10.00 |
| **Total including reserves** | **207.80** |

These are separate fresh stacks. The $20 sustained allocation admits at
most two mixed slots under these assumptions. The third would cost $23.40
cumulatively. An eight-hour day alone costs $28.20 even before setup and
deletion. The [planner](enterprise/aws/matrix.py) shows every slot,
including unsupported controls. Standard admission rejects day execution
and full-matrix approval. A partial result must identify skipped slots.

Use one versioned journal. The standard plan allocates $10 setup/smoke, $20 sustained, $20
day, $20 retention/recovery and $30 contingency including at least $10
cleanup. Leave unused contingency locked. Record external costs including
failed builds, taxes and retained versions in overhead. Reserve before
creation with an exclusive conditional write. Charge failures and retries
at the greater of reservation or actual. Pending deletion blocks the next
run. Reconcile late charges under review before every new reservation.
No automatic refunds or extensions. The minute watchdog projects two minutes
ahead, alerts through SNS at $50/$75/$90 and requests teardown by the
earliest of approved expiry, 12 hours or $90 cumulative, earlier if two hours
of cleanup cost over $10. Billing can lag. Failed IAM calls, excess traffic
or slow deletion can exceed estimates. **There is no hard provider cap.**

### Optional reduced forecast only

Run `uv run --offline python -m sim.enterprise.aws.control reduced` for
the fixture or append `--approved "$P"` to price a fresh campaign with
the private preflight inputs below. Both paths are offline. They simulate
the same sequential reservations, hourly rounding, phase caps and price
expiry as admission. The calculation assumes no gaps or overruns and
settlement at each reservation. Recheck actual costs and quote validity
before each separately reviewed attempt.

| Optional subset at fixture floors | USD |
|---|---:|
| $1 setup overhead, drill and smoke, 45 minutes each | 9.80 |
| Two workers, one hour each for 87/s × 900 s and 174/s × 300 s | 15.60 |
| One four-hour retention selection, without restore | 18.00 |
| **Five attempts including routine cleanup** | **43.40** |
| Contingency allowance for one failed one-hour attempt | 7.80 |
| Emergency cleanup reserve | 10.00 |
| **Total including reserves** | **61.20** |

The allowance is headroom against the overall cap. A failed attempt still
uses its original phase allocation even if billed zero. For example, if
the first sustained attempt fails, only $12.20 remains in that phase.
One more $7.80 attempt fits. A third would exceed $20. Skip the displaced
trial. Do not move a charge to contingency or assume retry authorization.
This sensitivity analysis changes neither #544 nor the blocked $207.80
matrix. It cannot establish repeatability, four-worker behavior, recovery
or a full day. No reduced launch mode exists.

### Publication campaign

**Fits the fixture budget. Live feasibility remains unverified.** This
opt-in allocation replaces the standard allocation in the same journal.
Choose once before initialization. A second campaign, reset or strategy
switch cannot fund missing trials. Defer the large retained pilot, restore
experiment and exhaustive comparisons. Never combine independent trials
into a day. Do not infer production capacity from synthetic users.

```sh
uv run --offline python -m sim.enterprise.aws.control publication
uv run --offline python -m sim.enterprise.day
uv run --offline python -m sim.enterprise.day --cohort scaled --execute --output "$PRIVATE/scaled.json" 2>"$PRIVATE/scaled.log"
uv run --offline python -m sim.enterprise.aws.report <"$PRIVATE/scaled.json" >"$PRIVATE/scaled-aggregate.json"
```

Append `--approved "$P"` to the first command to check dated private quotes
offline before the first reservation. Inspect `fits` and `blockers`.
The second command enumerates the schedule without waiting or sending.
Only scaled execution uses a local cluster. It exercises four engineers,
two Sessions each and 50 calls each over ten seconds, plus one duplicate.
The generic 500,000-call limit stays in force.

| Phase and exposure | Limit USD | Fixture USD |
|---|---:|---:|
| Setup $1, 2,700 s client loss and 3,600 s authenticated smoke | 15 | 13.20 |
| Mixed qualification, 3,600 s including 900 s at 87 new calls/s | 10 | 7.80 |
| Day, 42,300 s plus 900 s cleanup, 12 charged hours | 45 | 41.80 |
| Recovery and evidence allowance, one hour plus cleanup | 10 | 7.80 |
| Failure allowance, one hour plus cleanup | 10 | 7.80 |
| Emergency cleanup | 10 | 10.00 |
| **Total** | **100** | **88.40** |

The four launchable slots and overhead cost $62.80. The other $25.60
stays reserved. Leave $11.60 unused. Only the drill comes first.
A failure still charges its original phase and blocks progression.
For example a failed $7.80 qualification plus a replacement would exceed
the $10 sustained allocation. No automatic retries. At $3.70/h the day
alone costs $45.40 and admission fails. At $2.81 overhead the smoke phase
costs $15.01 and admission fails. At each launch reprice remaining slots
and include every earlier settlement. Require reviewed coverage for
all eleven rates, actual overhead, gaps, taxes, billing delays, one-AZ
traffic, evidence retention and incident costs. Stop on any unpriced item.
The $90 stop and two independent schedules apply to both allocations.

#### Population and timing

The [stream](enterprise/day.py) uses one monotonic epoch. Arrival i is
due at i × 28,800 / 2,500,000 seconds, every 11.52 ms through
28,799.98848 s. The schedule SHA-256 is
`ba8dc16c1b4a62cd116802a106d84d1020d229f811bc9565bc26fef44ae27614`.
The enumeration checks every turn and owner. The day rotates through 100
active Sessions, with ten distinct Sessions for each of 5,000 engineers.
Each has 50 turns. The same production adapter and redaction control build
the expected Fact. Send the original synthetic request over authenticated
HTTP. Retain PostgreSQL TEXT, TOAST, UNIQUE and all existing Policies.
The payload hash covers length-prefixed new bodies in schedule order.
Resend every thousandth body starting at index zero at its original due
time. Require exactly one store per key, 2,500 duplicates and 2,502,500
attempts. The fixed cadence concentrates all 2,500 retries on 50 of the
5,000 synthetic engineers, 50 retries each. Report this sampling bias
with any results. It limits conclusions about retry fairness and contention.
No replacement for drops. Controls stay outside these counts.

Eight writers share 16 in-flight slots and 64 queue positions. Cap each
body at 512 KiB and each generator process address space at 4 GiB. Require
combined sampled RSS within 4 GiB. Use a 32 MiB
SQLite cache and a 4 GiB main file limit for identities, redacted hashes
and receipts. Disk sorts compute exact quantiles. Keep /tmp on encrypted
EBS with an 8 GiB workspace quota, 2 GiB free reserve and room for
temporary sorts. Reserve 128 MiB per API worker log and space for the
bounded checkout sample sort. Confirm these limits on the prepared image.
Use the same two 3+2 workers throughout. Count each worker's receipts
and checkouts. The private generator reads 32 Facts at a time in one
repeatable snapshot after drain. Check redacted content, natural keys,
Session membership, owners, aliases, Quarantine and physical row count.
Keep mixed reads every five seconds and training replay every 30 seconds
against the ten-call control week. Both clocks start at the measurement
epoch. Require 5,760 read batches and 960 exports for the day, 180 and
30 for qualification. Each batch must finish within its assigned period
and before the window closes. Skip expired slots without catching up.
Record scheduled, attempted, completed and missed counts separately.
Any missed cycle fails the screen. Require the overlap checks below,
in-window p95 below 250 ms and full-run maximum below one second.

The 78,300-call qualification uses 783 engineers × two Sessions × 50
turns and 79 duplicates. Use its observed growth and verification time
in the [admission model](enterprise/aws/publication.py). For a sizing
example, one scaled local run added 14,458,880 database bytes and
14,803,112 WAL bytes for 400 calls and sent 26,527,324 body bytes.
Linear extrapolation gives about 84 GiB database, 86 GiB generated WAL
and 154 GiB of bodies. These figures exclude protocol overhead.
Require 1.5 × (larger of database and relation growth + all generated WAL)
within 384 GiB of 512 GiB gp3, leaving 128 GiB for temporary work,
baseline and uncertainty. Cap request bodies in aggregate at 200 GiB.
Sample database size and WAL during the run. Check actual free storage,
I/O, CPU, connection headroom, SSH lifetime and capacity independently.
The generator has 512 GiB EBS and the API 32 GiB. Never spool all bodies.

The generator must start with over 39,720 s left. Allow under 2,580 s
for infrastructure and bootstrap, 28,800 s for load, 10,500 s for
verification, 300 s for controls and transfer and 120 s for early stop.
Require 1.5 × measured qualification verification seconds × 2,500,000 /
78,300 ≤ 10,500 s, about 219 s maximum at qualification. Scaling can be
nonlinear. A capacity review remains mandatory. Timeout, interruption,
incomplete receipts or unverifiable results invalidate the trial.

### Independent approval boundary

Stop here pending independent review of IAM, pricing, cleanup and workload
fidelity and explicit authorization for the exact account, region, digest,
image, run and spend. All subsequent commands belong to the approved
operator. Use an empty disposable account in eu-west-2 with short-lived
roles. Verify quotas, both zones, default PostgreSQL 17 parameters, private
SSM access and price coverage. Reject unknown costs. The following are
account prerequisites, outside the workload root.

- Use an existing locked machine runner. Pin the controller source,
  dependencies, commands, SSH config and evidence directory independently
  of the submission. Give its dedicated `sed543-runner-$CAMPAIGN` role
  permission to assume only `sed543-controller`. Install controller_trust
  on the latter. Exclude human assumption, interactive access, arbitrary
  job input, untrusted branches, workflow overrides and role passing.
  Require automatic short-lived session refresh for the full run.
  If no such runner exists or its costs are unknown, stop.
- Give the launcher only the rendered launcher policy. Use it as the
  permissions boundary too. The only submission is one conditional write
  of the approved plan digest to a per-run key. The controller checks it
  against the independent reviewer's immutable launch object. The launcher
  gets no controller session, ledger, lease, stack or SSH permissions.
  The journal bucket denies ledger writes outside the controller and
  primary watchdog. Reject additional policies or administrator access.
- Provide a reviewed shared x86_64 image with encrypted /dev/sda1 up to
  32 GiB, current SSM Agent, SSH, curl, Git, PostgreSQL 17 clients and a
  root-owned clean /opt/sediment checkout at the approved revision with
  locked .venv. No baked credentials or .env. Generate unique host keys.
  Pin them through a trusted private channel. Use an unprivileged user
  with private primary group and sudo limited to the exact generator
  provisioning command in [hosts.py](enterprise/aws/hosts.py).
  Before approval, run `cd /opt/sediment` followed by
  `.venv/bin/python -I sim/enterprise/aws/revision.py` as the benchmark
  user on both image copies. Check the exact reviewed SHA and clean tree.
  This is the same check used before secret handoff and in the generator.
  It resets Git trust and adds only the fixed root-owned path in protected
  command configuration. Never enable wildcard safe.directory.
- Prepare root-owned /run/sed543 on tmpfs with verified regional RDS CA
  in ca.pem and empty user-owned probe and result directories. On the
  generator supply ssh_config alias api for the private API address in
  the template, strict host checking, an absolute known-hosts path and a
  dedicated key restricted to loopback 18080 forwarding and the read-only
  worker sampler. Supply separate operator SSH config matching instance
  IDs through the SSM SSH ProxyCommand. Never disable host verification.

### Independent cleanup and IAM review

The primary rule invokes the journal watchdog every minute. A separate
Scheduler target invokes a second Lambda with a separate role, DynamoDB
records and no journal read. The controller registers a lease with account,
campaign, run, random ownership token and absolute deadline. Both scheduled
jobs must attest to an absent target before creation. Both must pin the
returned stack ARN before bootstrap. The controller checks both during load.
Each watchdog verifies role, ARN and ownership tags before deletion.
The secondary uses the dedicated deletion role `sed543-rescue-stack` after
150 seconds without primary pulses, on cancellation or by absolute expiry.
It retries every minute. A primary expiry receipt allows propagation only
until the deadline. Notifications follow cleanup. Alarm delivery alone
cannot establish cleanup.

The recovery worker records inventory counts in DynamoDB after deletion.
It repeats scans until two complete zero inventories at least 60 seconds
apart. A nonzero scan resets the sequence. It never deletes a loose resource
by name. Resolve unknown leftovers with the account owner. The controller
requires the same lease set as the ledger and clean prior audits. A crash
between ledger reservation and lease registration requires manual review.
Preserve both records. Do not clear a reservation to bypass reconciliation.
Regional outages, failures common to both roles, blocked CloudFormation
or loss of both stores can still require manual intervention.

Review [per-run IAM proposals](enterprise/aws/iam.py) and both [watchdog
roles](enterprise/aws/watch.yaml) before preparing the account. Render
policies locally with the command below. Use separate launcher, reviewer,
machine controller, bootstrap and stack roles. Only the reviewer can write
approval objects. Do not grant measurement-only permissions for the drill.
The reviewer must have a separate principal and separate credentials.
The IAM proposals require verification of service-specific resource tags,
trust conditions, secret delegation, session role passing and create/delete
coverage. Validate the two deletion paths independently. Do not relax
conditions to make an unverified plan run. A separately approved bootstrap
administrator owns the control stack and the permissions for retiring
its IAM, schedules, Lambda, alarm and SNS resources. The retirement policy
alone cannot grant those resource permissions.

#### Permission verification before bootstrap

**Deployment remains blocked.** These are offline policy candidates.
Under separate authorization, have an independent administrator validate
the actual provider authorization context for each row, including implicit
dependent actions, tag propagation, role trust and explicit denials. Test
both deletion roles separately. Preserve private authorization traces.
An offline rendering or successful template lint cannot close this gate.

| Resource | Required authorization and negative control |
|---|---|
| Journal and approvals | Conditional controller initialization once, later ETag writes, watchdog updates, reviewer-only approval creation. Deny launcher overwrite and approval substitution. |
| Requests and leases | Conditional launcher digest write until expiry, controller read and lease insert, separate pulse and audit prefixes. Deny duplicate submission and cross-run writes. |
| Workload stack | Controller DescribeStacks, stack resources and events, exact stack CreateStack with campaign/run tags, service PassRole and UTC cutoff. Deny late creation, update and any other stack. |
| Zone parameters and VPC | DescribeAvailabilityZones, DNS attributes, two subnets, service endpoints, group membership, ingress and egress, create-time tags. Check endpoint service discovery and deletion. |
| EC2 instances | RunInstances on the exact AMI, two selected instance types, tagged subnet and group, launch ENI, encrypted gp3 volumes of 32 or Scratch GiB, required IMDSv2, session profile pass. Deny other images, types, sizes and public networking. |
| RDS | Named database, subnet group, default PostgreSQL 17 parameter and option groups, encrypted single-AZ storage, approved class, managed password delegation and service-linked role. Check RDS-mediated secret creation, tagging and deletion. |
| RDS managed password key | Check [RDS password-management permissions](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-secrets-manager.html). Require build-only kms:DescribeKey on the regional account key with alias/aws/secretsmanager. Confirm alias visibility, key availability and the RDS-mediated CreateSecret and TagResource calls. No custom key, decrypt or grant creation permission. |
| SSH and telemetry | Add measurement_only to the machine controller only after the drill. Check session document, tagged hosts, database-bound secret read and SSM channels. |
| Service and rescue cleanup | Confirm ownership before both deletion paths. Test instance termination, endpoint, group, subnet, VPC, database, managed credential and subnet group removal, including partial builds. Rescue must lack creation permissions. |

Install the generated controller, service and rescue documents as the
inline policy named `campaign` on `sed543-controller`, `sed543-stack`
and `sed543-rescue-stack` respectively. Apply the CloudFormation trust
document to both stack roles. Check the effective permissions including
any other grants before signing. The controller reads all three documents
and requires an exact match before reservation. The immutable controller
and pinned template enforce the resource count. IAM bounds types and
sizes separately. IAM alone cannot enforce count or total provider spend.
Treat compromise of the runner or administration plane as a stop condition.

The launch grant includes an explicit IAM time denial at approved_until,
at most 900 seconds from admission. Creation permissions in the stack
role expire 1,800 seconds later. Keep cleanup grants intact. Do not
replace a run's policies before reconciliation. Independent scans start
after the creation cutoff. Settlement waits past the workload deadline.
Recovery keeps checking expired leases until retirement and invalidates
old scans when a late stack appears.

### Offline preflight before bootstrap

Set ACCOUNT, EMAIL, REVIEWER (IAM role ARN), IMAGE and OVERHEAD_CENTS
privately. Include control resources, images, evidence retention, builds
and all other non-slot costs. Use mode 0700 for PRIVATE. Provide a private
prices.json with region, as_of (UTC epoch seconds), reviewed (true only
after independent verification), rates (all eleven integer cent ceilings)
and sources (same keys with dated regional quote references). Prices must
cover the run and routine cleanup within their seven-day validity. Retain
the review evidence. Do not use demo rates as quotes.

```sh
umask 077
CAMPAIGN=$(openssl rand -hex 8)
RUN=$(openssl rand -hex 8)
DIGEST=$(shasum -a 256 sim/enterprise/aws/workload.json | cut -d' ' -f1)
P="$PRIVATE/$RUN.json"
jq -n --arg account "$ACCOUNT" --arg campaign "$CAMPAIGN" --arg Run "$RUN" --arg Image "$IMAGE" --arg digest "$DIGEST" --arg revision "$(git rev-parse HEAD)" --argjson overhead "$OVERHEAD_CENTS" --slurpfile prices "$PRIVATE/prices.json" '{$account,$campaign,$Run,$Image,$digest,$revision,$overhead,prior:0,scope:"drill-only",prices:$prices[0],region:"eu-west-2",PrimaryZone:"eu-west-2a",SecondaryZone:"eu-west-2b",Profile:"smoke",Scratch:32,phase:"smoke",seconds:2700,drill:true,pools:[2,3,2],target:"disposable",approval:("launch-"+$Run),approved_until:((now|floor)+900)}' >"$P"
uv run --offline python -m sim.enterprise.aws.iam "$PRIVATE/policies.json" <"$P"
uv run --offline python -m sim.enterprise.aws.bootstrap >"$PRIVATE/watch.json"
```

Policy rendering creates a new private file. After verifying the actual
permissions and image, have the reviewer include boolean provider_review
and image_review equal to true. Only then run preflight. Refresh a stale
proposal and regenerate its policies before approval. Include the selected
strategy before preflight.

```sh
uv run python -m sim.enterprise.aws.control preflight --approved "$P"
```

Preflight only admits a drill proposal. It cannot verify the authenticity
of quotes or authorize bootstrap. Stop until the reviewer approves the
exact account, roles, revisions, prices, one drill and emergency reserve.
Reject if the selected setup allocation cannot cover the requested reservation.

For publication only, add `"strategy":"publication"` to the drill file
before preflight and to initial.json before its single conditional upload.
Use the same value on all later plans. Keep drill-only scope for the drill.
Use `uv run --offline python -m sim.enterprise.aws.control publication --approved "$P"`
to check the selected worksheet before requesting approval.

### Later operator commands after approval

Use a reviewed environment with boto3 supporting S3 IfMatch. Disable shell
tracing. Verify the account, region and digest again. Initialize once.

```sh
export AWS_REGION=eu-west-2 AWS_DEFAULT_REGION=eu-west-2
test "$(aws sts get-caller-identity --query Account --output text)" = "$ACCOUNT" || exit 1
WATCH=$(aws cloudformation create-stack --stack-name "watch-$CAMPAIGN" --capabilities CAPABILITY_NAMED_IAM --template-body "file://$PRIVATE/watch.json" --parameters "ParameterKey=Campaign,ParameterValue=$CAMPAIGN" "ParameterKey=Account,ParameterValue=$ACCOUNT" "ParameterKey=Reviewer,ParameterValue=$REVIEWER" "ParameterKey=Email,ParameterValue=$EMAIL" --query StackId --output text)
aws cloudformation wait stack-create-complete --stack-name "$WATCH"
```

On the protected runner, use the controller role with initialize only
for this one journal creation. Remove initialize immediately afterward.

```sh
jq -n --arg account "$ACCOUNT" --arg campaign "$CAMPAIGN" --arg image "$IMAGE" --arg digest "$DIGEST" --argjson overhead "$OVERHEAD_CENTS" '{$account,$campaign,$image,$digest,$overhead,active:null,runs:{},alerts:[]}' >"$PRIVATE/initial.json"
aws s3api put-object --bucket "sed543-$ACCOUNT" --key sed543/ledger.json --body "$PRIVATE/initial.json" --if-none-match '*' --server-side-encryption AES256
jq --arg watch "$WATCH" '. + {$watch}' "$P" >"$PRIVATE/launch.json"
P="$PRIVATE/launch.json"
```

Pin the returned ARN. Confirm SNS subscription and both alarms. Verify
both scheduled invocations. The independent reviewer must check every
field and upload the exact reviewed JSON under their own role. Use ACTION
equal to launch, repair, settle or retire, with separate reviewed files. Never reuse
expired authorization. The controller compares the file with the protected
object and rejects the reviewer as operator.

```sh
aws s3api put-object --bucket "sed543-$ACCOUNT" --key "sed543/approvals/$CAMPAIGN/$RUN/$ACTION.json" --body "$P" --if-none-match '*' --server-side-encryption AES256
```

For each launch, generate the digest offline from the exact approved
launch file. Give the launcher only the digest and destination.

```sh
uv run --offline python -m sim.enterprise.aws.control submission --approved "$P" >"$PRIVATE/request"
aws s3api put-object --bucket "sed543-$ACCOUNT" --key "sed543/requests/$CAMPAIGN/$RUN" --body "$PRIVATE/request" --if-none-match '*' --server-side-encryption AES256
```

Run all following control commands only as fixed jobs on the protected
runner. Use the approved file from the reviewer. Do not interpret
submission content as a command, file path or controller argument.

```sh
python -m sim.enterprise.aws.control inventory --approved "$P"
python -m sim.enterprise.aws.control launch --approved "$P"
```

Require a fresh scheduled heartbeat and absent target within 120 seconds.
Creation timeout is 30 minutes. At “Drill ready” identify the foreground
Python PID and interrupt only that client from a second terminal with
`kill -KILL "$LAUNCH_PID"`. Leave the watchdog running. From an independent
client run these checks every minute.

```sh
python -m sim.enterprise.aws.control status --approved "$P"
python -m sim.enterprise.aws.control inventory --approved "$P"
```

Expect deletion around minute 43. Escalate on missed heartbeat, failed
delete or missing expiry. If deletion has not begun by minute 45, abort
and stop the campaign. To abort or retry cleanup run
`python -m sim.enterprise.aws.control abort --approved "$P"`.

### Repair a missing lease after client loss

Only use this path when the reservation reached S3 but registration never
reached DynamoDB. Wait past the original deadline. The primary must have
recorded stop, absence, clearance and a matching post-expiry pulse less
than 120 seconds old. Require no stack ARN, receipt, prior audit, existing
lease or regional leftovers. Resolve any conflict with the account owner.

After independent review, prepare a private repair file from the original
launch file and the current versioned journal. Use the exact S3 ETag
including its embedded quotes. The following commands are for the later
authorized operator only.

```sh
aws s3api get-object --bucket "sed543-$ACCOUNT" --key sed543/ledger.json --expected-bucket-owner "$ACCOUNT" "$PRIVATE/ledger.json" >"$PRIVATE/meta.json"
jq --slurpfile ledger "$PRIVATE/ledger.json" --slurpfile meta "$PRIVATE/meta.json" '
  .Run as $r | $ledger[0].runs[$r] as $j |
  . + {repair_etag:$meta[0].ETag,approved_until:((now|floor)+900),
       lease:{id:("lease-"+$r),account:.account,campaign:.campaign,
              ownership:$j.ownership,start:$j.start,deadline:$j.deadline,create_until:$j.create_until}}
' "$P" >"$PRIVATE/repair.json"
P="$PRIVATE/repair.json"
```

Have the distinct reviewer upload the exact file under ACTION=repair as
above. On the protected runner, run
`python -m sim.enterprise.aws.control repair --approved "$P"`.
The sole write conditionally inserts the original lease if missing. It
cannot launch, extend time, alter the journal or qualify a drill. Wait for
two independent clean inventories at least 60 seconds apart. Then obtain
separate settlement approval for the failed attempt without drill sign-off.
Keep its full charge. Follow the normal retirement procedure.

### Recovery and settlement

If only recovery pinned the stack before automatic deletion, preserve
the original audit and stack events. For the failed attempt only, add
reconcile_deleted equal to the exact private ARN and a fresh approved_until
to the independent settlement file. Omit independent_review. Require
matching tags, role, stack, original creation token, CREATE_IN_PROGRESS
and DELETE_COMPLETE events, no CREATE_COMPLETE, and two clean scans.
The controller records both event IDs and charges through at least the
first clean scan. This cannot qualify a drill or other predecessor.
Missing events or conflicting ownership require manual investigation.

The generator depends on the API and database so deletion starts with
the load source. The watchdog retries by immutable stack ARN after
discovery. Inspect `aws cloudformation describe-stack-events --stack-name "$STACK_ARN"`
and `aws cloudformation list-stack-resources --stack-name "$STACK_ARN"`
privately. Match ARN, account, campaign, run, expiry, physical IDs and tags
against the private journal. Repair the failed permission or dependency
under review and retry abort. Never force-delete or delete by prefix.
Reconcile volumes, snapshots, addresses, interfaces, endpoints, VPCs,
instances, restored databases, backups, subnet groups, logs and pending
secrets against the independent inventory. Unknown resources block
settlement. Leave them untouched. Out-of-stack restores, snapshots and
logs need a reviewed extension.

After expiry, verify the primary role and exact CloudTrail DeleteStack
event. Wait for delivery. Require independently witnessed client loss,
a successful request ID from the primary for the previously pinned ARN
during the last 120 seconds, matching time and actor, DELETE_COMPLETE,
two independent clean scans and a fresh controller inventory. Manual or
secondary cleanup, missing events, conflicting requests and a missing
receipt cannot qualify. Reconcile delayed billing. In the settlement
file add integer actual_cents. Only on independent success add
client_loss_verified true and independent_review equal to the accepted
request ID. Have the reviewer upload that exact file under settle.
Set P to the settlement file and run
`python -m sim.enterprise.aws.control settle --approved "$P"`.
Settle failures without sign-off to record costs and keep trials locked.
Never reset the journal.

After final settlement prepare a separate file with retire equal to the
pinned watch ARN. Obtain independent approval under retire. Set P to that
file. Run `python -m sim.enterprise.aws.control retire --approved "$P"`.
The command checks inventory and leases, closes admissions, deletes the
exact control stack, waits and checks resource statuses. On interruption
inspect the pinned stack and complete retirement under independent review.
Retain the journal, bucket protection and DynamoDB evidence. Account for
ongoing costs until separately approved archival and deletion. Verify
external service roles have been withdrawn. Recheck billing.

### Subsequent approved runs

For publication, follow the same approval, launch, monitoring, abort,
inventory and settlement commands. Set scope to publication, drill to
false, pools to [2, 3, 2], Profile to campaign and Scratch to 512.
Keep the same reviewed revision and image. Use a fresh Run, exact prior
and approval for each row in order.

| phase | workload | seconds | Extra gate |
|---|---|---:|---|
| smoke | smoke | 3600 | Reviewed drill proof |
| sustained | qualification | 3600 | Reviewed smoke and managed database compatibility |
| day | day | 42300 | Reviewed qualification, passing sizing and capacity_reviewed true |

For each successful non-drill settlement compute
`shasum -a 256 "$PRIVATE/$RUN-aggregate.json"`. Check the digest against
the journal and inspect the aggregate, clean scans and billing. Have the
reviewer bind evidence_sha256 to the digest and set independent_review
to true in the approved settlement. For smoke also require compatibility
true only after the managed procedure below succeeds. Retain its private
evidence. Settle failures without these assertions. Missing evidence,
an interrupted journal write or a failed predecessor blocks the next run.
The recovery and failure allowances grant no launch permission.

For the standard allocation use the following settings.

Use a fresh run ID, approval and output for each trial. Set drill false,
scope single-trial, prior to the sum of settled charges, and overhead to
the reviewed journal value. Approve the exact revision, pools, price
schedule and workload using the launch procedure above.

| phase | workload | Profile | Scratch GiB | seconds |
|---|---|---|---:|---:|
| smoke | smoke | smoke | 32 | 2700 |
| sustained | sustained | campaign | 128 | 3600 |
| sustained | double | campaign | 128 | 3600 |
| retention | retention | campaign | 512 | 14400 |

```sh
python -m sim.enterprise.aws.control launch --approved "$P" --ssh-config "$PRIVATE/ssh_config" --evidence "$PRIVATE/$RUN-aggregate.json"
```

The controller checks stack membership, VPC, RDS settings, private addresses
and image. It passes secrets over pinned SSH stdin. The one-shot generator
bootstrap uses production provisioning and migrations. The API gets runtime
credentials. Synthetic fixture controls use the migrator. All database
connections use verify-full. Follow the [managed procedure](../.skills/sediment-release/references/managed-postgresql.md)
separately under [ADR 0027](../docs/adr/0027-postgresql-without-superuser.md).
Keep #199 pending.

The installed sender uses a loopback SSH forward. Two workers at 3+2
permit 10 connections per engine and 20 total per replica. Reserve five
controls and two observers separately plus provisioning, recovery, operator
and provider headroom. Compare 1×(6+6), 2×(3+3) and 4×(2+1) for equal
24-connection ceilings. SSH probes add latency. Remote vacuum is skipped.
The legacy vacuum sample is passive. RDS process RSS and CPU and actual
API retrieval latency are absent. Reads use production libraries.

The two rates and both worker counts require eight trials. The full
comparison is blocked by budget. Require all workers participating, exact reconciliation, no drops
or refusals, stable queues, at least 99% in-window, scheduled p95 below
250 ms, p99 below one second, drain below one second and passing overlap,
authorization, Quarantine and training replay controls. Retention requests
24 × 100 Sessions × 100 calls with a 10,000-call selection. Setup and
verification consume the same deadline. Controller exit requests cleanup.
Incomplete trials fail qualification. Keep actual retrieval, interruption,
restore, large-payload and burst extensions, full day and live IAM, network,
cost and cleanup behavior explicitly unverified for #544.
