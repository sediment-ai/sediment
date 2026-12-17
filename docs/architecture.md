# How Sediment works

Sediment records what happened during coding Sessions. You can inspect that
evidence directly, compare outcomes under a Policy or build training datasets.
For example, an agent can propose a patch, a developer can accept it, and
CI can fail on the resulting commit. Each observation remains useful even if
your criteria for training change.

The API appends Facts to PostgreSQL. Readers can select evidence directly.
Derivations combine visible Facts, Git history and Policy to produce reports
and training artifacts.

<!-- render: beautiful-mermaid -->

```mermaid
flowchart TD
  A[Agents and gateways] --> C[Capture API]
  F[Forge and CI] --> C
  C --> P[(PostgreSQL Facts)]
  F --> M[Git Mirrors]
  P --> R[Scoped evidence reads]
  P --> D[Derivations]
  M --> D
  V[Policy] --> D
  D --> O[Reports]
  D --> B[Attributed completions and Rollouts]
  B --> E[Training exports]
  D -->|Recovery pairs| E
```

## Facts

A Fact records an observation. PostgreSQL stores only append-only domain
evidence. A Session owns developer Facts and requires a real Session ID.
Observation times bound the Session. If known user identities conflict,
the Session stops identifying a single user.

Database UNIQUE indexes deduplicate keyed Facts on redelivery. Keyless Facts
can repeat. Quarantine appends an exclusion or release. Its latest action
determines visibility without changing the original Fact.

Sediment indexes each distinct output tool-call ID and the model call ID
when present. It writes up to 1,000 IDs per batch in the transaction that
stores the Inference call. [Alias lookups](adr/0023-indexed-call-identifiers.md)
can check ownership without reading message bodies.

Inference call summary reads accept up to 30,000 Fact IDs and 50,000 Session
IDs. Each filter uses one PostgreSQL array parameter. If you supply both
filters, a call must match both. An empty filter selects no calls.

Repository identity combines the organization with the provider, host and
immutable repository ID. A rename changes the label. Reusing a name or
sharing a Git commit doesn't establish the same repository lifetime.

## Capture

[Local hooks](capture/local.md) mark Sessions and send typed events.
Translators normalize vendor logs into Developer decisions. A human can
explicitly accept or reject a proposal. A successful automated write can
produce an implicit accept. Compare decisions within one Agent harness.

Opt-in transcript extraction pairs applied text with the file observed at
Session end. A Derivation computes the Edit retention score and Fate.
Claude Code can also record external line counts, Rejected edits and Retry
linkages. A missing observation window leaves external changes unknown.
A formatter can change a file just as a person can.

A [gateway](capture/team.md#configure-inference-call-capture) captures typed
model inputs and outputs as Inference calls. The platform can report Compute
allocations for the same Session. A successful model response alone tells
you nothing about delivery to Sediment.

Forge webhooks record Pushes, pull request revisions and merges, repository
renames and CI outcomes. A Push triggers a background Mirror refresh.
The Push records a ref change. The Mirror supplies the actual diff.

## Attribution

The Attribution stamper submits pending Session markers after a commit.
A Session-to-commit observation establishes an association. Even a read-only
tool can leave a marker. Attribution estimates which Inference call contributed
to each changed file.

For each eligible file in a Push, Sediment compares nonblank added lines
against model text and string values in tool arguments. Reasoning and tool
results stay out of the comparison.

1. Try calls in observed Sessions first. The historical source name is
   `git_notes` even though the hook sends HTTP events.
2. If none qualifies, try Jaccard token overlap across the organization's
   calls. This fallback discounts Confidence by the similarity score.
3. If neither meets its Policy threshold and time window, leave the file
   unattributed. Keep at most one Attribution per repository, commit and path.

A rebase can separate a commit from its original observation. A falling
share of observed matches can indicate missing hooks or delivery failures.
Similarity can't replace a missing observation in a factual Session outcome.

## Derivation

A run reads one repeatable-read snapshot of visible Facts and Quarantine
actions. It locks relevant Mirrors in repository order to keep Git objects
stable. Given the same evidence and Policy, results are independent of
ingest order and wall time.

An **Attributed completion** connects an Inference call to decisions,
retention and Verifier results. Ambiguous attachments drop under Unique-or-drop.
A **Rollout** orders a Session's Turns. When the next input doesn't replay
the prior conversation and output, a new Segment starts. Both Segments
remain available for review.

CI outcomes describe individual attempts. CI resolution groups attempts by
provider run and orders them by attempt number. A resolved verdict, its
reliability and the Confidence in a training label answer different questions.

For [scoped training](adr/0030-scoped-training-evidence.md), Sediment
expands matching Sessions and includes competing candidates and historical
alias witnesses from across the organization. The bundle records the Policy
digest, source cutoff, Quarantine revision and Mirror revisions. Its Session
split keeps a Session together across artifacts. Similar tasks in different
Sessions can still cross the split.

## Export

Each [training objective](exports/training-data.md) applies its own Evidence
recipe. A retained edit might qualify for imitation while providing no
contrasting preference. Recovery derives failed and passing commit pairs
directly from Facts and Git history. [Consumer profiles](exports/consumers.md)
adapt the resulting rows to a tested downstream contract.

[Reports](operate/measure-agent-work.md) recompute outcomes on demand.
[Evidence reads](operate/resume-with-evidence.md) select exact captured parts.
Neither requires training data. A missing tool result can't be reconstructed
unless a captured request includes it.

## Privacy boundaries and ceilings

A commit observation carries identifiers. Claude Code and Codex decision
telemetry can include patch text even with transcripts off. Their Translators
remove account email and account identifiers but preserve explicit user IDs.
Transcript extraction can send file contents and refused proposals. Gateway
capture can expose full prompts and responses.

Basic redaction replaces recognized credentials before storage. It can miss
secrets. Protect Mirrors, exports and [sender buffers](capture/local.md#preserve-prepared-payloads-through-outages)
separately. The optional SQLite buffer holds prepared requests for replay
and can contain unredacted data.

## Network and trust boundaries

The API authenticates capture separately from operator reads. A retrieval
token limits an agent to granted Sessions. Reads share bounded worker slots
and can fail as a whole when the request exceeds a limit. See the
[API reference](reference/api.md) and [deployment controls](operate/security.md).

Sediment sends no analytics. Installation can download dependencies and
PostgreSQL binaries. Mirror fetches contact configured Git hosts. Evidence
reads make no model call. If an agent forwards evidence to a model, the
configured model endpoint determines where it goes.
