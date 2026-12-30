# ADR 0032 — Fact clocks, verified sources and native JSON

Status: accepted

Supersedes [ADR 0013](0013-git-note-observation-facts.md) and
[ADR 0015](0015-lossless-values-and-bundle-v2.md). Amends
[ADR 0010](0010-canonical-ci-outcome-facts.md),
[ADR 0012](0012-postgresql-fact-store.md),
[ADR 0018](0018-static-credential-authorities.md),
[ADR 0021](0021-bounded-evidence-access.md),
[ADR 0024](0024-targeted-commit-investigations.md) and
[ADR 0029](0029-compute-allocation-facts.md).

## Context

Four gaps made stored evidence harder to trust than the evidence itself:

- Facts mixed two clocks. An `as_of` read filtered Inference calls by when the
  gateway saw them, not by when Sediment received them. A late delivery could
  change an earlier result.
- The API verified who sent a claim, then dropped the answer. A signed delivery
  and an integration's report of one CI attempt collapsed into the first to arrive.
- A Session-to-commit observation pointed at a Push. Local commits have none, so
  capture invented one: `local-post-commit:<sha>`.
- Message content was JSON inside `TEXT`, to keep NUL, unpaired surrogates and
  `NaN`. PostgreSQL couldn't read a part without the whole column, seven `CHECK`
  constraints were gone, and a custom encoder bounded memory instead.

## Decision

### Two clocks

Every Fact has `captured_at`, the server's receipt time. It is the only clock
that decides what an `as_of` read can see. Attribution and reports exclude Facts
received after the cutoff before applying read limits, joining decisions or
scoring candidates. A Fact received exactly at the cutoff is visible.

Every Fact has `occurred_at`, the time that the source documents for the event.
It is null when the source documents none, and capture never fills it from another
clock. Edits and Compute allocations still require it. Native decisions can omit it.

An Inference call also keeps `observed_at`, the gateway's clock. It orders calls
and bounds cohorts and lookback windows. LiteLLM's `endTime` supplies its
`occurred_at`. GitHub's `merged_at` supplies the occurrence time of a merge.

### Persist the verified source

`attestation` stores the `AttestationSource` that the API verified on CI outcomes,
Compute allocations, Session-to-commit observations and
[Tool-call observations](0033-split-tool-call-facts.md). The store stamps it over
whatever the payload claims. Without an explicit source from the writer, the
store always stamps `client_self_asserted`, even for offline writes.

The source is part of each natural key, so independent sources keep separate rows
and a retry from one source collapses.

| Same key, same source | Result |
| --- | --- |
| Same content | Duplicate; the first row wins. |
| Different content | Identity conflict; HTTP 409 on the CI route. |

| Same CI attempt, different sources | Result |
| --- | --- |
| They agree | One resolved verdict that cites every receipt. |
| They disagree | `conflicting_run_identity`; no verdict. An exact lookup returns `contradictory_ci_receipts`. |

An exact lookup rejects conflicting workflow IDs, names or paths. A missing
value doesn't contradict a known one.

A CI key includes `ci_instance_host`, the CI system's own host, which can differ
from the forge. `pr_numbers` replaces `pr_number`, because one run can serve
several pull requests. Absent key values compare as equal (`NULLS NOT DISTINCT`).

`allocation_seq` orders Compute resizes that share an instant. When any tied
allocation lacks one, the final allocation stays ambiguous.

### An observation proves its own edge

`SessionCommitObservation` drops `source_push_id`. Its own repository identity and
commit prove the edge, and `attestation` records who said so. Matching a commit
filters by organization, repository and commit, and keeps the Session grant,
Quarantine and `as_of` checks. A Push neither proves nor withdraws the edge.
Attribution keeps `source_push_id`, which names the Push it scored.

These rules from ADR 0013 stay: the local `post-commit` hook sends observations
through the [ADR 0017](0017-sender-transport-replay.md) buffer and always exits 0,
redelivery never changes the first receipt, and the wire value `git_notes` keeps
its name.

### Say what a Push covers

`Push.commit_shas` holds the commits that the forge listed, in order, in the
`push_commits` table. `commit_coverage` says whether that list is `complete`,
`partial` or `unknown`, beside any `declared_commit_count`. A composite foreign key
ties each row to its Push, repository and organization. The rows are written only
with a newly stored Push, in its transaction.

