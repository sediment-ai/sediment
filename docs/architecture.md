# How Sediment works

A developer can accept a patch that later fails CI. Sediment stores both
observations as immutable **Facts**. You can inspect them directly or
change the **Policy** that interprets them for reports and training.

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

## Capture

| Source | What Sediment records |
| --- | --- |
| [Agent hooks and telemetry](capture/local.md) | Session markers and Developer decisions. Translators normalize vendor logs. A successful write can count as an implicit accept. |
| [Optional transcripts](capture/local.md#opt-in-to-transcript-capture) | Applied text and later file contents. Claude Code can also report external line counts, Rejected edits and Retry linkages. |
| [Model gateway](capture/team.md#configure-inference-call-capture) | Inference calls with typed inputs and outputs. A model reply alone doesn't confirm delivery. |
| [Platform](capture/team.md#capture-compute-allocations) | Session CPU and memory allocations. |
| [Forge and CI](capture/team.md#configure-push-and-ci-capture) | Pushes, pull request revisions and merges, repository renames and CI outcomes. A Push triggers a Git Mirror refresh. The Mirror supplies diffs. |

Claude Code and Codex report the verdict and the result of a tool call separately.
Sediment stores both and [matches them](adr/0033-split-tool-call-facts.md) when it reads.

Compare decisions within one Agent harness. Edit retention and Fate derive
from observed text. A formatter can change a file, and a missing observation
window leaves external changes unknown.

## Facts

PostgreSQL UNIQUE indexes deduplicate keyed Facts. Keyless Facts can repeat.
Quarantine appends an exclusion or release. The latest action controls
visibility without rewriting the Fact.

- **Session** — Developer Facts require a real Session ID. Visible Facts
  bound the Session by receipt time. Conflicting known users clear its user ID
  while the conflict remains visible.
- **Repository** — The organization, provider, host and immutable repository ID
  identify one repository across renames. A name or commit alone cannot.

Sediment [indexes](adr/0023-indexed-call-identifiers.md) distinct output
tool-call IDs and the model call ID with each Inference call so readers
can check ownership without loading messages.

## Attribution

After a commit, the Attribution stamper submits pending Session markers
over HTTP. Even a read-only tool can leave a marker. The observation links
a Session to a commit without proving which call contributed code.

To estimate that contribution for each file in a Push, Sediment compares
nonblank additions with model text and strings in tool arguments. It
excludes reasoning and tool results. Each method has its own Policy
threshold and time window.

1. Try calls from observed Sessions (`git_notes` in reports).
2. If none qualify, compare tokens across the organization's calls
   (`jaccard`). Similarity discounts Confidence for these matches.
3. Keep at most one match per repository, commit and path. If neither
   method finds a qualifying call, leave the file unattributed.

Rebases can separate commits from observations. If `git_notes` coverage
falls, check hooks and delivery. Similarity alone can't establish that a
Session reached a commit.

## Derivation

A Derivation reads one repeatable-read snapshot of visible Facts and Quarantine
actions. It locks Mirrors in repository order to stabilize Git history.
The same evidence and Policy give the same result regardless of wall
time or ingest order.

- An **Attributed completion** joins one Inference call to decisions,
  retention and Verifier results. Sediment skips ambiguous matches.
- A **Rollout** orders a Session's Turns. A new Segment starts when an
  input doesn't replay the previous conversation and output.
- **CI resolution** groups attempts by provider run and orders them by
  attempt number. Reliability can discount Confidence without changing
  the verdict.

## Export

[Reports](operate/measure-agent-work.md) recompute outcomes on demand.
[Evidence reads](operate/resume-with-evidence.md) return captured parts.
A tool result is available only if a captured request includes it.

Each [training objective](exports/training-data.md) has its own Evidence
recipe. A retained edit can qualify for imitation without a contrasting
response for preference training. Recovery pairs come directly from Facts
and Git history. [Consumer profiles](exports/consumers.md) adapt rows to
specific loaders and formats.

[Scoped bundles](adr/0030-scoped-training-evidence.md) include whole matching
Sessions and the competing calls, historical identifiers and repository
evidence needed to resolve them. The manifest records the cutoff, Policy
digest, Quarantine revision and Mirror revisions. The split keeps each
Session together. Similar tasks in different Sessions can cross the split.

## Privacy boundaries and ceilings

| Channel | What the server can receive |
| --- | --- |
| Commit observation | Session, repository and commit identifiers |
| Claude Code and Codex telemetry | Edit arguments and patch text even with transcripts off. |
| Transcripts | Applied and removed text, text around deletions, file contents and refused proposals |
| Gateway | Full prompts and responses |

Before storage, Claude Code and Codex Translators remove account email and
account IDs but keep explicit user IDs. Basic redaction replaces recognized
credentials and can miss secrets. Sediment keeps edit input and patch text even
when a decision and its result never match. For Codex shell commands that aren't
patches, it keeps identifiers and drops the command text and output.

Protect Mirrors, exports and [sender buffers](capture/local.md#preserve-prepared-payloads-through-outages)
separately. The optional SQLite buffer holds unredacted requests unless you
set `SEDIMENT_DELIVERY_REDACT=1`.

## Network and trust boundaries

[Credentials](operate/security.md#separate-the-credentials) control who
can send, read or retrieve evidence. Agent retrieval stays within granted
Sessions. Reports and evidence reads share limited [API capacity](operate/security.md#bound-api-work).

Sediment sends no analytics. Installation can download dependencies and
PostgreSQL. Mirrors contact configured Git hosts. Reading evidence makes
no model call. An agent can forward that evidence to its model endpoint.
