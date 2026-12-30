# ADR 0003 — Database-enforced Fact identity

Status: accepted

## Context

Capture retries can deliver the same observation more than once. Application
scans and process-local locks cannot enforce identity across independent
writers. Fact identity and transaction boundaries belong in the database.

## Decision

`UNIQUE` indexes enforce natural Fact identity. A redelivery collapses at
insertion time and returns the retained Fact identity. Partial indexes and
`UNIQUE NULLS NOT DISTINCT` represent optional key components without
application-level dedup scans. An absent component is `NULL`. No key uses a
`coalesce` expression or a sentinel value, which can collide with real input.
No key names one Agent harness. Fact batches and their Session rows commit
atomically.

### Three identity tiers

Each client Fact takes the first tier that its evidence supports.

1. **Source** — The producer sent an ID for the event. The key is the
   organization, Agent harness, Session and `source_event_id`, plus the parts
   that one event can emit. Different event IDs always name different events,
   even when every other field agrees.
2. **Natural** — No event ID arrived, but the remaining fields can name only one
   occurrence. The key applies only to rows that carry those fields.
3. **Keyless** — Nothing proves that two deliveries are one event. Every row
   survives, so a retry can store a duplicate.

Sediment never creates an identity from a receipt time, a missing field or a
digest of the payload. Either one would merge two real events. Consumers count
keyless rows as separate evidence. A digest can add a component to a complete key,
because that only keeps more rows apart.

A repeated source or natural key returns the retained Fact ID. When a source key
arrives with different content, the first Fact stays. The receipt reports a
conflict. `POST /v1/events` counts it as `source_event_conflict`, and `POST /v1/logs`
logs it under `conflicts`. The comparison excludes the local Fact ID, `captured_at`
and the server's audit fields. PostgreSQL compares the content and returns
the retained ID and conflict flag without sending the stored text back.

A single transaction stores all Session Facts from one `POST /v1/events` or
OTLP batch. If a write fails, retries see no half of that batch.

### Identity matrix

Every key starts with the organization. "Session" and "harness" are the
`session_id` and `agent_harness` columns. "Call reference" is `call_ref_kind` and
`call_ref_id`. **Bold** components are optional. Two absent values are equal.

| Fact | Source key | Natural key | Keyless when |
| --- | --- | --- | --- |
| Inference call | None | Session, gateway provider, `model_call_id` | The gateway reports no `model_call_id` |
| Developer decision | Harness, Session, event ID, **path** | Dated: harness, Session, `occurred_at`, **call reference**, **path**, verdict, interaction mode. Undated `implicit_apply` of one tool call: harness, Session, call ID, **path** | A dated decision names neither a call nor a path. An undated decision isn't an automatic apply of a tool call |
| Edit observation | Harness, Session, event ID, path, **part** | Harness, Session, call reference, path, **part**, **`observed_at`** | Never |
| Rejected edit | Harness, Session, event ID, path, **part** | Harness, Session, call reference, path, **part** | Never |
| Vendor retention observation | Harness, Session, event ID, path, metric, **delay** | Harness, Session, `occurred_at`, call reference, path, metric, **delay** | The vendor sent no time |
| Tool-call decision | None | Harness, Session, credential, verified source, tool, call reference, **user**, `occurred_at`, `submicrosecond_ns`, verdict | The source named no call |
| Tool-call result | None | Harness, Session, credential, verified source, tool, call reference, **user**, `occurred_at`, `submicrosecond_ns`, **input digest** | The source sent no time |
| Retry linkage | None | Harness, Session, tool, path, both tool call IDs | Never |
| Session-to-commit observation | None | Session, repository, commit | Never |
| Compute allocation | None | Session, `occurred_at`, **sequence**, allocation source, **limits**, **verified source** | Never |

The [schema reference](../reference/schema.md) defines the fields. Forge and CI
Facts follow [ADR 0010](0010-canonical-ci-outcome-facts.md),
[ADR 0019](0019-repository-identity-and-renames.md) and
[ADR 0031](0031-interned-repository-identities.md).

These rules explain the less obvious keys.

- **An undated human decision is keyless.** A person can answer the same prompt
  twice. A tool call applies its change to one file once, so an undated
  automatic apply needs no time.
- **An edit can have several snapshots.** `observed_at` separates later readings
  of the same file. Undated readings claim to be the same observation and
  collapse. Consumers score the latest snapshot of each part.
- **Undated vendor scores are keyless.** One Copilot request can contain two
  edits of one file.
- **Contradictory results both stay.** Two results of one call at one instant can
  name different inputs. Keeping only the first would make a match depend on arrival
  order. See [ADR 0033](0033-split-tool-call-facts.md).
- **The first copy of a model call stays.** A gateway can log one call twice with
  different metadata, so a repeated `model_call_id` isn't a conflict. The same ID
  in another Session is another call.

[ADR 0012](0012-postgresql-fact-store.md) defines PostgreSQL as the sole Fact
store, the physical schema, transaction isolation, and migration boundary.
Pydantic Fact models remain the source of truth for validated domain shapes.

## Consequences

- Concurrent senders share one database identity rule.
- Redelivery succeeds without mutating an existing Fact.
- Application code does not reproduce database constraints with scans or locks,
  except for the narrow forge-scoped advisory lock on `CIOutcome` and
  `RepositoryRename` delivery IDs recorded in
  [ADR 0031](0031-interned-repository-identities.md).
- Schema changes preserve natural-key, receipt, and transaction contracts and
  include database-backed tests.
- A client that can send a stable event ID should send one. Without it, some
  retries add keyless rows.
- Migration `0021_typed_call_refs` requires a fresh PostgreSQL 17 database. It
  refuses a database that holds Facts, Sessions or Quarantine records.
