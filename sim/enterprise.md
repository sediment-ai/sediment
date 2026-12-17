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

Rates count operations before the scheduled window ends. Outcomes and
latencies include drain. The new rate counts stored receipts received by
the deadline. The ledger separately verifies actual persistence after
drain. Lag includes scheduler and queue delay. Response time includes
local read, preparation and HTTP. Acknowledgment latency starts at the
intended arrival and excludes failures and drops. The sender groups
timeouts with other transport failures. Backlog samples reconstruct
admitted outstanding requests, including late dispatch. Peak queue counts
submitted tasks waiting for a worker. Percentiles use nearest rank.

One independent reader runs the fixed control sequence, then waits 500 ms
by default. It measures point, summary, Session, inventory, dossier,
context source and scoped model report via the production libraries and
an independent administrative pool in the driver process. Mixed adds
online DPO and SFT projection, bundle publication, offline reopening and
reprojection on the first cycle and after at least five seconds since
the preceding export finished. These are local reads. They bypass API
worker admission and retrieval grants. Overlap counts stored requests
whose dispatch-to-response interval intersects the operation inside
the scheduled window. Version 2 runs the reader on the main thread
so an interrupt reaches a live export and cancels pending dispatch.
A cycle can finish after the deadline. The original keyless point
visibility check runs after the window. During setup the reader also
quarantines a selected call, verifies exact restricted report and
bundle membership, releases it and verifies the complete selection.
These are separate from timed comparisons at a fixed revision.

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

A screening PASS requires all new keys, no drops or unacknowledged
attempts, exact stored content, p95 below 250 ms, p99 below 1 s and drain
below 1 s. Version 2 also requires at least 99% of scheduled attempts
to complete and 99% of offered new calls to return stored receipts
inside the declared window. This screening tolerance allows a small
boundary effect. It cannot prove queue stability. Reads require report overlap, point p95 below 250 ms and
summary p95 below 100 ms. Mixed also requires export overlap, exact
online and reopened training digests and the seeded row counts. The
ten-call seed yields one DPO and one SFT row. The weekly fixture yields
one DPO and zero SFT rows with its two CI attempts. Inspect
status even when the process exits normally. FAIL includes missed latency
or throughput criteria. A failed invariant raises. Driver controls and
resource-aborted runs are INCONCLUSIVE. Plans are UNTESTED. Treat fewer
than 1,000 samples as weak p99 evidence. For sustained claims additionally
require a flat backlog, steady memory and independent repeats. Investigate
mixed p95 changes above 20%. These are investigation targets.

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
reader. ClientRead is an idle backend wait. Sampled connections and locks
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

Offline draft for #543. Based on #540 at `67d2df059e683983b934206bf11202dfa067659f`
and #542 at `053a25666ce3be09e0cccae9463eaea008b9e41f`. Reconcile after
merge. No AWS measurement, RDS qualification or engineer ceiling follows
from this rehearsal.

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
uv run pytest -q sim/tests/test_enterprise{,_aws}.py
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

Demo columns give phase, hours, reservation and cumulative cents. Reserve
$1 per attempt plus $3.40 per started hour. With $1 initial overhead, drill
and smoke cost $9.80 together. Four one-hour sustained attempts add $17.60.
Four hours of retention add $14.60. Total $42. An eight-hour trial alone
would need $28.20 and exceed its $20 allocation. Skip it. Keep the 500,000-call
execution limit. Never combine shorter trials into a simulated day.

Use one versioned journal. Allocate $10 setup/smoke, $20 sustained, $20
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

### Independent approval boundary

Stop here pending independent review of IAM, pricing, cleanup and workload
fidelity and explicit authorization for the exact account, region, digest,
image, run and spend. All subsequent commands belong to the approved
operator. Use an empty disposable account in eu-west-2 with short-lived
roles. Verify quotas, both zones, default PostgreSQL 17 parameters, private
SSM access and price coverage. Reject unknown costs. The following are
account prerequisites, outside the workload root.

- Provide a CloudFormation service role named `sed543-stack` trusted only
  by CloudFormation in this account. Scope to the workload resource types,
  region and campaign tags where supported, passing only the session role
  to EC2. Review managed secret and service-linked role permissions.
  Deny updates to existing stacks. Separate bootstrap privileges. Restrict
  launch to the single conditional ledger key, bucket version reads,
  [inventory reads](enterprise/aws/audit.py), create/describe/delete on
  sed543-* stacks, pass of the service role, SSM SSH on owned hosts and
  secret read on the owned database. Deny ledger deletion, unconditional
  overwrite and versioning changes.
- Provide a reviewed shared x86_64 image with encrypted /dev/sda1 up to
  32 GiB, current SSM Agent, SSH, curl, Git, PostgreSQL 17 clients and a
  root-owned clean /opt/sediment checkout at the approved revision with
  locked .venv. No baked credentials or .env. Generate unique host keys.
  Pin them through a trusted private channel. Use an unprivileged user
  with private primary group and sudo limited to the exact generator
  provisioning command in [hosts.py](enterprise/aws/hosts.py).
