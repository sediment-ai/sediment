# ADR 0023 — Index captured call identifiers for Decision attachment

Status: accepted

Amends [ADR 0001](0001-facts-not-derived-state.md),
[ADR 0012](0012-postgresql-fact-store.md), and
[ADR 0015](0015-lossless-values-and-bundle-v2.md).

## Context

A Developer decision's call reference names an Inference call's provider ID or
an output `ToolCallPart.id`. Attachment requires exactly one matching Fact in
the visible Session. Restricting the search to the selected cohort can hide an
earlier collision and attach evidence incorrectly.

Extracting identifiers from every retained output makes an interactive commit
investigation depend on unrelated content volume. Canonical
identifiers have no length ceiling, so an ordinary text B-tree index can also
reject an otherwise valid output tool identifier.

## Decision

Decision: the FactStore maintains an exact physical representation of captured
call identifiers. `inference_call_aliases` copies the organization, Session,
source Fact ID, and each distinct provider or output tool-call ID. `alias_kind`
says which: `model_call` or `tool_call`. Equal text in both namespaces is two
aliases. A deterministic ordinal
identifies each copied value within its source. Input-history identifiers,
tool responses, and arbitrary raw fields do not participate.

The canonical Inference call remains authoritative. The table is not a Fact,
an attachment result, or a Derivation cache. It stores no policy judgment,
uniqueness verdict, or inferred relationship. Canonical payloads, Fact counts,
and exports retain their contracts. Readers take tool-call IDs only from this
table. No reader falls back to `output_messages`.

A native PostgreSQL hash index covers the single expression
`ARRAY[org_id, session_id, alias_kind, call_ref_id]`. Exact array equality remains
in every indexed lookup; hash equality alone never establishes identity. A
B-tree entry can hold at most 2,704 bytes, and neither the Session ID nor the
call ID has a length limit. The hash index admits long aliases without truncation,
an application digest or a length restriction. The source-Fact foreign
key is covered by the physical table's primary key.

### Atomic capture and migration

The storage seam copies identifiers from the Basic-redacted, validated Fact.
Only a successful parent INSERT writes aliases. The Fact, Session upsert, and
alias rows commit or roll back together. A duplicate delivery cannot add aliases
from incoming content that the database did not retain.

Atomic supported writes establish that the index is complete. Migration
`0021_typed_call_refs` removed the earlier `call_alias_count` column. It also
starts from an empty database, so it needs no backfill.

Runtime can read and append the physical rows; operator can read them. Neither
role can update or delete them. Sanctioned wholesale source deletion cascades to
the physical rows.

### Complete ambiguity checks with bounded witnesses

`read_inference_call_identity_witnesses` searches every visible source Fact in
the Session that each reference names. It applies organization equality, inclusive
`captured_at <= captured_through`, and effective Quarantine in the same
repeatable-read snapshot. It applies no user, model or time cohort, so a cohort
can't make an ambiguous reference look unique.

One source Fact establishes a unique owner. Two distinct source Facts establish
ambiguity regardless of further matches. The reader selects at most two owners
per identifier in deterministic Fact-ID order and retains only the requested
aliases that those Facts witness. Several requested aliases can share one
returned `InferenceCallIdentity`. Repeated aliases within a Fact do not make
that Fact ambiguous with itself.

The reader refuses more than 30,000 distinct requested keys under the existing
composite-filter budget. It never treats a truncated uniqueness population as
complete. The two-witness bound is sufficient for the unique-or-drop Decision
join; it is not a complete list of matching Facts for general evidence reads.

An unattached decision has one of four reasons, which reports and exports count
separately:

- `missing_decision_call_ref` — The decision names no call.
- `unsupported_decision_call_ref` — The reference kind isn't one that Sediment knows.
- `unmatched_decision_call_ref` — No visible call in the Session has the ID.
- `ambiguous_decision_call_ref` — Two or more visible calls in the Session have it.

Commit investigation reads metadata for its inferred calls and Decisions from
their actual Sessions, then requests witnesses for those Decisions' identifiers.
Alias lookup selects no input, output, or raw content. Unrelated large outputs
cannot cause an alias-decoding refusal. Attribution keeps its own content
budgets and wider candidate population.

Amendment, 2026-09-22: [Issue #93](https://github.com/sediment-ai/sediment/issues/93)
extends this attachment reader to scoped model and lifecycle reports. Each report
requests every non-null Decision identifier from its selected Sessions and checks
each decision's complete visible Session through `as_of`. More than 30,000 distinct keys
refuses the complete operation. The cohort and supporting-Fact bounds remain.
The report no longer materializes all organization call identities for attachment.

Amendment, 2026-12-30: [ADR 0033](0033-split-tool-call-facts.md) derives some
decisions from Tool-call observations. Their `tool_call` references resolve through
the same index and the same unique-or-drop rule.

Complete-population identity reads used by bundles and unscoped consumers retain
their contract and limits. Witnesses cannot replace bundle identity evidence or
its offline completeness declarations.

## Consequences

The same call ID in two Sessions names two calls. Attachment no longer drops
either decision.

Indexed attachment work follows the requested identifiers and their matching
source population. Many matching historical, future, or quarantined rows can
still increase database work. Query deadlines remain necessary. This decision
does not make the entire commit investigation independent of organization size:
Attribution, Push, and repository identity reads retain their wider populations.

Each distinct alias adds a physical row and index entry during capture. Storage
and write overhead require measurement alongside read latency, memory, and
query plans.

## Contract checks

Store and public query tests compare indexed attachment with full historical
Facts under shuffled arrival, old and exact-boundary collisions, future Facts,
Quarantine/release, foreign organizations, repeated aliases, and three-or-more
owners. Snapshot tests retain visibility while another connection changes it.

Capture tests cover exceptional content, long identifiers, real hash
collisions, atomic rollback, redelivery, both namespaces, role grants, and
source deletion. SQL inspection excludes message/raw reads from lookup.
Synthetic `EXPLAIN (ANALYZE, BUFFERS)` measurements verify selective native-index
use as unrelated history grows; they do not qualify production capacity.
