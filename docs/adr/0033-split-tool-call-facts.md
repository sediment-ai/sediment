# ADR 0033 — Store each half of a tool call and derive its decisions

Status: accepted

Amends [ADR 0001](0001-facts-not-derived-state.md),
[ADR 0002](0002-session-aggregate-root.md),
[ADR 0003](0003-database-enforced-fact-identity.md),
[ADR 0007](0007-transcript-parsing-client-side.md),
[ADR 0023](0023-indexed-call-identifiers.md),
[ADR 0027](0027-postgresql-without-superuser.md) and
[ADR 0032](0032-fact-clocks-attestation-and-native-json.md).

## Context

Claude Code and Codex report a tool call as two OTLP events. The decision holds
the verdict. The result names the files. The events can arrive in either order,
in separate requests, at different API processes.

The API used to hold the first event in worker memory for up to 15 minutes. It
answered 200 before anything was stored. A restart, an eviction or a second
replica then lost the only copy, because vendor exporters don't resend an
acknowledged request. Matching at ingest also made the stored decision depend on
which event arrived first.

## Decision

### Persist what arrived

A `ToolCallObservation` is one half of one tool call. `phase` is `decision` or
`result`. The API answers 200 only after PostgreSQL commits every half in the
request. No process holds unmatched evidence, so any replica can take either half.

The Translator reads each record alone. A decision keeps its verdict and event
time. A result keeps the files that its input names, the input and the event time.
The store stamps the verified source. `client_id` is the configured name of the
credential, never a value from the payload.

Copilot reports a decision in one record. That stays a `DeveloperDecision` Fact,
and so does a native event.

### Match at read time

`tool_decisions.py::derive_tool_decisions` returns `DeveloperDecision` shapes. It
stores nothing. The cutoff and Quarantine select the halves first.

A verdict and a result can match only within one organization, verified source,
credential, Agent harness, Session, tool and call reference. Two known users must
agree. Only compatible records can close a matching window. An unidentified
verdict inherits a user only when all identified results agree on that user.
A verdict with direct user evidence wins a tie with an inferred identity.

When agreeing results tie on time, including an absent time, the decision cites
all tied observation IDs and carries their common input. It omits the individual
raw result metadata. Changing the content projection cannot change the match.
An implicit cutoff includes all visible halves, even a conflict that supplies no
file or a result that has no verdict.

The producer's clock orders the halves of a call. Both UNIQUE indexes, the
matcher and the derived ID use the whole microseconds in `occurred_at` and the
remaining 0–999 nanoseconds in `submicrosecond_ns`. A verdict takes the results at or
after its own time, up to the next verdict that follows a result. Several verdicts
can therefore share one result. A producer that reuses a call ID starts another call,
and each call keeps its own files. When a reused ID has lost its first result, two
verdicts before one result look the same as two verdicts on one call. Both take it.

| Evidence | Outcome | Count |
| --- | --- | --- |
| Matching results agree on the input | One decision per file | — |
| No later result | The verdict, without a path | `missing_result` |
| Results disagree on the input | The verdict, without a path | `conflicting_results` |
| Only another known user's results | The verdict, without a path | `incompatible_user` |
| The result names no file | The verdict, without a path | `result_without_file` |
| A Claude Code refusal | The verdict, without a path. It never takes a result | — |
| A shell command without a proven patch | No decision | `not_an_edit` |
| A result that no verdict can take | No decision | `unmatched_result` |

`exec_command` runs anything, so a shell verdict needs a result with a complete
`apply_patch` heredoc. A missing, conflicting or unmatched result proves no edit and
yields no decision.

A derived decision with a call reference takes its ID from its content. Every
replay gives the same ID. A verdict without a call reference uses its Fact ID. To
change a derived decision, quarantine the halves that
`GET /query/session/{session_id}` lists in `tool_call_observation_ids`.

### Identity

Two UNIQUE indexes collapse redelivery. Both include the organization, harness,
Session, credential, verified source, tool, call reference, user and event time. The
decision key adds the verdict. The result key adds the digest of the stored input, so
two contradictory results at one instant both survive. The digest only separates
rows. It never proves that two events are one.

A verdict without a call reference and a result without a time are keyless. A result
without a call reference can match nothing, so capture skips it.

Two credentials can deliver one event. Storage keeps both, and the Derivation
returns one decision under the [ADR 0003](0003-database-enforced-fact-identity.md)
natural key. A stored decision with that key wins over a derived one.
A file-level decision supersedes its pathless counterpart, including a stored
pre-upgrade decision. Exact ID reads select from that same population.

### Privacy

Account email and account IDs never reach storage. Basic redaction covers
`raw` and `tool_input` before the insert. The store withholds paths containing
recognized credentials while retaining safe siblings. `ingest_transformations`
records each change.
The digest covers the redacted input. A digest of the original text would let
someone test guesses about a removed credential.

A shell command that isn't a patch leaves its tool name, call and Session IDs, event
name, event time, decision, source and success flag. Capture uses an allowlist
on both halves to exclude command text and output.

## Alternatives considered

- **Keep the cache and route each credential to one worker.** A restart still loses
  acknowledged evidence.
- **Store unmatched halves in a work table and delete them after a match.** Deleting
  needs a broader runtime grant. The stored decision still depends on arrival order.
- **Store a decision without a path, then update it.** Facts are immutable, and an
  approved shell command would count as an edit until its result arrived.
- **Hide the match behind `FactStore.read_decisions`.** The store returns Facts.
  Policy and matching belong to Derivations.

## Consequences

- `sediment facts` counts halves under `tool_call_observations`. Decisions from Claude
  Code and Codex no longer appear in `developer_decisions`.
- Each request that reads decisions also reads the halves of its Sessions. Bounded
  reads match without content and stop at 200,000 halves. Expansion stops at
  the caller's decision limit or 200,000 decisions by default. Only selected
  observations supply raw content, with a 256 MiB budget per read.
- Storage grows by two rows for each edit or Codex shell command. See
  [Plan for tool-call growth](../operate/maintain.md#plan-for-tool-call-growth).
- Runtime can read and append the table. It can't update or delete a row.
- [#602](https://github.com/sediment-ai/sediment/issues/602) can consume the derived
  decisions and their source IDs directly.
- Migration `0023_tool_call_observations` adds one table and widens the Quarantine
  `CHECK`. It keeps existing Facts.