- Prepare root-owned /run/sed543 on tmpfs with verified regional RDS CA
  in ca.pem and empty user-owned probe and result directories. On the
  generator supply ssh_config alias api for the private API address in
  the template, strict host checking, an absolute known-hosts path and a
  dedicated key restricted to loopback 18080 forwarding and the read-only
  worker sampler. Supply separate operator SSH config matching instance
  IDs through the SSM SSH ProxyCommand. Never disable host verification.

### Bootstrap and drill

Set ACCOUNT, EMAIL, IMAGE and OVERHEAD_CENTS privately. Use a reviewed
Python environment with boto3 supporting S3 IfMatch. Disable shell tracing.
Pin the watch stack ARN. Initialize the ledger once only.

```sh
umask 077
export AWS_REGION=eu-west-2 AWS_DEFAULT_REGION=eu-west-2
test "$(aws sts get-caller-identity --query Account --output text)" = "$ACCOUNT" || exit 1
CAMPAIGN=$(openssl rand -hex 8)
RUN=$(openssl rand -hex 8)
DIGEST=$(shasum -a 256 sim/enterprise/aws/workload.json | cut -d' ' -f1)
uv run python -m sim.enterprise.aws.bootstrap >"$PRIVATE/watch.json"
WATCH=$(aws cloudformation create-stack --stack-name "watch-$CAMPAIGN" --capabilities CAPABILITY_NAMED_IAM --template-body "file://$PRIVATE/watch.json" --parameters "ParameterKey=Campaign,ParameterValue=$CAMPAIGN" "ParameterKey=Account,ParameterValue=$ACCOUNT" "ParameterKey=Email,ParameterValue=$EMAIL" --query StackId --output text)
aws cloudformation wait stack-create-complete --stack-name "$WATCH"
jq -n --arg account "$ACCOUNT" --arg campaign "$CAMPAIGN" --arg image "$IMAGE" --arg digest "$DIGEST" --argjson overhead "$OVERHEAD_CENTS" '{$account,$campaign,$image,$digest,$overhead,active:null,runs:{},alerts:[]}' >"$PRIVATE/initial.json"
aws s3api put-object --bucket "sed543-$ACCOUNT" --key sed543/ledger.json --body "$PRIVATE/initial.json" --if-none-match '*' --server-side-encryption AES256
```

Confirm SNS subscription and check the Lambda alarm. Supply private
prices.json with region, as_of (UTC epoch seconds within seven days),
reviewed (true after review) and rates (all eleven integer hourly cent
ceilings from guard.py raised where necessary). Archive dated quotes.
After separate approval, prepare a drill-only file.

```sh
P="$PRIVATE/$RUN.json"
jq -n --arg account "$ACCOUNT" --arg campaign "$CAMPAIGN" --arg Run "$RUN" --arg Image "$IMAGE" --arg digest "$DIGEST" --slurpfile prices "$PRIVATE/prices.json" '{$account,$campaign,$Run,$Image,$digest,prices:$prices[0],region:"eu-west-2",PrimaryZone:"eu-west-2a",SecondaryZone:"eu-west-2b",Profile:"smoke",Scratch:32,phase:"smoke",seconds:2700,drill:true,pools:[2,3,2],target:"disposable",approval:("launch-"+$Run),approved_until:((now|floor)+900)}' >"$P"
python -m sim.enterprise.aws.control inventory --approved "$P"
python -m sim.enterprise.aws.control launch --approved "$P"
```

Require a fresh scheduled heartbeat and absent target within 100 seconds.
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

### Recovery and settlement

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

After expiry, two clean inventories, billing reconciliation and sign-off,
add integer actual_cents to the private file. For a successful drill only,
add independent_review equal to the run ID. Run
`python -m sim.enterprise.aws.control settle --approved "$P"`.
Never reset the journal. Failed drills leave further measurements locked.
After final settlement verify the pinned WATCH ARN and account and run
`aws cloudformation delete-stack --stack-name "$WATCH"` followed by
`aws cloudformation wait stack-delete-complete --stack-name "$WATCH"`.
Audit the rule, function, alarm, SNS topic, profile and roles. The
encrypted journal remains. Budget versions until archival and retirement.
Recheck delayed billing.

### Subsequent approved runs

Use a fresh run ID, approval and output for each trial. Set drill false.

| phase | workload | Profile | Scratch GiB | seconds |
|---|---|---|---:|---:|
| smoke | smoke | smoke | 32 | 3600 |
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

Repeat 87/s for 900 seconds and 174/s for 300 seconds twice each if funds
permit. Require all workers participating, exact reconciliation, no drops
or refusals, stable queues, at least 99% in-window, scheduled p95 below
250 ms, p99 below one second, drain below one second and passing overlap,
authorization, Quarantine and training replay controls. Retention requests
24 × 100 Sessions × 100 calls with a 10,000-call selection. Setup and
verification consume the same deadline. Controller exit requests cleanup.
Incomplete trials fail qualification. Keep actual retrieval, interruption,
restore, large-payload and burst extensions, full day and live IAM, network,
cost and cleanup behavior explicitly unverified for #544.
