# ADR 0019 — Repository identity survives name changes

Status: superseded by [ADR 0031](0031-interned-repository-identities.md)

The [Contract checks](#contract-checks) define the acceptance boundaries for
repository identity across capture, storage, Derivations, and exports.

Amends [ADR 0010](0010-canonical-ci-outcome-facts.md),
[ADR 0013](0013-git-note-observation-facts.md),
[ADR 0014](0014-factual-outcomes-and-training-evidence.md), and
[ADR 0016](0016-bundle-derivation-consistency.md).

## Context

A repository name identifies a location that can change or be reused.
Moving a mirror directory after a GitHub rename leaves immutable Pushes and
Session-to-commit observations with their source names. Matching only the
directory's name loses those relationships. Matching clone URLs can instead
attach a different repository's observation after the original name is reused.
Equal commit SHAs and shared Git history cannot distinguish forks.

Changing observation attachment alone also breaks the canonical contract.
A Rollout can carry an old-name observation beside a new-name commit while
bundle validation and RLVR still require literal repository equality.
Repository qualification needs one owner across capture, Derivations,
reports, and exports.

## Decision

Decision: capture provider repository identity on repository-bearing Facts,
store immutable Repository rename Facts, and resolve repository qualification
through one pure owner. Preserve every captured repository name. Do not infer
identity from clone URLs, mirror directories, commit SHAs, or Session IDs.

### Captured identity and rename receipts

Repository identity is `(org_id, repository_provider, repository_host,
repository_id)`. The provider ID identifies one repository lifetime within a
forge instance. The organization remains the deployment tenancy boundary.
The configured forge host supplies the instance namespace. That host is
`SEDIMENT_GITHUB_HOST`. It defaults to `github.com`. The API reads it when
the process starts. A clone URL or request Host header can't supply it.

Push, CIOutcome, SessionCommitObservation, PullRequestMerge, and
PullRequestRevision require the flat fields `repository_provider`,
`repository_host`, and `repository_id`. PR Facts also require an independent
`head_repository_*` triple. A fork's head identity never inherits the target
identity. CI provider and repository provider remain distinct concepts.

The Fact schema owns validated provider, host, repository ID, and required
repository-name types. GitHub capture reads the repository ID from the signed
payload and fails soft with a counted skip (`repository_identity_absent` or
`repository_identity_invalid`) when the ID is missing or malformed.
Vendor-neutral CI (`POST /ingest/ci`) requires the complete identity triple at
the HTTP boundary as an assertion by its authenticated sender, like its
provider and run identity. Local `sediment stamp` reads
`sediment.repositoryProvider`, `sediment.repositoryHost`, and
`sediment.repositoryId` from Git configuration and skips with
`stamp_repository_identity_unresolved` when absent.

A RepositoryRename Fact records its own ID, organization, required identity
triple, old and new normalized repository names, optional source event ID,
optional occurrence time, and capture time. It contains no raw webhook body.
The GitHub rename payload supplies no reliable occurrence timestamp for this
contract, so that value remains absent. Repository update time and webhook
arrival order do not substitute for occurrence time.

The rename route stores the Fact even when mirrors are disabled. Its receipt
names the retained Fact. Storage failure returns a retryable response before
any success acknowledgment. Mirror availability does not determine whether
the rename happened.

### Storage and historical evidence

PostgreSQL remains the deduplication authority. Push, observation, and PR
UNIQUE indexes use `(org_id, repository_provider, repository_host,
repository_id, ...)` instead of the repository name. CI run identity retains
provider, run, and attempt semantics within the forge-instance namespace. A
conflicting repository claim for the same run is an identity conflict, not
another successful run receipt.

Repository rename delivery IDs deduplicate within organization and forge
instance. A missing provider delivery ID is keyless. A conflicting retained
primary or natural key can't return a foreign identity or silently accept a
different rename edge. Repeated receipts preserve the first captured Fact and
its time. Push-anchored Session observations require their exact retained
source Push to agree on organization and repository identity; local
`local-post-commit:` observations carry their own captured repository identity.

Alembic revision `0010_repository_identity` added the nullable identity columns
and paired partial indexes for the transition period. Revision
`0016_require_repository_identity` is forward-only: it verifies that zero
legacy rows (`schema_version = 1` or null repository identity columns) exist
across `pushes`, `ci_outcomes`, `pull_request_merges`,
`pull_request_revisions`, and `session_commit_observations`, failing with
`MigrationError` and per-table counts if any remain. When clean, it enforces
`NOT NULL` on every repository identity column, restricts `schema_version = 2`,
and replaces the paired partial UNIQUE indexes with single canonical UNIQUE
indexes. Neither migration infers identity from names, URLs, raw payloads, or
provider queries. Tightening the five repository-scoped Fact models and
downstream derived artifacts and training rows bumped 23 canonical JSON Schema
versions while keeping all earlier published `v*.json` schemas immutable under
ADR 0015.

Repository identity projections and rename Facts obey the same organization,
quarantine, repeatable-read snapshot, and inclusive capture boundary as their
consumers. Capture time controls evidence availability; it does not order
renames or CI attempts.

[ADR 0024](0024-targeted-commit-investigations.md) permits compact source witnesses
for commit investigations while preserving complete names, claims, and queried
source identity. Complete bundle and report populations retain this contract.

### One pure repository resolver

The shared resolver consumes captured identity projections, rename Facts,
organization, and an aware `as_of`. It uses no network, mutable Git
configuration, or wall-clock time. All repository/commit and repository/PR
joins use its qualified keys, including CI resolution, Attribution,
observation binding, abandonment, merge retention, Recovery, canonical
assembly, and operational consumers.

CI consumers qualify the complete eligible run population before selecting
commits or cohort artifacts. The shared CI owner retains original outcomes
from identity-consistent runs, including non-verdicts and suspected flakes.
Conflicting runs contribute counted absence instead of a clean partial lineage.
Preloaded consumers declare their complete CI population separately from the
selected commits. The bundle validator rejects conflicts visible across its
carried CI Facts; it cannot discover an omitted external run sibling.

Equal captured provider identities establish repository equality even if a
rename receipt is missing. Different identities remain distinct when names
or Git objects coincide. A rename receipt establishes the named transition.
`RepositoryKey` is a single canonical key carrying `(org_id, identity)`; the
retired dual-mode `LegacyRepositoryKey` branch and slug-only fallback joins are
removed. Missing or unresolved identity declines visibly under closed skip
reasons and can't prove abandonment, CI failure, or failure to merge. Direct
Decision, usage, and Edit retention measurements remain available.

The derived repository label is the smallest normalized name in the complete
eligible evidence for that identity. It is a representative label, not a
claim about the provider's latest name. The resolver can expose the observed
names alongside it. Captured Facts retain their own names unchanged.

### Mirrors and source limits

Mirrors and locks use stable provider identity under the `repositories-v1`
namespace (`repositories-v1/<org>/<provider>/<host>/<repository_id>`). A rename
doesn't move that directory, and slug-based mirror wrappers (`open`, `rename`,
`remove`) are retired. Derivations read mirrors through `open_repository(key)`
without fetching and record refs under the resolved `RepositoryKey`.

