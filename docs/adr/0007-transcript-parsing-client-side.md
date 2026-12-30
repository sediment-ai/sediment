# ADR 0007 — Transcript parsing runs client-side; the observation is the fact, the score is a derivation

Status: accepted

## Context

Claude Code gives no graded post-acceptance edit-retention signal: its hooks fire
at apply time, so "accepted, then rewritten before commit" is invisible.
The session transcript (a local JSONL the hook payload points at via
`transcript_path`) contains what's needed: the tool's
originally-written text, and enough to observe the file's session-end state.
The open question was where parsing runs.

Shipping raw transcripts server-side would keep everything re-derivable,
but transcripts embed far more than the AI's edits — file reads of the whole
repo, shell output,
environment — a categorically larger consent and redaction surface than any
fact Sediment captures today, plus multi-MB-per-session volume.

Pure client-side *scoring* (ship one number per edit) has the opposite flaw:
it freezes the metric into immutable facts computed by whatever client
version happened to run. A later metric change cannot re-score that history.

## Decision

Parsing runs **client-side**, in a SessionEnd hook
(`sediment transcript`, installed opt-in via
`sediment install --transcripts`). What ships is the
**`(applied_text, observed_file_text)` text pair per applied edit** — the
`EditObservation` fact, joined to its `DeveloperDecision` by typed call reference —
through `POST /v1/events`. The edit retention score is a pure
server-side derivation over the pair
(`sediment_derive.survival.derive_edit_retention`), with the metric supplied as
a scorer function. The wire event is `edit_observation`. It carries
`applied_text`, `observed_file_text` and a mandatory `agent_harness`.

### Edit evidence

`EditObservation` and `RejectedEdit` describe an edit with the same fields:
typed call reference, `tool_name`, `operation`, `file_path` and
`edit_part_index`. One call can therefore carry several applied or refused parts.

- `operation` is `create`, `replace`, `delete` or `rename`. A write whose source
  doesn't say whether the file existed is a `replace`.
- `removed_text` holds the text that the edit replaced, when the source has it.
  A replacement with nothing in its place is a `delete`. The extractor omits
  removed text over 256 KiB and keeps the rest of the event.
- `context_before` and `context_after` hold at most 4 KiB of surrounding text
  each. `context_coverage` says whether that context is `complete`, `partial` or
  `unknown`. `unknown` says nothing about the file.
- `source_event_id` names a refusal by the ID of its transcript entry, when that
  entry holds one result. For multipart observations and empty writes the
  extractor issues a reading ID, `sediment:read:v1:<uuid-hex>:<parts>:<state>`.
  The count includes omitted parts. State is `present` or `missing` from the
  file read. One call and file share an ID across its parts and delivery retries.
  A new reading gets a fresh UUID. Other observations use their natural key.
- `observed_at` dates one reading of the file. A later reading is another Fact.
  Derivations score the latest reading of each part.

### Deletion context

The extractor sends context only with a deletion. It comes from the patch that the
harness recorded: `structuredPatch` for Claude Code, `details.patch` for pi and the
diff for Codex. A span counts only when removing it from the patch's old text gives
exactly the new text. This check doesn't depend on how a tool matches text.

A patch alone gives `partial` coverage. The Claude Code hooks also hash each
whole file immediately before and after the edit. Coverage becomes `complete`
only when both hashes match the bounded patch reconstruction, including the
final newline. A proven file edge has an empty context string, so deleting the
first line, the last line or the whole content can be complete. Multiple hunks,
repeated spans, rendered tabs and conflicting changes leave context unknown.
`unknown_evidence` counts deletions without complete context.

For Claude Code and pi the extractor keeps the latest result and its evidence together. Conflicting
results at the same time supply neither an edit nor a refusal. It reports
`event_time_unknown` for an undated edit and `empty_write_file_missing` when
a missing file cannot prove an empty write. It skips both observations.
Requests contain at most 5,000 events and 8 MiB, including the envelope.

### External line counts

Two Claude Code hooks hash the file's lines, before and after each edit. Earlier
versions ran only the first hook and predicted the result from the tool's input. The
prediction repeated the tool's matching rules and was wrong when they changed. The
second hook reads what is on disk.

A window runs from one edit's second reading to the next edit's first reading. The
last window ends at Session end. Without a second reading, or when two edits
overlap, the file has no counts. A change that lands before the second reading, such
as a formatter that runs as another `PostToolUse` hook, counts as part of the edit.
The version 2 cache retains hashes without file content. Older simulated
post-edit states cannot open a measurement window.

### Scores from a vendor

Copilot reports its own retention scores and no text. Each score is a
`VendorRetentionObservation` with its metric and measurement window. It isn't a
decision. Only a separate feedback or inline completion record can supply
a Copilot verdict. Capture removes account attributes from both kinds of record.

