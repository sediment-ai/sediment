# ADR 0017 — Prepared capture payloads have a bounded transport buffer

Status: accepted

Payload buffering requires explicit deployment enrollment. This contract does
not enable capture on a running host.

## Context

The gateway callback and pi capture channels can complete agent work while
losing its evidence during an API outage. A later transcript extraction can
observe different file contents. Network retries without a retained source
cannot recover a sender restart. Existing Fact deduplication protects the
receiver after delivery; it doesn't retain unsent payloads.

## Decision

Decision: permit an opt-in, bounded, sender-local transport buffer of prepared
HTTP payloads. This is a narrow exception to ADR 0001's persisted-state wording,
not another FactStore or a persisted Derivation. PostgreSQL remains the sole
FactStore under ADR 0012. Derivations, reports, and exports never read transport
records, and no transport disposition becomes a training label.

One Python implementation owns publication, limits, acknowledgment classification,
and replay. The gateway imports it, the transcript client reuses it, and pi calls
its bounded enqueue command with explicit direct fallback. Each enrolled host supervises its own worker.
Database UNIQUE indexes remain the Fact deduplication authority. Payloads remain
exact after enqueue; process recovery resends them without rebuilding observations.

The transport permits one best-effort direct attempt when
private storage is unsafe, unavailable, or busy. The sender preserves the
prepared body and labels the fallback with its storage reason. Capacity, size,
and identity declines remain terminal. Strict enqueue still means durable
publication and never attempts HTTP; callers explicitly select fallback.