A stable path does not authenticate what a remote URL serves. Git transport
does not return a GitHub repository ID. Capture declines a known competing
lifetime or unresolved source before refreshing refs or creating observations.
Valid Push and rename Facts remain stored, and the refusal is counted.

An unobserved deletion, transfer, or name reuse between the signed source
receipt and Git fetch remains a substrate limit. If live acceptance requires
detecting that case, a bounded capture-side provider metadata check and
staged ref publication are a separate dependency. This decision does not add
a provider registry, online verification service, or metadata credential.
It does not claim that path names prove remote authenticity.

### Offline bundle proof

Bundle v4 retains the four v3 files and adds
`repository_identities.jsonl` and `repository_renames.jsonl`.
The first contains frozen source-Fact identity projections, including absent
identities and both PR repository roles. The second contains full rename
Facts. Both populations cover the complete visible organization through
`as_of`, independent of the artifact cohort. Each has a 50,000-row cap;
an over-limit read refuses the bundle instead of truncating evidence.

The manifest declares both populations, exact counts, byte sizes, hashes,
and the repository resolver version. Existing lossless record encoding,
Inference call identity evidence, staged publication, and partial-artifact
rules remain. Versions 1–3 require recomputation; they cannot be upgraded by
inventing identities.

The public validator constructs the shared resolver and verifies carried
Facts, source-Push anchors, organization, Session, qualified commit, capture
boundary, and exact identity copies. It runs before publication, after read,
and before in-memory bundle training. A different captured name is valid
only when the identity evidence proves the relationship. The validator never
rewrites a Fact to make the relationship fit.