An absent commit proves nothing unless coverage is `complete`. No Derivation
narrows a Push to this list. GitHub reports ordered commit IDs and sometimes a total in `size`.
An intact list below the [2,048-entry limit](https://docs.github.com/en/webhooks/webhook-events-and-payloads#push)
is complete when it names the pushed head and any declared total agrees.
An empty list is complete only with a declared total of zero. A larger total proves partial
coverage. At the cap, even an equal total leaves coverage unknown. Missing,
malformed or contradictory evidence cannot establish completeness. `before_sha` is null when the push created the branch.

### Native `TEXT` and `JSON`

Messages and `raw` are PostgreSQL `JSON`. Descriptive scalars are native `TEXT`
with their `CHECK` constraints restored. `JSON` keeps key order and number
spelling. `JSONB` reorders keys and rewrites `1e2` as `100`, which would change a
tool-argument target. PostgreSQL extracts a selected evidence part, so a small part
no longer costs its whole column.

`inference_calls` stores each content column's length in a generated column.
Capacity checks read the length without decompressing the content.

### Reject bad identities, repair described content

A join key that contains NUL or an unpaired surrogate is rejected. Repository
names and forge hosts must be ASCII before lowercasing, because lowercasing maps
some other letters to ASCII. Python, PostgreSQL and TypeScript trim identities of
space, tab, line feed and carriage return only.

Described content keeps the Fact and changes the smallest value:

| Captured value | Stored value |
| --- | --- |
| Recognized credential | `[REDACTED_CREDENTIAL]` |
| NUL or unpaired surrogate | U+FFFD |
| `NaN`, infinity or an integer over 14,000 bits | `null` |

Object keys follow the same rules. When two keys would collide, the changed key
gains another U+FFFD, so no sibling is lost.

`ingest_transformations` records the location, operation, closed reason and count
of each change. A location stops at a captured object, because its keys are
content too. It never holds the original value.

Credential detection covers the raw gateway payload and tool values. A credential
found in either is redacted wherever it repeats as a whole line in the Fact,
in time linear in the Fact's size. A credential that contains a line break is redacted where it
was found and doesn't propagate. Neither does a value shorter than eight
characters or a known placeholder such as `not-needed`: a local model server's key
can be `test`, and a message line that says `test` isn't a leak. A real key that
short stays visible where a message repeats it.

### Changed content doesn't train

Two different originals can store equal replacements, and no model wrote a
replacement. A changed message therefore can't supply a prompt key, a replay match
or a target. SFT, DPO, diff-SFT and RLVR decline it as `transformed_content`, and a
Rollout starts a new segment. Redaction counts as a change.

A sender can redact before it buffers
([ADR 0017](0017-sender-transport-replay.md#redaction-before-storage)). The marker is
the only trace. A marker in message or edit content that no earlier entry explains
is recorded as `structured_credential`. Text that quotes the marker is declined too,
because nothing tells the two apart.

An Evidence recipe version could allow changed content. No shipped recipe does, so
recipe versions are unchanged. A change in `raw` declines nothing.

### Bundles and responses

[Bundle v7](../../packages/export/sediment_export/derived_bundle.py) carries the new
Fact shapes. Bundle v8 later changed them for typed call references
([ADR 0030](0030-scoped-training-evidence.md#offline-contract)). Its `sediment-record-json-v1` encoding is unchanged: each line is
strict JSON with one `record_json` field that holds the serialized record. Checksums
cover the exact file bytes, and one semantic validator runs before a write and after
a read. [ADR 0016](0016-bundle-derivation-consistency.md) owns its layout.

Trainer mapping still rejects non-finite numbers and unpaired surrogates in emitted
values, because a bundle or an offline caller can supply them.

### Require a fresh database

Existing rows have no receipt time, verified source or change audit, and nothing
can recover them. Migration `0019_fact_clocks_attestation` refuses a database that
holds Facts, Sessions or Quarantine records, and changes nothing.

## Rejected alternatives

- **An `observation_origin` enum.** It repeats `attestation`.
- **Copying `observed_at` into `captured_at`.** It would claim a receipt that nobody
  recorded.
- **Dropping a Fact with one bad value.** Its valid siblings are still evidence.
- **Training on redacted content by default.** It teaches a model to write the
  marker, and it pairs prompts that differed.

## Consequences

- A late delivery never changes an earlier `as_of` result.
- Corpora with many recognized credentials lose training rows. The skip count shows
  how many.
- Clients must send `pr_numbers`, and must stop sending `source_push_id`.
- A CI lookup can return a conflict that first-write-wins used to hide.

## Version ownership

Each algorithm owner supplies its implementation default to direct calls,
embedded policies, default factories, bundle construction, and validation.
Caller-supplied policy labels stamp the running implementation; they don't
select historical code. The policy digest identifies resolved knobs, while
implementation versions identify algorithms. Neither replaces the other.
Values live with these owners rather than in a second documentation registry.

| Owner | Propagation and independent meaning |
|---|---|
| [Attribution policy](../../packages/derive/sediment_derive/attribution.py) | Direct Attribution, Recovery enrichment, canonical assembly, Rollouts, diagnostics, report Provenance, Derivation policy, and bundle implementation map |
| [Attributed completion policy](../../packages/export/sediment_export/attributed_completions.py) | Public assembly, DPO/SFT/diff-SFT evidence, reports, bundle builder, and validator |
| [Rollout policy](../../packages/derive/sediment_derive/rollout.py) | Direct calls, default factories, RLVR, bundle construction, and validation consume the owner's implementation version |
| [Recovery policy](../../packages/derive/sediment_derive/recovery.py) | Direct Recovery, CLI export/yield, and exported row Provenance |
| [Abandonment policy](../../packages/derive/sediment_derive/abandonment.py) | Session status, assembly, lifecycle, bounded service, and bundle implementation map |
| [Merge-retention policy](../../packages/derive/sediment_derive/merge_retention.py) | Direct membership and retention, reports, and lifecycle retention Provenance |
| [Lifecycle policy](../../packages/export/sediment_export/accepted_work_lifecycle.py) and [outcome-report policy](../../packages/export/sediment_export/outcome_report.py) | Direct builders, generators, CLI, and HTTP paths retain their own version plus distinct upstream Provenance fields |
| [CI resolution](../../packages/derive/sediment_derive/ci_resolution.py), [label Confidence](../../packages/export/sediment_export/label_confidence.py), [Fate](../../packages/derive/sediment_derive/survival.py), and [Attribution share](../../packages/derive/sediment_derive/attribution_share.py) | Each algorithm owns its default. An upstream change doesn't imply unrelated tuning. Label Confidence's [Provenance gap](https://github.com/sediment-ai/sediment/blob/6baedda720ad7ae8f328a1f26c50a5ff64b7dcde/docs/agents/exports-and-stats.md#the-confidence-ladder-label_confidencepy) remains explicit. |
| [Evidence recipe owners](0014-factual-outcomes-and-training-evidence.md#evidence-recipes-and-exact-metadata) | Recipe versions describe evidence eligibility independently of schema shape. Adding source metadata doesn't introduce an observed-only requirement. |
| [DPO policy](../../packages/export/sediment_export/dpo.py), [SFT policy](../../packages/export/sediment_export/sft.py), and [mirror policy](../../packages/derive/sediment_derive/mirror.py) | These policies lack an independent implementation-version field. Changes describe this stamp gap in release notes; they don't invent an unsupported field. |
| [Derivation policy and bundle implementation map](../../packages/export/sediment_export/derived_bundle.py) | Policy schema versions describe keys and knob meaning; the digest covers resolved knobs. Bundle implementation constraints consume algorithm owners independently of caller labels. |
| [Fact models](../../packages/core/sediment_core/models.py) and [Alembic revisions](../../packages/core/sediment_core/alembic/versions/) | Fact payload versions and physical migration revisions are separate. Fact tables hold no constant version column; each JSON Schema `$id` names its version. |
| [Schema registry](../../packages/export/sediment_export/schema_contracts.py), [row identities](../../packages/export/sediment_export/schema_identity.py), owning classes, and [generator](../../scripts/gen_schema_docs.py) | Changed shape, defaults, constraints, or nested definitions require the affected schema successors. Published ID/version pairs remain immutable, including inactive schemas absent from the active catalog. |
| [Bundle owner](../../packages/export/sediment_export/derived_bundle.py) and [ADR 0016](0016-bundle-derivation-consistency.md) | Container and record-encoding versions remain separate from algorithms, recipes, and Fact payloads. ADR 0016 owns the layout and derived-claim validation. The record encoding is unchanged. |

The [schema closure test](../../scripts/tests/test_canonical_json_schemas.py)
`test_foundation_policy_owners_match_the_published_schema_closure` checks owner
defaults, caller labels, bundle implementation constraints, and published nested
policy defaults. The [schema generator](../../scripts/gen_schema_docs.py) checks
freshness and compatibility against every versioned schema at the selected base,
including inactive published files. A generated-document check alone doesn't
establish compatibility. Algorithm versions can't decrease or identify different
behavior under the same version.

## Contract checks

| Boundary | Runnable checks |
| --- | --- |
| Constraints, JSON, attestation, clocks and Push coverage | [Storage contract tests](../../packages/core/tests/test_fact_contract_storage.py) |
| Every column and Fact field | [Scalar representation tests](../../packages/core/tests/test_scalar_representation.py) |
| Changes to captured content | [Redaction tests](../../packages/core/tests/test_redaction.py) |
| Refusal of a populated database | [Migration tests](../../packages/core/tests/test_postgres_migrations.py) |
| Role grants | [Role tests](../../packages/core/tests/test_postgres_roles.py) |
| Evidence through training rows | [Ontology contract tests](../../packages/export/tests/test_ontology_contract.py) and [trainer tests](../../packages/export/tests/test_trainer.py) |
| Bundle bytes and relationships | [Bundle I/O tests](../../packages/export/tests/test_derived_bundle_io.py) |
| Version and schema closure | [Schema tests](../../scripts/tests/test_canonical_json_schemas.py) |