Native edit and refusal events share the same bounded deletion context.
On a refusal, `removed_text` describes the proposed removal. It supplies
no evidence that the change reached disk. Capture trims space, tab, CR and LF
at path boundaries on native events. A local commit observation accepts
neither a Push ID nor an attestation. The API supplies `client_self_asserted`.

Claude and Codex tool exports can split one edit across requests. The
[receiver](../capture/local.md#split-tool-exports) matches the two halves
within one credential and Session. A shell decision needs a standalone
apply_patch heredoc as evidence. An unfamiliar decision source supplies no
verdict. Capture counts the record as untranslated.

### Derive retention from visible snapshots

At the receipt cutoff and Quarantine revision, group visible readings by
tenant, Session, harness, typed call reference, normalized path and part.
Use the greatest known `observed_at`. If no reading is dated, compare all
readings. Incompatible ties have no winner. Equivalent readings share a
score and use the smallest observation ID as their representative.

Scorer v3 uses directional four-gram containment for nonempty additions.
For deletions, compare the joined context with the same context around
the removed text. Require complete context and a unique match or an exact
whole-file state. An empty Claude Code Write or pi write
matches only a dated reading that confirms an empty file exists.
Fate Policy v4 counts unknown parts.

For multipart edits and empty writes the client sets `source_event_id` to
`sediment:read:v1:<32 lowercase hex digits>:<part count>:<present|missing>`.
Require all indices from zero through the declared count minus one, a common
reading ID, one observation time, one edit time, one tool and one file state.
A missing part, mixed readings or legacy multipart evidence without a count
leaves the score partial. Individual Fates remain visible.
Resolve path aliases within a call before matching its Developer decisions.

`derive_edit_retention_result` exposes separate derived, partial and vendor scores,
the visible observation IDs, the selected ID per part and the scorer and
Quarantine versions. A partial score is the mean of the known parts.
A vendor score is its lowest qualifying measurement.
An Attributed completion carries the derived score in `edit_retentions`. Without
one it carries the lower of the partial and vendor scores, labeled
`partial_edit_observation` or `vendor_retention`. Those two can lower label
confidence. They never grant training eligibility. Dropping them would treat a
known revert as an unmeasured edit, which has higher confidence.
A Developer decision carries no score.

The consent posture is parity, not expansion: the original text is already
captured as the completion at the gateway, and the session-end file state is
the near-commit state the mirror captures. Prompts, conversation, reads, and
tool results never leave the machine. Because the delta is not zero (an
uncommitted final state can ship), the hook is opt-in at install and
inert without an ingest endpoint configured.

The client validates that explicit endpoint before it reads or sends a bearer
token. Remote endpoints require HTTPS. Plain HTTP is limited to literal
`localhost`, IPv4 loopback addresses, and `[::1]`. The client rejects redirects
so a server can't forward an authenticated capture request to another origin.
Basic redaction is a PostgreSQL storage-seam operation. A sender can also apply the
same rules before it buffers a payload
([ADR 0017](0017-sender-transport-replay.md#redaction-before-storage)).

## Consequences

- The metric stays a re-derivable policy choice: when the metric changes,
  all history re-scores — same posture as
  correlation's `policy_version`.
- Known ceilings, accepted: sessions that die without a SessionEnd fire are
  missed (the notes/jaccard correlation backstop still covers them);
  a SessionEnd refire adds a dated snapshot, and an exact redelivery collapses
  under the [identity matrix](0003-database-enforced-fact-identity.md#identity-matrix).
  A multi-file Codex patch keeps the parent tool-call id on every Edit
  observation and distinguishes members by `file_path`, matching the
  Developer decision fan-out. A Claude Code MultiEdit keeps that parent id
  on every `edits[]` member under one `file_path` and distinguishes members
  by `edit_part_index`, for applied and refused calls. A pi `edit` with several
  spans does the same. NotebookEdit pairs one cell per call under
  `file_path=notebook_path` (applied `delete` skips observations; a refused
  delete still ships a `RejectedEdit`).
- Retry linkage extraction extends the client extractor rather than sending
  raw transcripts to the server. A `RetryLinkage` requires a
  human-explicit rejected Edit or Write, an intervening developer text entry,
  and a later successful call for the same file and session. It stores only
  identifiers and event metadata. It doesn't store the developer correction,
  the transcript, or duplicate attempt text, and it doesn't define a training
  evidence recipe.
- Opt-in tiering: richer capture
  arrives as a growing **menu of narrow, named fact types** — including
  `EditObservation`, `RejectedEdit`, and `RetryLinkage` — each tier a specific,
  purpose-built, auditable extraction with its own opt-in. A raw-transcript
  upload tier is explicitly rejected while no consumer exists that a narrow
  extraction can't serve more cheaply. It would require a separate fact type,
  and "ship the whole session, mine it later"
  is the consent posture this ADR exists to avoid. If a need only raw can
  serve ever materializes, it gets its own ADR, not a flag on this one.
