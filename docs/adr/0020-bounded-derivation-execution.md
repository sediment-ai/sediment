# ADR 0020 — Bounded Derivation execution

Status: implemented

Amends [ADR 0016](0016-bundle-derivation-consistency.md). Preserves
[ADR 0001](0001-facts-not-derived-state.md),
[ADR 0012](0012-postgresql-fact-store.md),
[ADR 0015](0015-lossless-values-and-bundle-v2.md), and
[ADR 0019](0019-repository-identity-and-renames.md).

## Context

Complete evidence doesn't require simultaneously resident payloads. Eager Fact
reads, snapshot content caches, complete bundle objects, semantic validation,
and whole-file serialization make peak memory grow with historical payload
volume. Row limits don't bound message bytes. Concurrent API operations share
the API container's memory and connection budgets.

## Decision

Decision: preserve complete evidence while bounding decoded content lifetime.
FactStore owns consistent, ordered incremental reads. Derivation orchestration
owns complete dependency groups. Bundle consumers can use validated file-backed
records; explicit materialization remains available for small workloads.

### Evidence and snapshots

One run uses a read-only repeatable-read Fact snapshot, its quarantine revision,
resolved policy, and stable mirror view. Every batch belongs to that same view.
An `as_of` timestamp alone does not replace transaction consistency.

Compact identity and supporting-evidence indices may span an organization.
Their established row limits remain. Cohort selection cannot narrow declared
alias ambiguity, repository identity evidence, or complete eligible CI lineage.
Content reads retain only the active bounded group and read/write buffers.
Snapshot caches cannot retain all decoded input histories or raw payloads.

The Session is the complete Rollout work unit. A Rollout contains all its
declared calls. Other consumers retain their own complete dependencies; DPO
prompt/model comparisons can span Sessions. Existing pure algorithms own these
relationships and all diagnostic vocabularies.

### Bundles and publication

Bundle access uses bounded records and explicit materialization under the
validation contract in ADR 0016. Bundle v4 fields, source populations, ordering,
lossless record encoding, counts, and hashes remain unchanged. An execution-only
change does not advance a schema, recipe, or Derivation policy version.

Incremental readers check file integrity and complete semantic relationships.
An unchecked record stream is not a trusted bundle. Training consumers cannot
substitute checksums for semantic validation or publish before all required
checks succeed. Cross-record validation can use compact indices and additional
passes; complete source records need not stay resident together.

Writers incrementally encode records and compute exact hashes, sizes, and counts.
They write the manifest after members succeed and retain atomic publication.
Failures preserve existing destinations and remove incomplete private staging.

Private temporary files may hold lossless run inputs or unpublished artifacts
for bounded execution. They are disposable execution resources, never persisted
domain state, a reusable report cache, or a second FactStore. Their owner controls
permissions, lifetime, cleanup, and byte capacity. PostgreSQL remains the sole
Fact store.

### Serialization across export modes

Decision: preserve each mode's historical bytes; compare parsed values across
modes. The canonical bundle serializes nested objects with sorted keys. A direct
training export keeps the source Fact's key order. Both byte sequences are
retained as published. Equality between a direct export and a bundle-backed
export of the same Derivation means equal parsed JSON values in equal row
order, never byte equality. Byte determinism holds within one mode: repeated
exports of the same inputs through the same mode produce identical bytes.
Normalizing key order in either mode would change published bytes and is not
adopted.

### Resource refusal

The execution contract includes payload byte, complete-group, and temporary-file
budgets. Checks must precede oversized decoding or staging growth. A capacity
failure is an explicit operation failure, never a semantic skip, truncated
population, partial Session, or successful smaller dataset. Existing controlled
HTTP failure handling remains the report interface.

The working set includes bounded shared context, the active dependency group,
and bounded buffers. This doesn't claim constant memory for arbitrary records
or arbitrary organization populations. Limits and supported workloads require
public-consumer measurements, including simultaneous workers where supported.

### Bounded in-process API execution

Decision: run expensive API read, report, evidence, context, and Mirror
operations in bounded in-process thread pools rather than spawning a fresh
Python interpreter per request.

`WorkerSupervisor` owns two separate `ThreadPoolExecutor` pools guarded by
`asyncio.Semaphore` concurrency caps: two query/report/evidence slots with no
waiting queue and two Mirror slots with a 16-job queue. Saturated admission
returns HTTP 503 immediately. A separate bounded SQLAlchemy engine serves these
pools so heavy reads and refreshes don't starve ingest connections.

Each operation runs under an explicit wall-clock deadline (30 seconds for read
operations, 120 seconds including queue wait for Mirror operations). The
admission permit stays with the pool thread until that thread returns, so a
timed-out caller receives HTTP 503 while its slot stays occupied. Inside
every `FactStore.read_snapshot()` call, PostgreSQL sets transaction-local
`statement_timeout` from the time remaining until that deadline before each
statement (`set_config('statement_timeout', :ms, true)`). An already-expired
deadline aborts instead of clamping to 1 ms, so a late statement cannot run for
a fresh full budget after the caller already received 503. Serialized query and
report responses stop at 64 MiB (`MAX_RESULT_BYTES`), in addition to the
narrower 1 MiB evidence and `selection.max_bytes` context ceilings and
established row limits. Mirror admission counts a push until its pool thread
returns, so a timed-out refresh still occupies capacity and coalesces on
`push_id` while the worker finishes.

Mirror operations keep `git` as a bounded child subprocess with per-repository
locks, a 1 GiB free-disk-space preflight (`MIRROR_FREE_BYTES`), a remaining-budget
timeout that kills the Git process group, HTTP low-speed bounds, and an
environment stripped of `SEDIMENT_*`, `DATABASE_URL`, `PGPASSWORD`,
`PGPASSFILE`, and `PGSERVICEFILE` so Git never inherits database credentials
or API secrets. Closed
diagnostic logging omits raw Git stderr and database driver errors from API
logs. API shutdown cancels live statements and Git process groups, then joins
pool threads for a bounded grace period before disposing the work engine.

Tradeoffs versus per-request OS fork: in-process execution removes Python
interpreter startup latency, pipe framing, and IPC re-parsing, while keeping
memory, row, byte, concurrency, and PostgreSQL statement budgets enforced
inside the API process. Git timeouts still kill that child process group.
Unlike OS fork, an uninterruptible pure-Python CPU loop inside a worker
thread can't be reclaimed by `SIGKILL` alone without recycling the API
process; the contract relies on bounded input sizes, PostgreSQL
`statement_timeout`, and bounded Git subprocess timeouts to keep in-process
work bounded.

## Consequences

All-history Derivations remain recomputable. Bounded execution can require more
passes and temporary disk access. Long-running database snapshots and mirror
locks retain their operational cost; streaming does not shorten them by itself.

Validation remains mandatory at trust boundaries. Explicit materializing callers
remain responsible for their declared small-data envelope. Captured evidence is
not truncated to reduce memory. Physical content deduplication, persistent
Derivation caches, and distributed execution require separate decisions.

[Profile reports and Derivations](../../CONTRIBUTING.md#profile-reports-and-derivations) defines
workload measurements and resource budgets.
