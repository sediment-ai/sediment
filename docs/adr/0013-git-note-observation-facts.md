# ADR 0013 — Session-to-commit observation time is a Fact

Status: accepted (amended: direct `post-commit` HTTP capture replaces `refs/notes/sediment`)

[ADR 0019](0019-repository-identity-and-renames.md) amends repository qualification
and deduplication for observations with captured provider repository identity.

## Context

When a coding agent touches a working tree and a developer commits that work,
Sediment needs a deterministic Fact linking the Session to the commit and
recording when Sediment first observed the relationship.

Originally, Sediment wrote Session IDs into Git notes under
`refs/notes/sediment`, pushed that ref alongside branch pushes, fetched it into
bare mirrors, and parsed notes during push-webhook mirror refreshes. That
pipeline required three Git hooks (`post-commit`, `prepare-commit-msg`,
`pre-push`), `notes.rewriteRef` config, union-merge reconciliation on push
contention, and mirror-side note reading — all to ferry a `(repo, commit_sha,
session_id)` tuple that the `post-commit` hook already has locally.

If a historical Derivation read mutable Git notes from a mirror without a
capture timestamp, evidence fetched after its `as_of` boundary could change an
earlier result. The Push timestamp cannot supply the missing time because it
records when Sediment received a forge delivery, not when Sediment observed the
Session-to-commit relationship.

## Decision

The local `post-commit` hook (`sediment stamp`) submits
`session_commit_observation` events directly to `POST /v1/events` through the
[ADR 0017](0017-sender-transport-replay.md) delivery buffer (or a bounded
direct HTTP request when `SEDIMENT_DELIVERY_DIR` is unset).

Each event records the normalized repository slug (`git config sediment.repo`
or the `origin` remote URL), the `HEAD` commit SHA, the pending `session_id`
values from the local marker file, and `source_push_id`
(`local-post-commit:<commit_sha>`). The server stores each item as a
`SessionCommitObservation` Fact with its `captured_at` timestamp. PostgreSQL
preserves the first row for each `(org_id, repo, commit_sha, session_id)` tuple
(and repository-qualified tuples under ADR 0019).

The `post-commit` hook is fail-soft and always exits 0:

- If the repository slug is unavailable or no capture endpoint is configured,
  the hook logs the skip and leaves `git commit` unaffected.
- If delivery fails, the hook logs `stamp_delivery_failed` and leaves marker
  generations intact for a later commit or retry.
- When `SEDIMENT_DELIVERY_DIR` is set, the hook enqueues the prepared HTTP body
  in the local delivery buffer without waiting on the network, and the
  supervised replay worker delivers it asynchronously.

Sediment retires `refs/notes/sediment` stamping, `prepare-commit-msg` and
`pre-push` hooks, `notes.rewriteRef`, `push-notes`, `repair-notes`, and
server-side mirror note fetching and parsing. Bare mirrors fetch only branch
and pull-request refs.

Derivations bind deterministic Session-to-commit evidence exclusively from
stored `SessionCommitObservation` Facts (`captured_at <= as_of` for historical
reads). Canonical Attribution keeps the published schema identifiers
`attribution_source = "git_notes"` and `attribution.git_notes` (ADR 0009) so
existing derived schemas and downstream consumers remain compatible. Jaccard
fallback in ADR 0009 remains unchanged.

## Consequences

- Historical Derivations distinguish evidence observed before an `as_of`
  boundary from evidence observed later.
- The Fact stores identifiers instead of repository content.
- Redelivery never changes the first observation time.
- Commits observed locally via `post-commit` reach PostgreSQL independently of
  whether a forge allows pushing custom `refs/notes/*` refs or whether a note
  arrived before a branch push.
- Local capture installs one Git hook (`post-commit`) and packages hook code
  into a single stdlib `zipapp` archive (`sediment-hooks.pyz`) for standalone
  and fleet deployments.
- Existing stored `SessionCommitObservation` rows captured under the retired
  Git-notes path remain readable and unchanged.
- Removing Jaccard remains a separate Attribution contract change.