The bundle proves internal consistency against a producer-declared population.
It cannot authenticate an external producer, discover an intentionally omitted
Fact, or prove external Git authenticity or historical quarantine state.

## Consequences

Repository qualification stays consistent through canonical artifacts, reports,
and every training target. Training rows retain the selected repository
identity and observation metadata. Existing recipe eligibility, categorical
labels, CI reliability, and numeric Reward rules remain unchanged.

Every `RepositoryKey` carries organization, provider, host, and provider
repository ID, so multi-forge namespaces are isolated without a slug-only
fallback path. Deployments with pre-identity rows (`schema_version = 1` or null
identity columns) must archive or backfill verified provider IDs before
applying migration `0016_require_repository_identity`; see
[Start fresh for migration 0018](../operate/maintain.md#start-fresh-for-migrations-0018-through-0020).
The implementation demonstrates both valid rename continuity and counted
refusal across forks, reused names, historical boundaries, and offline exports.

## Contract checks

These checks follow repository evidence through public boundaries. Positive
cases preserve original source IDs. Negative cases refuse publication or expose
counted absence; they do not substitute a name, URL, or shared Git object.

| Boundary | Executable acceptance |
| --- | --- |
| Capture and storage | `packages/core/tests/test_repository_identity_store.py` and `apps/api/tests/test_repository_identity_ingest.py`: signed identity and rename receipts, retained duplicates, source contradictions, migration, quarantine, and source boundaries. |
| Resolution and mirrors | `packages/derive/tests/test_repository_identity_resolution.py`, `test_repository_identity_mirrors.py`, and `test_repository_identity_joins.py`: shuffled evidence, forks and reused names, stable mirror keys, unsafe refresh refusal, and exact source observations. |
| Factual Derivations | `packages/derive/tests/test_repository_identity_factual_derivations.py`: Recovery, abandonment, and merge retention preserve identity, historical boundaries, and independent pull-request head evidence. |
| Canonical artifacts and training | `packages/export/tests/test_identity_export_review_regressions.py`, `test_assembly_complete_ci_lineage.py`, and `test_derived_bundle_io.py`: renamed evidence, complete CI attempts, original observation IDs, counted source loss, every training target, and rehashed bundle contradictions. |
| Reports and investigation | `packages/export/tests/test_repository_identity_model_reports.py`, `test_repository_identity_lifecycle_reports.py`, and `apps/api/tests/test_repository_identity_queries.py`: separate lifetimes, qualified CI populations, cohorts, cursors, quarantine, and direct Decision counts. |
| Diagnostics and simulation | [test_repository_identity_diagnostics.py](https://github.com/sediment-ai/sediment/blob/c81d97eccfa188ad465a5cf35efff01fc6f4d1a8/packages/export/tests/test_repository_identity_diagnostics.py) and `test_repository_identity_assembly.py`: CI, Confidence, and recipe counts reuse complete identity evidence through later Developer decisions. `sim/tests/test_scenarios.py` retains its pinned scenario totals while using identified mirrors and consumer context. |
| Publication and installation | `scripts/tests/test_canonical_json_schemas.py` preserves prior contracts. `scripts/release_rehearsal.py`, required in CI and the tag workflow, builds and installs all distributions, then exercises signed rename capture, Git observations, authenticated reports and commit inspection, bundle v4, training identity, and rehashed tamper refusal. `scripts/tests/test_release_rehearsal.py` checks its acceptance validators and failure paths. |

The installed rehearsal uses an owned PostgreSQL database, local Git, and declared
synthetic source inputs. It does not certify live pi, Cursor, Codex, gateway, or
forge interoperability. Enrolled source capture requires deployment verification.
