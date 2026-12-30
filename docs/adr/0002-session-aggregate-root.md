# ADR 0002 — Sessions are the aggregate root

Status: accepted

## Context

Retries, regenerations, and error-fix sequences relate several model calls
within one developer Session. Treating each call as an isolated event loses
those relationships. Session structure preserves them without requiring
capture to own the workstation.

## Decision

Every developer Fact carries a real `session_id`. The store inserts the
`(org_id, session_id)` primary key into `sessions` with
`ON CONFLICT DO NOTHING` in the transaction that inserts the Fact. These are
the only two columns. An identity alone proves nothing about visibility.

Read all Session-owned Fact tables, including Session-to-commit observations
and [Tool-call observations](0033-split-tool-call-facts.md), in one snapshot. Use the latest Quarantine action in that snapshot and apply
the inclusive `captured_at <= as_of` receipt cutoff before aggregation and
limits. A Session exists in the result only when at least one Fact qualifies.
An explicit audit read can include quarantined Facts at the same cutoff.

- `first_observed_at` and `last_observed_at` are the minimum and maximum
  receipt times, including for Inference calls. See [ADR 0032](0032-fact-clocks-attestation-and-native-json.md).
- Ignore unknown users. One distinct known user supplies `user_id`. With
  multiple known users, return null and set `user_id_conflict`. With no
  known user, return null and clear the marker.
- A commit observation contributes to bounds, coverage and commit edges.
  It needs no Push. A Push or CI outcome alone cannot establish a Session.

## Consequences

Quarantine and release can change bounds, restore a user or remove and
restore a Session. Reordering the same receipts leaves the result unchanged.
Index each Session-owned table on `(org_id, session_id, captured_at)` so a
bounded read can select the Session and its receipt window directly.

Migration `0020_session_identity` requires a fresh PostgreSQL 17 database.
It refuses populated databases before dropping the old summary columns.