Buffering requires explicit consent through `SEDIMENT_DELIVERY_DIR`. It doesn't
enable another capture channel. Transport credentials remain outside stored
records, but gateway payload content may itself contain credentials and code
unless the sender enables [redaction](#redaction-before-storage). Private filesystem permissions and an
operator-controlled volume are required; no application encryption is claimed.
The default ceilings are 256 MiB, 2,048 active entries, 8 MiB per entry, and a
24-hour replay window. Maintenance removes expired content when it runs;
an inactive host cannot promise deadline-based deletion.

Gateway requests may carry a capture UUID and aware observation instant prepared
once by the callback. The receiver uses the deployment organization and capture
UUID for Fact identity and preserves that observation instant. This makes arrival
order independent of the captured call chronology. Source `model_call_id` retains
its provider meaning. Requests without this metadata retain receiver-time capture.
The duplicate receipt names the Fact that the database retained.

OTLP source event times remain unchanged. Its Fact receipt timestamps remain
receiver capture times. HTTP success, declared skip, and persisted Fact counts
remain separate claims. A missing event before durable enqueue cannot be
recovered or counted from the buffer alone.

### Transport records and acknowledgment

`cli/sediment_cli/delivery.py` owns the shared transport contract using a
single stdlib SQLite database (`delivery.sqlite3`, mode `0600`) inside the
private `0700` directory. A published row in `deliveries` retains the prepared
body, delivery ID, capture instant, channel, destination, SHA-256 checksum,
and retry schedule. `PRAGMA user_version` records the buffer format version.
Transport authorization headers and copied environment values stay outside the
database. Replay reads the active credential, verifies the original
destination, and preserves the prepared bytes.

The buffer opens `delivery.sqlite3` with `PRAGMA journal_mode=WAL`,
`PRAGMA synchronous=FULL`, `PRAGMA secure_delete=ON`, and a bounded
`busy_timeout`. Enqueue and state transitions run inside short
`BEGIN IMMEDIATE` transactions without custom lockfiles or temporary rename
files. Uncommitted writes roll back automatically after a process crash, so
interrupted publishes aren't delivered. Terminal transitions clear the payload
body and write the content-free receipt in the same transaction;
`PRAGMA secure_delete=ON` and `PRAGMA wal_checkpoint(TRUNCATE)` scrub deleted
payload bytes from database pages and WAL frames. A `STRICT` table with SQLite
`CHECK` constraints enforces record and receipt invariants natively. A
non-blocking `flock` on the validated buffer directory file descriptor
coordinates one active replay worker without custom lockfiles or holding
database locks during HTTP requests, and the operating system releases it
automatically if the worker crashes. After a lost acknowledgment, redelivery
relies on PostgreSQL uniqueness rather than sender-side Fact deduplication.

Every open walks the directory path without following symlinks (except macOS
root-owned `/tmp` and `/var` aliases), requires owner-only `0700` directory
permissions and safe ancestors, and refuses any non-regular, hard-linked, or
non-`0600` file inside the directory with `unsafe_storage`. Decision: ignore
legacy `.entry`, `.state`, `.receipt`, and lock files on upgrade instead of
migrating or deleting them. Drain pending legacy buffers with
`sediment delivery replay` before you upgrade the sender; private (`0600`)
leftover files remain untouched while unsafe or symlinked files still trigger
`unsafe_storage` and visible direct fallback.

A gateway acknowledgment requires the retained `fact_id` and Boolean `stored`,
or the recognized `skipped: true` / `reason: no_session` envelope. An OTLP `{}`
acknowledges delivery only. A malformed acknowledgment remains pending.
Authorization failures and other non-retryable client responses block automatic
retry; the operator must deliberately retry after correcting the cause. Blocked
entries retain the replay deadline. Neither a declared skip nor a successful
helper process proves that the receiver stored a Fact.

[Sender replay operations](../capture/local.md#preserve-prepared-payloads-through-outages)
defines consent, permissions, limits, retention, retry timing, credential changes,
and worker enrollment. [Gateway deployment](../capture/team.md#configure-inference-call-capture)
describes gateway integration. Upgrade the server before its capture clients;
the gateway owns its delivery worker. Pi's Attribution channel remains independent of delivery. The Cursor hook buffers
its decision like the other clients. Transcript
replay uses the prepared observation instead of extracting it again.

Senders request retry information on `POST /v1/events` with the header
`Sediment-Events-Receipt: 2`. Without it the server returns only `stored`,
`duplicates` and `skipped`, so earlier clients still clear commit markers
and acknowledge successful deliveries. A server that predates the header
ignores it. The optional `retryable_skips` field counts
the skipped events that a later server could store, which today means only
`unsupported_kind`. Every other skip is final. A storage failure is an HTTP error
and never a skip. When a batch stores nothing, the sender acts on that count.

| Receipt | Disposition |
| --- | --- |
| `retryable_skips` above zero, or absent on an earlier server | `pending`, `events_skipped`. Replay retries until the deadline. |
| `retryable_skips` is zero | `declined`, `events_rejected`. The sender drops the body after one attempt. |

A batch that stored or matched any event is acknowledged, so its other skips are
final too. Decision: record a rejected delivery in the buffer as `invalid_record`.
The receipt constraint of buffer version 2 has no other name for it, and a new
version would strand queued payloads. The `delivery_rejected` log line names the
skip reasons.

### Redaction before storage

`SEDIMENT_DELIVERY_REDACT` applies Basic redaction to a payload before the buffer
stores it. It's off by default. It covers both channels, and leaves Session, user,
call, model and path identities unchanged because a changed identity joins to
nothing. A payload that isn't readable JSON is declined as `redaction_failed` and
never stored. Direct delivery sends the original body, which the server redacts.

Identity exemptions apply only at known wire locations. Tool arguments and
results remain content even when a key matches an identity field. If a marker
pushes context, removed text or a refused proposal past its limit, the sender
keeps the marker alone. Affected context becomes partial. Applied and observed
text never become a bare marker, because retention would score the edit as
deleted. The transcript client counts that event under `record_too_large`, and
the API skips one from any other sender as `oversized_text`.

JSON inside tool output is content, so it never declines the payload. Output with
repeated names or non-finite numbers is redacted as text and otherwise unchanged.
If decoding still shows a credential, or the value is too deep or large to decode,
the marker replaces that string. Credential discovery
decodes JSON in arguments, content, output and results before replacing
whole-line copies. The server audits markers in tool names too.

`delivery.py` runs without the core package, so it restates the rules.
`test_client_redaction_matches_core` compares the two. The server treats a redaction
marker in message or edit content as a change that it must record
([ADR 0032](0032-fact-clocks-attestation-and-native-json.md)). Training therefore
declines the content whether the sender or the server redacted it.

### Acceptance boundaries

`cli/tests/test_delivery_transport.py` checks exact bytes, private storage,
concurrent publication, interruption, capacity, expiration, worker ownership,
acknowledgments, and retry classification. Gateway identity and chronology checks
live in `apps/api/tests/test_gateway_capture_receipt.py`; callback restart and
credential checks live in `litellm/tests/test_sediment_callback.py`.
`shims/pi/test/delivery.test.ts` and `shims/pi/test/process.test.ts` cover the
installed helper's process contract and independent capture channels.

The [installed release rehearsal](../../.skills/sediment-release/references/preparation.md#run-the-no-publish-rehearsal)
checks outage, restart, lost response, stored source identities, reports, bundle
roundtrip, and eligible training output over repeated delivery of the same Facts.
Its synthetic corpus doesn't establish live harness compatibility. Live pi,
Cursor, Codex, gateway, and forge capture need separate source-version and
recovery evidence before release acceptance.

## Consequences

Sender restart and bounded API outages become recoverable after durable enqueue.
Local capture hosts acquire explicit storage and worker-enrollment requirements.
The enrollment guide must state redaction, its limits and stopped-worker
retention limits. A disk or host loss can still destroy pending payloads.

Fact and training schemas don't change. The gateway HTTP envelope gains capture
metadata; server upgrade precedes callback rollout. Existing Facts remain
immutable, and the transport buffer cannot reconstruct evidence already lost.
Native vendor telemetry and forge webhooks need their own recovery evidence during deployment verification.
