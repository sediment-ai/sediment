# Changelog

## Unreleased

### Breaking changes

- Report unavailable statistics as `null` instead of zero. In
  `sediment report model --json` and `GET /v1/reports/model-outcomes`, a rate
  and its interval are `null` without trials, and `mean_similarity` is `null`
  without attributed work. The HTTP envelope for model outcomes uses
  `schema_version` 2 and `OutcomeReportPolicy` advances to v7. Accepted-work
  lifecycle stays at `schema_version` 1. `wilson_score_interval` returns `None`
  for zero trials (#616).
- Withhold the p-value and interval from a model comparison when the models
  share commits, or when several attributed calls land on one commit. Sample
  sizes and measured rates remain, and `insufficient_reason` says why. An
  interval that would have zero width is also `null`, and Wald intervals for
  proportion differences clip to `[-1, 1]`. `compare_models` requires
  consistent commit evidence for both models. A model's Attribution interval
  is unavailable when calls share a commit or repository qualification fails.
  Equal all-pass or all-fail populations have no z-test. Comparisons preserve
  small normal-tail probabilities, validate canonical model names and return
  structured HTTP 422 errors for invalid selectors and report bounds (#616).
- Rebuild training bundles from Facts for bundle v11. The manifest records
  edit retention scorer v3 and Attributed completion Policy v8. Curated SFT
  and diff-SFT require complete derived evidence for retention eligibility.
  Partial and vendor scores carry their own source label and can only lower
  label confidence. Edit retention schema v2 and Attributed completion schema
  v10 add `partial_edit_observation` (#613).
- Lifecycle report v6 counts conflicting snapshots and unknown edits. Fate
  Policy v4 requires proof of file presence for empty writes. Multipart
  scores require all parts from one visible reading (#613).
- Re-export Recovery rows (v5), RLVR tasks (v7), RLVR rollouts (v10), and
  derived bundles (v10). Attributed completions (schema v9) and Rollouts
  (schema v10) retain CI disputes through replay. Both derivations use
  Policy v7. Derived
  artifact contracts advance to `CIResolution` v5, `WorkflowCIResolution` v4
  (renamed from `CIWorkflowResolution`), `RecoverySample` v5 (adds `provider`,
  `ci_instance_host`, and `workflow_id`), and `accepted-work-lifecycle` v5
  (workflow strata use JSON arrays and exclude name-only workflows). CI
  Provenance includes the commit verdict Policy. Recovery follows Git ancestry
  per workflow even when sibling checks disagree, replacing `same_commit` with
  `workflow_conflict` and `source_time_conflict`. Mixed
  verdicts still leave the commit unresolved by default. `FactStore.report_ci_counts`
  is removed in favor of `sediment_derive.ci_resolution.report_ci_counts`, and
  `CIResolutionResult.skipped` is now a read-only `dict` over disjoint unit
  counters. No migration is needed for this change (#601).

- Start with a fresh PostgreSQL 17 database for `0022_capture_evidence`.
  Gateway calls separate fleet agents from users and upstream responses from
  gateway IDs. Malformed arguments retain their wire values and counts.
  Rebuild bundles and update RLVR consumers for v9 (#599).
- Stop removing Sediment blocks from `prepare-commit-msg` and `pre-push` hooks on
  install and uninstall. If you still have one from before 1.0, delete it by hand
  (#600).
- Capture Copilot survival scores without generating decisions. Route split
  Claude and Codex tool exports to the same worker. Capture now recognizes
  shell-wrapped Codex patches across exports (#577, #599).
- Capture ordered Push commits with explicit coverage. Configure additional
  GitHub hosts with distinct signing secrets. Preserve deletion context on
  both applied and rejected edits (#599).

- Migration `0021_typed_call_refs` needs a fresh PostgreSQL 17 database. It
  refuses a database that holds Facts and changes nothing. Upgrade the server and
  capture clients together. See
  [Start fresh for migrations 0018 through 0022](docs/operate/maintain.md#start-fresh-for-migrations-0018-through-0022)
  (#597).
- Replace `call_id` with `call_ref_kind` and `call_ref_id` on Developer decisions,
  Edit observations and Rejected edits. The kind is `model_call` or `tool_call`.
  A reference attaches only within its Session and namespace, so equal IDs in two
  Sessions no longer drop both decisions (#597).
- Replace `accepted` and `explicit` on Developer decisions with `verdict_kind`,
  which separates human choices, automatic applies, policy denials and classifier
  denials. `file_path`, `tool_name` and `occurred_at` are `null` when unknown
  (#597).
- Remove `edit_retention_score` and `observation_delay_ms` from Developer
  decisions. Attributed completions list derived scores in `edit_retentions`.
  Copilot scores are Vendor retention observations (#597).
- Require `operation` on Edit observations and Rejected edits (#597).
- Accept only `litellm` as a gateway provider. `POST /ingest/gateway` returns 422
  for another one (#597).
- Bundles use v8 and drop `unique_alias_owners`. Changed Fact, Attributed
  completion, Rollout, RLVR and bundle schemas have new major versions; earlier
  versions stay published (#597).
- Migration `0020_session_identity` requires an empty PostgreSQL 17 database.
  It removes stored Session summaries and runtime update grants. Session reads
  now derive user conflicts and receipt bounds from visible Facts, including
  Session-to-commit observations. Sessions without visible Facts disappear
  from inventory, dossiers and context. Use `as_of` to bound a dossier by
  receipt time. See [Start fresh](docs/operate/maintain.md#start-fresh-for-migrations-0018-through-0022)
  (#596).
- Migration `0019_fact_clocks_attestation` needs a fresh PostgreSQL 17 database.
  It refuses a database that holds Facts and changes nothing. See
  [Start fresh for migrations 0018 through 0022](docs/operate/maintain.md#start-fresh-for-migrations-0018-through-0022)
  (#598).
- Decline content that capture redacted or repaired from SFT, DPO, diff-SFT and
  RLVR as `transformed_content`. Such a message also starts a new Rollout segment
  (#598).
- Replace `CIOutcome.pr_number` with `pr_numbers`. `POST /ingest/ci` accepts
  `pr_numbers`, `ci_instance_host` and `occurred_at` (#598).
- Remove `source_push_id` from Session-to-commit observations and from
  `commit_match` responses. Update pi clients with the server (#598).
- Rename `VerifiedSource` to `AttestationSource`. Add `captured_at`,
  `occurred_at`, `attestation` and `ingest_transformations` to Fact schemas.
  Bundles use v7. Changed Fact, Rollout, RLVR and bundle schemas have new major
  versions; earlier versions stay published (#598).
- `Push.before_sha` is `null` for a new branch, instead of zeros (#598).
- Reject non-ASCII repository names and forge hosts. Trim only ASCII whitespace
  from identities (#598).
- Migration `0018_repository_interning` needs a fresh PostgreSQL 17 database. It
  refuses a database that holds Facts and changes nothing. See
  [Start fresh for migrations 0018 through 0022](docs/operate/maintain.md#start-fresh-for-migrations-0018-through-0022)
  (#595).
- `Push.repo` and `CIOutcome.repo` are `null` when the source sent no name,
  instead of `""`. `POST /ingest/ci` and the Python models reject an empty name
  (#595).
- Pull request Facts can have a null head repository. Bundles use v6. Push, CI
  outcome, pull request, Attributed completion, Rollout, RLVR and repository
  evidence schemas have new major versions; earlier versions stay published
  (#595).

### Changed

- Add unique commit counts, commit overlap and an exact paired McNemar
  comparison to `sediment report model --compare`. Pass `model_a` and `model_b`
  to `GET /v1/reports/model-outcomes` for the same comparison. Publish
  `ModelOutcomeReport` and `ModelComparison` schemas at v1. Compute comparisons
  also carry `insufficient_reason`. See
  [Read the comparison](docs/operate/measure-agent-work.md#read-the-comparison)
  (#616).
- Preserve edit part counts and file presence across retries. Decline conflicting
  pi results and omit external counts across uncovered MultiEdit windows.
  Redact repeated credentials from encoded tool results and audit redaction
  even when a marker exceeds an edit field limit (#600).
- Keep a buffered gateway payload when tool output holds JSON with repeated names
  or non-finite numbers. Never replace applied or observed text with a bare
  redaction marker. Verify deletion context at the start and end of a file (#600).
- New senders request `retryable_skips` with `Sediment-Events-Receipt: 2`. Older
  clients keep receiving the three-field receipt during upgrades (#600).
- Drop a buffered events batch after one attempt when the server rejects every
  event for good, instead of retrying it for 24 hours. Replay output counts it
  under `declined` (#600).
- Buffer Cursor decisions when `SEDIMENT_DELIVERY_DIR` is set (#600).
- Set `SEDIMENT_DELIVERY_REDACT=1` to replace recognized credentials before a
  payload reaches the sender buffer. The server records a sender's redaction marker
  as changed content, so training declines it (#600).
- Send `removed_text` for Claude Code, Codex and pi edits, and record an edit that
  only removes text as a `delete`. Deletions carry up to 4 KiB of context on each
  side. Claude Code verifies complete context against both file readings and
  skips empty writes when the file is missing (#600).
- Send one Rejected edit for each refused MultiEdit part, and one Edit observation
  for each span of a pi `edit` call (#600).
- Count external lines from file hashes read after each Claude Code edit, instead of
  predicting the result. Run `sediment install --transcripts` again to add the
  `PostToolUse` hook. Until then, observations have no external line counts (#600).
- Run the pi extension on Node 22.20 and every later release. Attribute relative and
  Windows edit paths to the edited repository (#600).
- Accept any provider name in `sediment.repositoryProvider` and let the server
  decide. `sediment doctor` reports an unsupported one (#600).
- Enforce pytest quality gates for agent-written tests: enable a clean Ruff
  `PT` subset, add `scripts/check_test_quality.py`, run parallel CI shards with
  `--dist=worksteal`, move the multi-minute scoped-export case onto the serial
  shard, and select only changed `test_*.py` modules on narrow pull requests
  while keeping the full matrix on main (#639).
- Deduplicate client Facts by the producer's event ID, then by the fields that
  name one occurrence. Keep every other Fact. A reused event ID with different
  content counts as `source_event_conflict`
  ([ADR 0003](docs/adr/0003-database-enforced-fact-identity.md)) (#597).
- Keep every dated reading of an edited file, and score the latest one. Accept
  removed text and bounded context on Edit observations, and several parts of one
  refused call (#597).
- Record a Cursor decision without a time or path, because Cursor supplies
  neither (#597).
- Count decisions with a missing, unsupported, unmatched or ambiguous call
  reference separately (#597).
- Filter every `as_of` read by server receipt time, so a late delivery never
  changes an earlier result or counts against its read limits
  ([ADR 0032](docs/adr/0032-fact-clocks-attestation-and-native-json.md)) (#598).
- Store the verified source of CI outcomes, Compute allocations and
  Session-to-commit observations. Keep signed and integration receipts of one CI
  attempt. When they disagree, including on workflow identity, supply no verdict
  (#598).
- Redact credentials from gateway metadata when they recur as whole lines in
  messages. Exclude affected messages from training. Keys shorter than eight
  characters and known placeholders are redacted only in their own field (#598).
- Store messages and raw payloads as PostgreSQL `JSON`, and extract evidence parts
  in the database. A small part no longer counts its whole column against the
  fetch limit (#598).
- Record a Push's listed commits and their coverage. GitHub capture reports
  `unknown` until it parses the list (#598).
- Order Compute resizes that share an instant by `allocation_seq` (#598).
- Store each Repository identity once per organization in `repositories`, and
  reference it from repository-scoped Facts
  ([ADR 0031](docs/adr/0031-interned-repository-identities.md)) (#595).
- Name a repository by where its renames end, not by the first name in the
  alphabet. When the evidence can't settle the name, Sediment logs the ambiguity.
  Joins and scores don't change (#595).
- Remove the 50,000-row repository evidence cap. Queries, Mirror refreshes,
  scoped reports and bundles read only the repositories they need. CI queries no
  longer return `repository_evidence_limit` (#595).
- **Breaking** (#612). Give each `SEDIMENT_INGEST_TOKENS` entry a `scope`
  and `token`. Re-enroll clients with `login --capture`. The legacy bearer
  key is client-only. Set `SEDIMENT_GATEWAY_INGEST_TOKEN` for LiteLLM.
  Operator credentials only read. The API verifies each write's source
  and checks signed GitHub URLs against the configured forge host.
- Rename `SEDIMENT_OTLP_ENDPOINT` to `SEDIMENT_EVENTS_ENDPOINT` for first-party
  native `/v1/events` clients, remove `/v1/logs` URL rewriting, and remove the
  retired first-party OTLP HTTP `409` guard on `POST /v1/logs` (#594).
- Include `compute_allocation` events in Session dossier timelines and
  `omitted_events`, remove retired inferred-Attribution fields from
  `AttributedCommitSummary`, allow extensible timeline event types in
  `sediment doctor`, and add `claude-code` to `sediment doctor --agent` (#594).
- Remove the retired `UNKNOWN_USER_ID` sentinel from `sediment_core` (#594).

### Fixed

- Skip invalid edit context without losing valid events. Store OTLP decisions
  and vendor scores atomically. Check retries without fetching stored file
  contents (#597).
- Keep decisions from distinct source events and order snapshots by instant
  across clock changes. Reject inconsistent retention evidence in v8 bundles
  (#597).
- Count distinct matching evidence per Session in discovery. Repeated
  conversation history still counts toward scan limits. Keyword policy 2
  separates retrieval tokenization from Attribution. Update the API and pi
  together (#614).
- Propagate known credentials through a Fact in linear time. A credential that
  contains a line break is still redacted where it's found, but no longer
  propagates (#598).
- Keep pull request merges and revisions from deleted forks, which GitHub sends
  with `head.repo: null` (#595).
- Redact credentials in Push clone URLs, including SSH and Git URLs,
  passwords containing `@`, embedded URLs and URLs with control characters.
  Pass the URL to Git only for the fetch and clear previously saved Mirror
  origin URLs on refresh (#594).
- Enforce `UtcRepresentableDatetime` across all 12 Fact models, redact
  credentials in `Push.clone_url`, validate `EditObservationEvent.edit_part_index`
  strictly, bound scoped compute-report Inference call reads by `scope.as_of`,
  read `/v1/facts/session/{session_id}/compatibility-evidence` from one database
  snapshot, stop falling back to `./mirrors` when `SEDIMENT_MIRROR_PATH` is
  unset, and align `x-sediment-session` validation between `shims/pi` and the
  gateway identity resolver (#594).

## 1.2.1 — 2026-12-21

### Performance

- Eliminate worker-pool saturation and HTTP 503 rejections on operational
  model-outcomes reports and mixed read bursts by unifying repository witness
  queries, batching preflight-checked report cursors, consolidating context
  preflight queries, removing quadratic edit-retention sibling scanning,
  caching snapshot-local quarantine revisions, adding a bounded C-JSON fast
  path for evidence encoding, and enabling `psycopg[binary]` (#584, see
  [PERF.md](PERF.md)).
- Reduce repository resolution, SQL round-trip, and JSON encoding work across
  read-only API endpoints while preserving repository evidence limits,
  historical visibility, and HTTP response contracts (see
  [PERF.md](PERF.md)).

### Added

- Contributors can [compare CLI complexity and startup](CONTRIBUTING.md#cli-complexity-and-startup)
  with a Git revision using `uv run python -m scripts.check_cli --base origin/main`.

## 1.2.0 — 2026-12-18

### Fixed

- [Login](docs/capture/local.md) keeps the `SEDIMENT_URL` override warning
  on stderr, including when redirected. Closing stderr no longer sends the
  warning to stdout or causes login to fail after saving credentials.
- [Delivery replay](docs/capture/local.md#preserve-prepared-payloads-through-outages)
  retries brief conflicts with status checks and reports database access
  errors. A failed DNS thread start no longer blocks later sends.
- [Cursor](docs/capture/local.md#cursor) checks each distinct workspace path
  once and stops at the first invalid repository.
- [Inference call reads](docs/architecture.md#facts) can combine 30,000 Fact
  IDs with 50,000 Session IDs without exceeding PostgreSQL's parameter limit.
  Alias lookups and inserts also use array parameters (#551).

### Changed

- The CLI separates [team capture](docs/capture/local.md) from the
  [local demo](docs/quickstart.md). Login can prompt for a missing URL
  in a terminal. Use `--with-token` for unattended login. The demo checks
  both receipts and the Session before reporting success.
- [Command help](docs/reference/cli.md) includes examples and optional
  shell completion. Login, evidence reads and single-Fact Quarantine
  accept named inputs alongside the existing positional forms. Repeating
  a single-value option such as `--server` or `--fact-id` stops the command
  before it reads a token or writes a change.
- [Maintenance previews](docs/operate/maintain.md) identify the organization
  and scope. Mirror previews say `would remove` in text. JSON retains
  `action` and `dry_run`. Model reports explain empty results and show
  counts with denominators in terminals.
- [CLI help](docs/reference/cli.md) groups commands by task, shows a local
  quickstart, and suggests corrections for mistyped commands and reports.
  The CLI loads database and training modules only when needed.
- The CLI checks server responses before displaying Fact counts and commit
  details. Malformed responses produce a short error without printing the
  response body.
- Login and logout replace `~/.sediment/config.json` atomically so a failed
  write keeps the previous credentials intact. They refuse to replace a
  symbolic link.

## 1.1.0 — 2026-12-17

### Training bundle upgrade

Sediment 1.1.0 reads and writes **v5 training bundles only**. The v5
manifest records evidence about unique alias ownership that v4 bundles
lack. Rebuild older bundles from the original Facts before validating
them with 1.1.0. If you only have the bundle, keep the 1.0.0 reader
to inspect it. This change requires no database migration.

See the [v5 bundle contract](docs/exports/training-data.md) for details.

### Changed

- [Training bundles](docs/exports/training-data.md#build-a-bundle) use
  compressed private records and check offline staging capacity before
  publication. The v5 files and training Policies stay unchanged (#522).

- [Scoped training exports](docs/exports/training-data.md#build-a-bundle)
  select complete Sessions and historical witnesses. Rebuild older bundles
  from Facts for the v5 reader. Diagnostic counts cover evaluated evidence (#521).

### Fixed

- [Training exports](docs/exports/training-data.md#build-a-bundle) discard
  private staging if a partial write cannot be rolled back (#536).

- Scoped training selection allows 50,000 Sessions. Session ids use that
  call budget instead of the 30,000 composite-key limit (#521).

- [Enterprise screening](sim/enterprise.md) bounds post-window acknowledgment
  tails, records cancelled dispatch, requires a positive seed SFT control for
  weekly mixed runs, and labels DB-direct background reads (#539).

- Multi-worker qualification budgets the dual-engine connection ceiling,
  records in-process checkout peaks, and documents sticky webhook routing
  for mirrors (#541).

### Added

- Plan a [publication campaign](sim/enterprise.md#publication-campaign)
  offline and rehearse bounded capture and reconciliation locally (#543).

- Opt-in [multi-worker API pools](docs/operate/deploy.md#opt-in-to-multiple-api-processes)
  with `--kill-worker` fault injection, per-process connection ceiling logs,
  and a Compose-safe 3+2 staging example. Defaults stay single-process 5+5
  (`--workers 1` pinned in the image and managed CLI) (#541).

- Measure scheduled capture, concurrent reads, weekly exports and recovery
  with the opt-in [PostgreSQL qualification runner](sim/enterprise.md).
  Run the sender separately with `--isolated` and check repeated
  five-minute trials against an HTTP control (#539).

- Measure Session-local compression, batched reads, recovery and
  sustained capture across checkpoints with the
  [PostgreSQL packing experiment](sim/trace-packing.md) (#525).

- Compare PostgreSQL payload layouts and scoped read costs with the
  [Inference call storage benchmark](sim/inference-storage.md) (#524).

- Check capture, replay and export recovery with the opt-in
  [PostgreSQL reliability qualification](sim/reliability.md) (#528).
- Measure synthetic agent capture, PostgreSQL growth and scoped export
  limits with the [capacity benchmark](sim/capacity.md) (#520).

- Retry unassigned native macOS CI jobs once on main when GitHub confirms
  hosted runner acquisition failed and the required test gate passed (#510).
- CI preflight now checks Python types in selected Derivation modules (#511).

### Fixed

- Scoped model and lifecycle reports now select supporting CI attempts,
  Pushes, repository names and commit observations for the cohort. Reusing
  a scoped context in historical reports preserves eligible CI retries.
  Model share reads baseline Pushes only for current share rows and limits
  the longer scoring window to linked Sessions. Lifecycle skips revision
  mirrors when CI already establishes PR membership (#523). Run
  `sediment db upgrade` for the Session lookup index in migration 0017.

## 1.0.0 — 2026-12-15

### Fixed

- Restore all-history model report counts for decisions in Sessions without
  visible Inference calls, including Sessions with observed commits (#485).

### Changed

- Generate the HTTP reference from FastAPI route metadata in OpenAPI. Use
  the installed `sediment` command for transcript, attribution, delivery, and
  Mirror garbage collection. The checkout wrappers have been removed (#468).
- Generate command help and the CLI reference from Click. Reports now show
  structured fields and tables in text mode. The JSON format is unchanged.
  Claude Code hooks extract observations, refusals, and retries in one pass (#467).

### Security

- Replace custom release scans and retained reviews with Trivy, pip-audit
  and npm audit. Signed checksums cover four CycloneDX image SBOMs and
  version 2 support metadata. Daily scans cover main (#469).

### Documentation

- Move navigation to onboarding, consolidate contributor guidance, and replace design drafts with shorter operator and training guides (#449).

### Breaking

- RLVR exports now publish all JSONL files together in a new or empty
  directory. The experimental environment manifest and its runtime settings
  have been removed. Consumer JSONL formats are unchanged (#470).

- Count CI once per repository commit per model in outcome policy v5 (#464).
  Remove `--ci-grain`, `signal_funnel`, and `stratification`. Use
  `sediment report lifecycle` for accepted work progression.
- Limit `sediment report dataset-diagnostics` to model balance, Confidence
  distributions, and cross-split prompt duplicates (#464). Remove
  `--dpo-near-duplicate-threshold`. Use `sediment report model` for Fate
  and abandonment counts.
- Import specialized Python helpers from their modules in `sediment_export`
  and `sediment_derive`. Use `assemble_attributed_completions_result` for
  both assembly paths and read `AttributedCompletionResult.rows`. Bundle v4
  files and schemas are unchanged (#465).

- Delete speculative future-review and retired policy-v3 diagnostic modules,
  CLI subcommands, and standalone scripts (#460):
  - Remove `sediment_export.interrater`, `sediment_export.calibration`,
    `sediment_export.label_confidence_sensitivity`,
    `sediment_export.decision_latency`,
    `sediment_export.label_confidence_inspection`, and
    `sediment_export.label_confidence.resolve_policy_v3_confidence`.
  - Remove `sediment_derive.precision_harness` and
    `sediment_derive.precision_report`, moving `wilson_score_interval`,
    `required_labelled_examples_for_proportion_margin`, and
    `MIN_DRIFT_CASES` (`97`) into `sediment_derive.stats`.
  - Unregister `sediment report label-confidence-inspection` and
    `sediment report precision`, and remove standalone scripts under `scripts/`
    (`calibration_check.py`, `threshold_drift_report.py`, and
    `corpus_sizing.py`).
- `sediment db provision` now refuses to transfer existing Sediment tables without
  `public.alembic_version`. Startup and `sediment db check` inspect relation
  privileges in one catalog query per role (#471).
- Remove the legacy dual-mode `RepositoryIdentity` compatibility layer across
  `packages/core`, `packages/capture`, `packages/derive`, `packages/export`,
  `apps/api`, and `cli` (#428):
  - Retire `LegacyRepositoryKey`, `IdentifiedRepositoryKey`,
    `supplemental_legacy_evidence`, `legacy_supplements_from`,
    `decline_preloaded_identified`, `MirrorManager.open`/`rename`/`remove`, and
    legacy slug-only fallback joins; standardize on one canonical
    `RepositoryKey(org_id, RepositoryIdentity(provider, host, repository_id))`.
  - Require canonical `repository_provider`, `repository_host`, and
    `repository_id` (plus `head_repository_*` on pull request Facts) on
    `Push`, `CIOutcome`, `PullRequestMerge`, `PullRequestRevision`, and
    `SessionCommitObservation`, on `POST /ingest/ci`, and on local
    `sediment stamp` checkouts (`sediment.repositoryProvider`,
    `sediment.repositoryHost`, `sediment.repositoryId`). Signed GitHub
    webhooks with missing or malformed `repository.id` skip with
    `repository_identity_absent` or `repository_identity_invalid`.
  - Add forward-only Alembic migration `0016_require_repository_identity`,
    which fails with `MigrationError` and per-table counts if any
    `schema_version <> 2` or NULL-identity row exists before enforcing
    `NOT NULL` and `schema_version = 2` and collapsing paired partial UNIQUE
    indexes into single canonical UNIQUE indexes. See
    [Start fresh for migrations 0018 through 0022](docs/operate/maintain.md#start-fresh-for-migrations-0018-through-0022).
  - Bump 23 canonical JSON Schema contract versions (`schemas/`) so published
    Fact, derived-artifact, bundle-evidence, and training-row schemas enforce
    required repository identity on the wire while keeping all earlier
    published `v*.json` files immutable.
- Move the ten batch operator report CLI modules out of
  `sediment_api.reports` into `cli/sediment_cli/reports/` with shared
  argument parsing in `cli/sediment_cli/reports/_common.py`, and remove the six
  redundant forwarding shims under `scripts/` (`model_report.py`,
  `dataset_diagnostics.py`, `precision_report.py`,
  `label_confidence_inspection.py`, `recovery_yield_report.py`, and
  `attribution_share_report.py`) (#429). Run reports with `sediment report
  <name>`. Without `--since-days`, `sediment report model` reads history
  through the report time and refuses more than 50,000 Inference calls.
- Prune unconsumed statistical flags and helpers from `sediment report model`,
  `sediment_export.significance`, and `sediment_export.outcome_report` (#429):
  remove `--trend`, `--target-mde`, `--completions-per-day`,
  `--bootstrap-check`, `--bootstrap-iterations`, `--bootstrap-seed`,
  `--non-inferiority-margin`, `--peek-fraction`, `--compare-all`,
  `--effect-decay`, and `--regret`, along with Beta-Binomial posteriors,
  O'Brien-Fleming sequential boundaries, TOST non-inferiority, MDE/power
  simulators, effect decay, expected regret, empirical-Bayes shrinkage,
  Mantel-Haenszel stratification, and Mann-Kendall trends. Core operational
  metrics, Wilson confidence intervals, per-repo reversal detection, two-arm
  `--compare`, and compute-report median difference intervals remain.
- Share bounded cohort loading between `outcome_report.py` and
  `accepted_work_lifecycle.py` via `sediment_export.operational_scope` (#429).
- `POST /v1/logs` rejects a batch that contains a first-party
  `sediment.tool_decision`, `sediment.edit_observation`,
  `sediment.rejected_edit`, or `sediment.retry_linkage` record. The response
  is HTTP 409 and the server stores nothing. Delivery leaves that batch
  blocked instead of acknowledging `{}`. If the local delivery buffer still
  holds first-party OTLP batches, drain it with `sediment delivery replay`
  before you upgrade the server.
- The delivery buffer format is version 2. Stop `sediment delivery replay
  --watch` after draining pending deliveries with the old CLI. The new CLI
  refuses version 1 buffers and no longer queues OTLP. Use a fresh directory
  after draining version 1. The fleet archive runs only `mark`, `cursor-hook`,
  and `stamp`. Use the installed CLI for operator commands (#466). Update a standalone `sediment-hooks.pyz` bundle or
  `sediment_delivery.py` copy in the same upgrade. The pi shim accepts delivery
  receipts at format version 2.
- Retire `refs/notes/sediment` Git-notes stamping, pushing, and server-side
  mirror note reading (#425). Remove the `sediment repair-notes`,
  `push-notes`, and `union-squash-notes` commands, the `sediment doctor
  --fetch` flag, the `auto_install_remotes` config key, and the
  `prepare-commit-msg` and `pre-push` hooks (`sediment install` and `sediment
  uninstall` clean up legacy hook blocks). `sediment install --fleet` emits a
  single stdlib `zipapp` archive (`sediment-hooks.pyz`) instead of standalone
  copies of `sediment_attribution.py`, `sediment_transcript.py`, and
  `sediment_delivery.py`.

### Ingest & capture

- Submit `session_commit_observation` events directly from the `post-commit`
  hook (`sediment stamp`) to `POST /v1/events` through the SQLite WAL delivery
  buffer (ADR 0013, #425), removing Git-notes transport from local capture,
  bare mirrors, forge webhooks, and Attribution Derivations while preserving
  canonical `attribution_source = "git_notes"` schema compatibility.
- Package local and fleet hooks from `cli/sediment_cli/` into a single stdlib
  `zipapp` (`sediment-hooks.pyz`) so hook entrypoints share one source of truth
  with the installed `sediment` CLI (#425).

- Add native `POST /v1/events` batch ingest accepting a strict version-1
  discriminated union (`developer_decision`, `edit_observation`,
  `rejected_edit`, `retry_linkage`, and `session_commit_observation`),
  enforcing `SEDIMENT_ORG_ID` tenancy, ingest/operator bearer auth, 25 MiB
  body limits, and per-item fail-soft skips under `EventSkipReason` (#426).
- Migrate first-party CLI hooks (`transcript`, `cursor-hook`, `demo`, and the
  SQLite WAL `delivery` channel) and `shims/pi/` from OTLP `resourceLogs`
  wrapping to native `POST /v1/events`, normalizing origin, `/v1/events`, and
  legacy `/v1/logs` values in `SEDIMENT_OTLP_ENDPOINT`.
- Narrow `packages/capture/sediment_capture/otlp.py` and `POST /v1/logs` to
  external OpenTelemetry emitters (Claude Code, Codex, and Copilot Chat),
  removing first-party `sediment.*` OTLP translation paths.

### Security

- A resolved Python or npm version passes the security gate without an entry
  in `security/maintenance.json`. The gate fails a known vulnerability, a
  yanked or deprecated release, and an archived or disabled GitHub project.
  Runtime lines in that catalog keep a minimum version and an end-of-support
  date. Python, Node, PostgreSQL, libpq, and OpenSSL fail 14 days after
  upstream tags a newer patch. Vulnerability dispositions are unchanged.

### Exports

- Replace the hand-rolled streaming JSON chunk encoder and manual
  field-by-field parsers in `derived_bundle.py`, `_record_storage.py`,
  `staged_rows.py`, and `bounded_training.py` with module-level Pydantic v2
  `TypeAdapter` validation, standard `json` / `hashlib.sha256` JSONL streaming,
  and a single-pass private JSONL staging store (`#427`).
  Bundle schema v4 wire bytes, deterministic ordering, duplicate-key and
  non-finite checks, strict coercion refusal, and byte budgets remain unchanged.

### API

- Replace the fork-per-request subprocess worker supervisor
  (`apps/api/sediment_api/workers.py` and the removed `worker.py` module) with
  bounded in-process execution pools (`ThreadPoolExecutor` + `asyncio.Semaphore`)
  in `workers.py` (ADR 0020). Read snapshots set transaction-local
  `statement_timeout` from the time remaining on the request deadline, so a
  late statement cannot run for a fresh full budget. A timed-out caller
  returns 503 while its pool thread still holds the admission slot. Git
  subprocesses run in a new session; a timeout kills the process group. Their
  environment strips `SEDIMENT_*`, `DATABASE_URL`, `PGPASSWORD`, `PGPASSFILE`,
  and `PGSERVICEFILE`.
  Concurrency caps, deadlines, 64 MiB response ceilings, grant checks,
  free-space preflight, closed diagnostic logging, and HTTP contracts remain
  unchanged.

### Contributor checks

- Replace the hand-rolled Python type-to-JSON-Schema walker in
  `scripts/gen_schema_docs.py` with Pydantic v2
  `TypeAdapter(...).json_schema(mode="serialization")` backed by a custom
  `GenerateJsonSchema` subclass and `scripts/schema_descriptions.json`, while
  preserving byte-semantically identical canonical JSON Schemas under
  `schemas/` and `docs/reference/schema.md` (#430).
- Consolidate duplicated doc-generator table rendering and `--check` sync
  helpers into `scripts/_doc_gen.py` across `gen_api_docs.py`,
  `gen_cli_docs.py`, `gen_compatibility_docs.py`, and `gen_schema_docs.py`,
  and remove obsolete zero-caller scripts under `scripts/`
  (`cursor_enterprise_fixture.py` and `interrater_check.py`) (#430).
- Refactor `shims/pi/lib/retrieval.ts` from inline hand-rolled JSON validation
  chains and leap-year tables into composable, strongly typed `Guard<T>`
  combinators with zero non-null assertions while preserving ASCII-only
  evidence responses, exact byte caps, closed refusal vocabularies, and strict
  TypeScript checks (#430).
- Add `scripts/check_ai_lint.py` (with `--report`) and
  `scripts/tests/test_check_ai_lint.py` to enforce package import boundaries,
  cloud SDK isolation to `packages/export`, ADR 0001 wall-clock bans in pure
  `packages/derive` modules, module-level `TypeAdapter` hoisting, and an
  explicit `Any` reference budget. A dotted import counts as the package root
  it binds. The gate flags `importlib.import_module`, `importlib.__import__`,
  and `pydantic.TypeAdapter` inside a function or a module-level lambda. The
  cloud SDK check covers every production package, including the CLI and the
  API. Run the gate in the CI suite beside the other `scripts/check_*.py` steps.
- Expand Ruff lint rules in `pyproject.toml`, add Semgrep rules
  (`ai-silent-except-pass`, `ai-derive-wall-clock`) in `security/semgrep.yml`,
  and enable strict TypeScript flags under `shims/pi/`.
- Remove unrun `shims/pi/biome.json`. Decision: leave Biome unwired. That
  config sets `noExplicitAny` and `noNonNullAssertion` to error, and the pi
  shim plus its tests use non-null assertions and `as any` throughout
  `shims/pi/lib/retrieval.ts` and the test tree. Running it would rewrite the
  capture shim.
- Add `scripts/check_dead_symbols.py` to CI and the opt-in pre-commit hook so
  unreferenced module-level UPPER_CASE names and `_private` functions fail
  the build. Docs `path::symbol` citations count as references; test-only
  uses keep public UPPER_CASE names and do not keep `_`-prefixed symbols.
- Add `scripts/check_duplicate_functions.py` so CI and the opt-in pre-commit
  hook fail on a copied non-trivial function body. Known residual pairs stay
  in `scripts/duplicate_functions_baseline.txt` until a later consolidation.
- Archive withdrawn request-path pruning and superseded evidence design specs
  in Git with stubs at the old paths. Denylist
  those stubs (and ADR 0028) in `scripts/check_docs.py` so `AGENTS.md` cannot
  route them as standing doctrine. Coordinate with the ablation ARCHIVE cut
  (#406, superseding #380).
- Add mechanical enforcement for agent-facing contracts that used to live as
  playbook dumps: `test_unique_index_inventory.py`,
  `test_determinism_coverage.py`, `test_ingest_contracts.py`, and
  `glossary_gap.py --check-avoid --fail` in CI. Shrink `AGENTS.md` and delete
  restated UNIQUE / module-map prose from agent playbooks. Decision: keep the
  condensed hand-maintained topical table plus the orphan rule rather than
  generating the index in this change; CONTEXT.md glossary stays condensed,
  not wiped (ablation B vs C).

### Command line

- Replace the custom `.entry`/`.state`/`.receipt` file delivery spool in
  `cli/sediment_cli/delivery.py` with a single stdlib SQLite WAL database
  (`delivery.sqlite3`, mode `0600`) under `SEDIMENT_DELIVERY_DIR` (ADR 0017).
  Concurrent hook processes enqueue and drain through `BEGIN IMMEDIATE`
  transactions and a non-blocking `flock` on the validated buffer directory
  descriptor without custom lockfiles; terminal transitions scrub payload bytes
  via `PRAGMA secure_delete=ON` and WAL truncation. Upgrade note: drain any pending legacy `.entry` spool with
  `sediment delivery replay` before upgrading; the SQLite transport ignores
  leftover private legacy files on disk.
- `push-notes` exits 0 when it can't create the attribution log. The pre-push
  hook prints the exception type on stderr and doesn't abort `git push`.

### Removed

- Remove unreferenced `derive_ci_resolutions` and `derive_merge_retentions`
  convenience wrappers from `sediment_derive`; use `derive_ci_resolution_result`
  and `derive_merge_retention_result`.

## 0.8.0 — 2026-12-06

### Upgrade notes

- Run `sediment db upgrade` before you start this release. Revisions
  `0013_edit_obs_file_path`, `0014_edit_obs_part_index`, and
  `0015_api_lookup_indexes` are forward-only. They widen Edit observation
  uniqueness for multi-file and multi-part tool calls and add API lookup
  indexes. On a history-heavy deployment, run the upgrade in a maintenance
  window; see [Upgrade Sediment](docs/operate/maintain.md#upgrade-sediment).
- Compose and EC2 runtime images move to Debian 13 (Trixie) with OpenSSL 3.5
  so TLS 1.3 hybrid group `X25519MLKEM768` is available. Redeploy with the
  published image pins before you rely on hybrid TLS posture.
- Traefik Compose routes ship `tls.options` (`default` / `compat` / `hybrid`)
  and ACME leaf `keyType` `EC384`. Review `docker/proxy/routes.yml` and the
  EC2 Traefik example before you cut over; named `hybrid` requires
  `X25519MLKEM768` only.
- Release `SHA256SUMS` now ships with Sigstore keyless cosign evidence as
  `SHA256SUMS.sigstore.json`. Verify the publisher identity with cosign before
  checking hashes; see [Verify a release](docs/operate/security.md#verify-a-release).

### Security

- Set Traefik ACME leaf `keyType` to `EC384` (NIST P-384) in Compose and the
  EC2 Traefik example via
  `TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_KEYTYPE`. Document that
  ML-DSA leaves wait on public CA support. Rebind retained image dispositions
  to the post-`KEYTYPE` Compose review digest (after #399 `routes.yml` TLS
  options) so the source review gate accepts the edit. Closes #398.
- Sign each release's `SHA256SUMS` with Sigstore keyless cosign and publish
  `SHA256SUMS.sigstore.json` beside the checksums. Operators verify the
  publisher identity with cosign before checking hashes. Fulcio still issues
  classical ECDSA leaves; the ML-DSA (or RSA-3072/P-384 long-lived key)
  upgrade path is documented in `docs/operate/security.md`.
- Ship Traefik `tls.options` in Compose `docker/proxy/routes.yml` to match the
  EC2 example: TLS 1.3 floor on `default` / `compat` (omit `curvePreferences`
  so Go prefers hybrid `X25519MLKEM768` with classical fallback) and named
  `hybrid` requiring `X25519MLKEM768` only. Rebind image disposition
  `review_digest` values to the updated `docker/` tree hash (API and
  PostgreSQL package inventory unchanged). Closes #396.
- Move the API runtime image from `python:3.12.16-slim-bookworm` to
  `python:3.12.16-slim-trixie`, and the PostgreSQL image from
  `postgres:17.11-bookworm` to `postgres:17.11-trixie`, so both link OpenSSL
  3.5.10 (`libssl3t64`) with TLS 1.3 hybrid group `X25519MLKEM768`. Refresh
  `security/maintenance.json` and image dispositions for Debian 13 packages,
  raise the catalog `openssl-debian` / `libpq-debian` floors, and bump `idna`
  to 3.21. Closes #383.
- Allow the arm64 Trixie `grep` binNMU `3.11-4+b1`, add the client-resolved
  PyPI revisions observed in CI, and review host `libpq` 19.0. Bump the
  `theseus-rs` local PostgreSQL binary to 17.12.0 and the pi/CI Node pin to
  24.23.0 so upstream patch floors match the maintenance gate.

- Document SSH identity-key policy for EC2 host keys, operator user keys, and
  mirror deploy keys: prefer OpenSSH composite `mldsa44-ed25519`
  (`ssh-mldsa44-ed25519@openssh.com`) when OpenSSH ≥10.4 peers support it;
  otherwise RSA-3072; do not create long-lived Ed25519-only keys. Docs and
  deterministic tests only — Sediment doesn't ship host image tooling. Refs
  #397.

- Document OpenSSH hybrid key exchange `mlkem768x25519-sha256` for EC2
  operator SSH and mirror deploy-key SSH remotes, including OpenSSH ≥9.9 /
  ≥10.0 floors, peer compatibility, and when classical KEX must stay in the
  list. Host and user keys remain unchanged (ML-DSA is a later step). Refs
  #390.

- Align the EC2 Traefik example on the Compose pin
  `traefik:v3.7.16@sha256:1336e85aaed293bd63d005086e0dd013b04078b26aaeb1c18b26a2f928af7e65`
  (Go ≥1.24). Document `tls.options` with a TLS 1.3 floor: `default` and
  `compat` omit `curvePreferences` so Go prefers hybrid `X25519MLKEM768` with
  classical fallback; named `hybrid` requires `X25519MLKEM768` only. Document
  capture client peer risk and the break-glass path. Refs #384.

- Review SQLAlchemy 2.1.9 and FastAPI 0.163.2 in the maintenance catalog after
  a fresh unlocked client resolution installed them. PyPI and OSV list no
  vulnerability for either revision; the client pip-audit report against that
  resolution is clean. Eric approved the catalog additions on 2026-11-18.
  Refs #338.

### Performance

- GitHub Push webhooks refresh the repository mirror and skip the extra
  Attribution pass that only produced the `attributions_derived` log line.
  Queries still compute Attribution on demand (#463).

- Speed up commit investigation and repository-identity population with
  migration `0015_api_lookup_indexes`:
  `ix_session_commit_observations_org_commit` on `(org_id, commit_sha)`,
  `ix_pushes_org_time` on `(org_id, captured_at, push_id)`, and
  `ix_ci_outcomes_org_time` on `(org_id, captured_at, outcome_id)`.
- Add batched `FactStore` inserts for Edit observations, RejectedEdits, and
  RetryLinkages (matching `store_decisions`). OTLP still commits those Facts
  one at a time so a later storage failure can leave a committed prefix.
  Push Session-commit observation edges store in one transaction with shared
  source Push lookups; Push ingest falls back per edge when the batch raises
  so a contradictory edge or row-level IntegrityError keeps the committed
  prefix. SQLAlchemy batch failures log only a credential-free unavailable
  line (no statement text, bound params, or driver DETAIL). `GET /v1/facts`
  and `GET /v1/facts/session/{id}` run their COUNT fan-out on one database
  connection.

### Capture

- Raise the pi shim Node engine floor to `>=22.20 <23 || >=24.5 <25` so
  admitted official builds include OpenSSL 3.5 (TLS 1.3 hybrid key exchange).
  Distro Node linked to OpenSSL 3.0 may still lack hybrid key exchange; prefer
  official Node binaries or OpenSSL 3.5+. Artifact scans still key off
  `shims/pi/package-lock.json` (installed tree), not an engines-only
  `package.json` edit. Source disposition reviews run only when those scans
  are selected.

- Pair Claude Code `NotebookEdit` and legacy `MultiEdit` transcript tool calls
  into Edit observations. NotebookEdit `replace`/`insert` emit one cell-source
  pair per call under `(call_id, file_path=notebook_path)` (applied `delete`
  skips observations — containment cannot score a removal — while a refused
  delete still ships a `RejectedEdit`); MultiEdit emits one pair per `edits[]`
  entry under the parent tool-call id and shared `file_path`, distinguished by
  `edit_part_index`. Migration `0014_edit_obs_part_index` widens
  `uq_edit_observations_call` with `coalesce(edit_part_index, -1)` and publishes
  EditObservation schema v4. A MultiEdit refusal collapses to one
  `RejectedEdit` under the parent tool-use id. Retention averages MultiEdit
  part scores for the parent Developer decision. Snapshot external-delta
  windows cover MultiEdit; NotebookEdit still omits them.

- Capture multi-file Codex `apply_patch` Edit observations. Each authored file
  keeps the parent tool-call id and is distinguished by `file_path`, matching
  the Developer decision fan-out. Migration `0013_edit_obs_file_path` widens
  `uq_edit_observations_call` to
  `(org_id, agent_harness, session_id, call_id, file_path)`. Deletions still
  have no authored proposal and are skipped.

### Operator CLI

- `sediment quarantine-log` bounds its default `--tail 20` (and any explicit
  `--tail`) in PostgreSQL with `ORDER BY quarantine_revision DESC LIMIT`,
  instead of reading the full quarantine history and slicing in the CLI.
  `--all` still returns the complete log. `FactStore.read_quarantine_log`
  accepts an optional `limit`; omit it for the previous full ascending read.
  `FactStore.count_quarantine_log` returns the organization row count for the
  CLI footer without materializing the log.

### Reports

- `sediment report compute --since-days N` windows Compute allocations by
  capture time through the shared `OperationalReportScope.trailing_days`
  path used by `report model`. Omitting the flag still reads all history.

### Contributor checks

- Enforce a minimal-comments policy: ruff selects `ERA`, `FIX`, `PGH003`, and
  `PGH004`; `check_comments.py` fails on excuse phrases and a
  repository comment-density budget. CI and the opt-in pre-commit hook run
  the script. Prefer fixing the problem over annotating it; keep only
  comments the code cannot express (or a `# ponytail:` that names a measured
  ceiling). Attribution install resolves foreign virtualenvs via `pyvenv.cfg`
  and `sys.prefix` instead of a `.venv` path-name check.

- Document that `macos-15` (arm64) local-server cancellations with "not
  acquired … after multiple attempts" are GitHub hosted-runner capacity
  flakes, and bound the job with `timeout-minutes: 30` after a runner starts.
  Do not set `continue-on-error`; a real local-server regression must still
  fail.

- Run Compose image tests and the release rehearsal in a parallel
  `compose-and-rehearsal` job beside the Python suite. The required `test`
  check aggregates both jobs so a failure still blocks merge.

- Widen the CI prose path so ordinary Markdown under `docs/` and `.skills/`,
  top-level prose such as `CONTRIBUTING.md`, and other plain `*.md` files skip
  the full suite when every changed file qualifies. Generated pages under
  `docs/reference/` and `docs/operate/agent-guide.md` still select full
  validation. The prose path keeps generated-reference freshness checks and
  the `CONTRIBUTING.md` release-rehearsal block tests.

- Retry the PGDG apt signing-key download in CI so a transient peer reset
  (`curl` 56) does not fail the suite or compose-and-rehearsal jobs.

## 0.7.1 — 2026-11-14

### Capture

- Describe ingest responses in `openapi.yaml`. The single-Fact routes declare
  `IngestReceipt` (`fact_id`, `stored`), the routes that can decline a
  delivery also declare `IngestSkipped` (`skipped`, `reason`), and
  `POST /v1/logs` declares the empty `OTLPExportLogsResponse`. A generated
  client can tell a stored Fact from a declined delivery from the schema
  alone. Response bodies, status codes, and skip reasons don't change.
  Closes #12.

### Security

- Update API dependencies to anyio 4.16.0, psycopg 3.3.9, and Pydantic
  2.14.3. Build the API image with uv 0.13.7. Renew the image review digest
  for those build-input changes. Neither change alters an installed Debian
  package.

- Review FastAPI 0.163.1 in the maintenance catalog after the unlocked client
  resolution installed it. PyPI and OSV list no vulnerability for that
  release.

### Contributor checks

- Update the setup-uv action to 10.3.3 and both TruffleHog scans to 3.99.8.

- Update Ruff to 0.17.4.

- Test the pi shim against pi-coding-agent 1.5.1. Align the continuation
  evaluation harness lock with that version.

## 0.7.0 — 2026-11-03

### Upgrade notes

- Run `sediment db upgrade` before you start this release. Revision
  `0012_compute_allocations` adds the `compute_allocations` Fact table and
  admits it to quarantine. The revision is forward-only. The quarantine
  record contract moves to version 8 because `fact_table` gains
  `compute_allocations`. Closes #306.

### Capture

- Add `POST /ingest/compute`. The platform that runs a coding agent sends
  the CPU and memory limits that each Session's environment received, when
  the environment starts and on every resize, with `allocation_source`:
  `default`, `agent_request`, `operator`, or `randomized`. The Session dossier
  lists these Compute allocations in a `compute_allocations` field, outside
  the timeline, so existing `sediment doctor` copies keep reading it. An
  `occurred_at` that can't convert to UTC returns 422.
  See [ADR 0029](docs/adr/0029-compute-allocation-facts.md). Closes #306.

### Operational evidence

- Add `sediment report compute`. It groups Sessions by their final Compute
  allocation and compares median elapsed and between-call time with a
  fixed-seed bootstrap interval, only within one allocation source. A
  comparison of `randomized` allocations supports a causal reading; the
  report marks every other comparison observational, because an agent that
  asks for more compute is often on a harder task. It counts randomized
  Sessions whose final allocation came from another source, because they
  leave the randomized arms. `--rows-out` writes one `SessionComputeTiming`
  row per Session. Closes #306.

### Installation

- Preserve a repository shell hook's exit status when `sediment install`
  appends its marked block. Sediment commands end in `|| true`. They never
  fail a commit or push. The block restores the previous status in a
  subshell. Commands after the block run. `prepare-commit-msg` treats a
  missing commit source as empty under `set -u`. Closes #170.

### Security

- Bound Basic redaction scan time for quoted backslash runs and long API-key
  labels. Compile structured credential propagation once per Fact. Preserve
  arbitrary label lengths and redact truncated quoted credentials through
  the line break.

- Update API dependencies to Alembic 1.20.1, FastAPI 0.162.0, Pydantic
  2.14.2, pydantic-settings 2.16.2, and SQLAlchemy 2.1.6.

- Update the API image, client audit, and continuous integration (CI) to
  Python 3.12.16. Update the API image and CI to uv 0.13.6, the Compose proxy
  to Traefik 3.7.16, and the pi evaluation image and CI to Node 24.22.2.
- Renew the maintenance catalog and image reviews through 2026-12-03 after
  fresh scans of both architectures. Remove dispositions for six advisory
  IDs that the images no longer need. Review SQLite CVE-2026-119373: Debian
  has no fixed Bookworm package, and Sediment has no SQLite execution path.
  The installed library remains vulnerable to custom callers. Closes #317.

### Contributor checks

- Update pytest to 9.2.0 and Ruff to 0.17.3.

- Update the setup-uv action to 10.3.2 and both TruffleHog scans to 3.99.7.

- Give the repeated-hour Attributed completion test an explicit Inference
  call timestamp. Its fixed snapshot previously excluded the call after the
  wall clock passed the snapshot date. Closes #331.
- Check the libpq maintenance test at the catalog review date so a catalog
  renewal does not invalidate the test's fixed October date.
- Test the pi shim against pi-coding-agent 1.5.0. The continuation
  comparison validates the same harness version as the lockfile.

## 0.6.1 — 2026-10-19

### Security

- Keep URL credentials out of notes-push diagnostics. Git hands the `pre-push`
  hook a pushed URL exactly as typed, so a failed notes push to
  `https://<user>:<token>@host/repo.git` printed the token in the push output
  and logged it in `~/.sediment/attribution.log`. `push-notes` and
  `repair-notes` now remove URL userinfo from the remote and from Git's error
  line, which Git before 2.27 prints with the push URL's credentials. A notes
  push that times out is now an ordinary failure: `repair-notes` reports it
  instead of ending in a traceback that prints the URL, and `push-notes` logs
  it. If you pushed to a URL that carries credentials, run
  `grep -n '://.*@' ~/.sediment/attribution.log*`. If a line shows a password
  or token, rotate that credential and delete the file. A line that shows only
  a login, such as `ssh://git@host/repo.git`, needs no action. Closes #266.
- The pre-push hook and `sediment repair-notes` sync the notes ref with `origin`
  only, matched by name or by URL. Earlier, a push to another remote, such as an
  outside contributor's fork, merged that remote's notes into the local notes
  ref, and the next push to `origin` published them where the Attribution
  Derivation reads. The same push also sent every local note to that remote. A
  push to another remote now syncs no notes and logs `notes-push-skipped`;
  `repair-notes` refuses it with `notes_remote_not_origin`. If your shared
  remote has another name, notes stay local until you push to `origin`. The fix
  doesn't audit notes that a clone already merged from a fork. Closes #264.
- Review GnuTLS CVE-2026-88647 and CVE-2026-88648 in the API and PostgreSQL
  images. Debian has no fixed Bookworm package. In the API, only Git's HTTPS
  mirror fetches reach GnuTLS. PostgreSQL reaches it only through LDAP
  authentication, which the supplied SCRAM-only configuration excludes.
- Review util-linux CVE-2026-53615 in the API and PostgreSQL images. Debian has
  no fixed Bookworm package. The flaw is in libblkid's partition-table parser,
  and neither image probes a disk image or block device.
- Update the API image to FastAPI 0.148.0, Starlette 1.9.0, SQLAlchemy 2.1.5,
  Pydantic 2.14.1, and pydantic-settings 2.16.0. FastAPI adds
  `opentelemetry-api` 1.45.1 to the image. The image has no OpenTelemetry SDK,
  and FastAPI configures exporters only on opt-in, so the API exports no
  telemetry.
- Update every image and workflow to uv 0.13.1, the Compose proxy to Traefik
  3.7.14, and CI to TruffleHog 3.99.2.

### Contributor checks

- Replace the static README architecture diagram with an animated data-flow
  figure. `scripts/gen_data_flow_figure.py` compiles both theme SVGs from one
  timeline, and continuous integration (CI) runs its `--check`.
- Test the pi shim against pi-coding-agent 1.1.0. The continuation comparison's
  version check and its task-selection tests follow the lockfile.

### Installation

- Pass `--force` in the installer's `pipx` method, so a rerun with another
  `--version` replaces the installed CLI. Before, the rerun reported success
  and left the earlier version in place. Closes #189.

### Command line

- List `stamp`, `repair-notes`, and `transcript` in `sediment --help` and the
  CLI reference. Each `--help` says what the command does and describes its
  arguments, and `uninstall --help` describes `repo`. The hook-only verbs
  `mark`, `cursor-hook`, `union-squash-notes`, and `push-notes` stay hidden.
  Closes #172.

### Operational evidence

- Label a failed CI run that omits `workflow_name` as `unnamed` in
  `sediment report model`, rather than printing an unlabeled `=N` entry and
  emitting `{"": N}` in JSON. The table and the JSON both read
  `ci_failures_by_workflow`, so both carry the label. Closes #257.

## 0.6.0 — 2026-10-04

### Upgrade notes

- The Compose `gateway` profile runs the upstream LiteLLM image pinned in
  `docker-compose.yml` instead of building `docker/gateway/Dockerfile`, which is
  removed. Sediment no longer patches, scans, or gates the gateway; you own its
  updates. Keep your `.env`: the profile, port, keys, and `sediment-delivery`
  volume are unchanged. A one-shot `gateway-volume` service gives that volume
  to the gateway's non-root user. Without a database, LiteLLM answers an unknown
  `sk-` key with 400 `No connected db.` instead of 401. Releases now retain six
  security inventories; retained releases through 0.5.0 keep their gateway
  evidence, which rescans verify and skip. Closes #251.

### Security

- Pin the Compose gateway to the upstream LiteLLM 1.104.0 image by digest.
- Update the API image and CI to Python 3.12.15, and every image and workflow
  to uv 0.12.23.
- Accept Debian's fixed PCRE2 `10.42-1+deb12u2` build in the API and
  PostgreSQL image reviews while Trivy's Debian data lags.
- Renew the maintenance catalog and image dispositions through 2026-11-02, and
  drop four Expat dispositions the API image no longer needs.
- Pause the scheduled retained-release rescan until it checks each release
  against that release's own reviews (#249). Maintainers run it on demand.

### Project

- Contributions require a signed Contributor License Agreement (`CLA.md`).
  PAULSEN'S LLC maintains Sediment and holds its copyright; the code stays
  AGPL-3.0-or-later.
- The `sediment-cli` PyPI page shows a project description, and the README
  leads with the PyPI installation.

## 0.5.0 — 2026-10-03

### Upgrade notes

- Context pruning and the erode package are removed. If your gateway sets
  `SEDIMENT_CONTEXT_PRUNE`, delete it: the gateway ignores it and forwards
  requests unchanged. Captured Inference calls no longer carry a
  `sediment_context` report on `raw`. If you run `erode proxy`, point your
  agents back at the provider or gateway.

### Security

- Update the gateway's Python to Wolfi's CPython 3.13.16 build, which fixes
  CVE-2026-19672, CVE-2026-87910, and CVE-2026-15310. CPython 3.13.16 also
  includes the CVE-2026-82049 fix, so the gateway drops its tarfile backport and
  that disposition. Record maintenance reviews for markupsafe 3.0.4, SQLAlchemy
  2.1.3, and the rebuilt Wolfi `py3-pip-wheel`, which client installations and
  the gateway resolve. Update the gateway to MCP 2.3.0 and WebSockets 17.2, the
  latest releases their upstream support policies cover. Closes #239.
- Update the gateway to LiteLLM 1.103.2, PyJWT 2.15.1, and urllib3 2.8.0.
  Retain the guarded proxy and Python fixes, and align the client and API
  python-dotenv dependency with the reviewed 1.2.4 release.
- Update Hugging Face Hub to 2.1.1 and retain the exact Tokenizers compatibility
  declaration and file-integrity guards.
- Record the scoped PCRE2 CVE-2026-103111 mitigation for the default API and
  PostgreSQL deployment. The library remains vulnerable; custom commands and
  added regex callers require reassessment. The mitigation expires on
  2026-10-12. See [Secure a deployment](docs/operate/security.md).

### Capture

- Remove opt-in context pruning: the erode package, the LiteLLM pre-call hook,
  and `SEDIMENT_CONTEXT_PRUNE` (ADR 0028, now withdrawn). On five recorded
  Claude Code Sessions, pruning removed a median 0.16% of input bytes against
  its 20% target. Where it fired, its stubs forced cache rewrites that cost more
  than the cache reads they saved. See the
  [E1 result](https://github.com/sediment-ai/sediment/blob/6baedda720ad7ae8f328a1f26c50a5ff64b7dcde/docs/superpowers/archive/2026-09-28-gateway-context-pruning-design.md#e1-result-fails-its-gate).
- Remove `user.email`, `user.account_id`, and `user.account_uuid` record
  attributes from Claude Code Developer decisions before storage, matching the
  Codex privacy boundary.
  Preserve explicit `user.id`, join identifiers, and Basic-redacted tool input.
  Capture documentation describes the edit text that both native paths retain.

### Command line

- Remove terminal and line-control characters from server error details and
  organization names displayed by login, logout, and doctor. Preserve printable
  text and the original stored identity.
- Preserve existing Codex profile and capture environment files when a write
  fails. Sediment publishes complete replacements with mode `0600`.
  Installation refuses existing environment-file symlinks and preserves their
  targets.
  Uninstall leaves unrelated profile symlinks alone and refuses links that
  require a managed edit.

### Training evidence

- Add a pilot validation procedure for sampling, publication permission,
  independent human labels, Attribution precision, and training-row audits.
  The procedure reuses existing reports and preserves the distinction between
  synthetic checks and empirical results.

## 0.4.0 — 2026-09-30

### Upgrade notes

- If your server uses `SEDIMENT_BOOTSTRAP_DATABASE_URL`, follow
  [Move off the bootstrap URL](docs/operate/maintain.md#move-off-the-bootstrap-url)
  before restarting it. External-database startup requires migrator and runtime
  credentials; local managed PostgreSQL keeps its existing startup path.
- If capture installation uses `--gateway-url` or `--gateway-key`, remove those
  flags and distribute routing through
  [managed settings](docs/capture/team.md#distribute-gateway-routing).
- This release supplies the dependency fixes missing from retained v0.1.0–v0.3.0
  artifact inventories. Follow [Upgrade Sediment](docs/operate/maintain.md#upgrade-sediment).
  Historical artifact findings remain visible in issue #225. The scoped
  OpenSSL mitigation remains limited to the documented deployment conditions
  and expires on 2026-10-12; see [Secure a deployment](docs/operate/security.md).

### Capture

- Restructure the Capture docs. Capture pi work moves out of Agent
  integrations into its own page, like the other agents. Agent integrations
  becomes a comparison page that also shows Inference-call support. To opt in
  to transcript capture, rerun `sediment install` with `--transcripts`; the
  generated environment already holds the endpoint and token. Configure local
  capture, Roll out managed capture, and the agent guides drop repeated steps,
  and managed capture puts the GitHub webhooks first.
- Add opt-in context pruning (ADR 0028). With
  `SEDIMENT_CONTEXT_PRUNE=supersede`, the LiteLLM capture callback replaces
  superseded tool output with a one-line stub before each model call: a file
  read that a later read, edit, or write of the file replaced, and a command
  run that a later identical run replaced. Captured Inference calls record the
  pruned request and carry a count-only `sediment_context` report on `raw`.
  OpenAI chat requests pass through unpruned, and the report counts them as
  skipped, because their tool results carry no error flag. The rule lives in erode, an MIT-licensed, stdlib-only package in
  `contrib/erode` that is meant to move to its own repository. The bundled
  gateway mounts it and passes the variable through. For other gateways, or
  agents that call a provider directly, run `erode proxy`. See
  [Prune superseded tool output](https://github.com/sediment-ai/sediment/blob/v0.4.0/docs/capture/managed-capture.md#prune-superseded-tool-output)
  (0.4.0).
- Add Codex CLI support to erode. The proxy prunes `POST /v1/responses`, and a
  Responses adapter parses Codex CLI 0.158.0's JavaScript `exec` calls with a
  strict grammar: it recognizes `cat`, `nl -ba`, `head`, `tail`, and `sed -n`
  reads and `apply_patch` edits, and stubs individual results inside a bundled
  output. Any other call shape passes through unchanged. Three recorded Codex
  Sessions are the test fixtures. See
  [Use erode with Codex CLI](https://github.com/sediment-ai/sediment/blob/v0.4.0/contrib/erode/README.md#use-erode-with-codex-cli)
  (0.4.0).

### Command line

- Add `sediment guide` for agents helping operators run Sediment and developers
  install capture. It prints a bundled guide with procedure links pinned to
  the installed release. Server startup and compatible installers name the
  command. The docs site publishes the guide at `operate/agent-guide`.
- Change `sediment server` against an external database: it migrates at
  start instead of provisioning. Set `SEDIMENT_MIGRATOR_DATABASE_URL` and
  `SEDIMENT_DATABASE_URL`; each start runs the migrate step as the migrator,
  removes the migrator credential from its environment, and serves as the
  runtime role, as `coder server` does. The server refuses
  `SEDIMENT_BOOTSTRAP_DATABASE_URL`, so the administrator credential never
  reaches it. To upgrade a deployment that starts the server with the
  bootstrap URL, run `sediment db provision` once with that URL and the three
  role passwords from `server.env`, then replace the bootstrap URL with the
  two role URLs. The server without a database URL keeps managing and
  provisioning its private PostgreSQL cluster
  ([ADR 0027](docs/adr/0027-postgresql-without-superuser.md)).
- Wait up to two minutes for the migration lock, then fail with a
  diagnostic. `sediment db upgrade` and replicas starting together used to
  fail at once when another process held it.
- Add `SEDIMENT_MIGRATOR_ROLE`, `SEDIMENT_RUNTIME_ROLE`, and
  `SEDIMENT_OPERATOR_ROLE` to name the three database roles. They default to
  `sediment_migrator`, `sediment_runtime`, and `sediment_operator`. Each
  database URL's user must match its role, and every check uses the
  configured names, so two deployments can share one PostgreSQL instance
  without sharing roles. `sediment db upgrade` reads
  `SEDIMENT_MIGRATOR_DATABASE_URL` before `SEDIMENT_DATABASE_URL`.
- Add `sediment db provision --print-sql`, which prints the SQL that a
  database administrator runs to create the roles and grant database access,
  for the configured role names and database, without connecting. Provisioning
  runs the same statements, and `sediment db check` verifies their result.
- Let `sediment db provision` run as an administrator that isn't a
  superuser: one with `CREATEROLE` that owns the dedicated database, as on
  managed PostgreSQL services. Capability checks replace the superuser
  requirement and report every missing capability before the first change.
  An existing Sediment role that doesn't grant the administrator the `ADMIN`
  option fails with both fixes: grant `ADMIN` to this administrator, or switch
  to administrator-provisioned roles. Provisioning names only the role
  attributes that the administrator may set, and revokes each membership from
  its grantor, so a revoke never skips a grant silently. Only a superuser
  adopts tables that predate the role model
  ([ADR 0027](docs/adr/0027-postgresql-without-superuser.md)). No managed
  service is qualified yet.
- Extend `sediment db upgrade`. Connected as `sediment_migrator`, it verifies
  columns after Alembic, applies the owner's table, column, and sequence
  grants, and validates the database, its `public` schema, and all three
  roles, all under the migration lock. A validation failure names every
  failed check and its fix. `sediment db provision` runs the same step
  through the migrator credential instead of granting as the administrator.
  Another identity can still upgrade a single-owner database that grants no
  Sediment role access, and is refused on a provisioned one
  ([ADR 0027](docs/adr/0027-postgresql-without-superuser.md)).
- Add `sediment db check`, a read-only command that reports every failed
  database role and grant check at once, each with the statement that fixes
  it. It checks the migrator role, the dedicated database and its `public`
  schema, and the unchanged runtime and operator policies. Connected as an
  administrator, it also reports what provisioning needs from that
  administrator. Privilege diagnostics from provisioning and API startup now
  name the role, the privilege, and the fix
  ([ADR 0027](docs/adr/0027-postgresql-without-superuser.md)).
- Remove `sediment install --gateway-url` and `--gateway-key`. The operator
  distributes gateway routing and client credentials through managed settings
  or MDM; developers no longer receive a gateway key. Reinstalling drops
  `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, and `SEDIMENT_GATEWAY_KEY` from
  the generated environment files. See
  [Distribute gateway routing](docs/capture/team.md#distribute-gateway-routing).
- Fix the version-mismatch warning so that it prints the command that
  installs the server's exact release instead of `uv tool upgrade
  sediment-cli`, which kept a pinned client unchanged and could move an
  unpinned client past an older server. The command handles upgrades,
  downgrades, and release candidates. `sediment doctor` uses the same command.
  A server version that isn't `X.Y.Z` or `X.Y.ZrcN` produces a fixed warning
  that doesn't repeat the server's text, and an unreadable `/v1/me` response
  stays silent.

### Deployment

- Update the gateway to cryptography 50.0.2, which bundles OpenSSL 4.0.3 in its
  binary wheels. Upstream supports only its latest release; both gateway
  architectures must pass the release security and runtime checks.
- Consolidate dependency updates to SQLAlchemy 2.1.1, Uvicorn 0.54.0,
  Ruff 0.16.9, Node 24 typings, uv 0.12.21, and LiteLLM 1.103.1. Pin the
  gateway to PyJWT 2.14.0 to fix the reported token and key-set vulnerabilities.
  Review FastAPI 0.142.2 and Wolfi tzdata 2026e-r0 for resolved installations.

- Update the supplied gateway to OAuthLib 4.0.0 to fix CVE-2026-49264 and
  CVE-2026-49265. Image tests cover its OAuth client compatibility.
- Review FastAPI 0.142.0 and OpenTelemetry API 1.45.0 for resolved client
  installations so the security gate accepts these maintained releases.
- Document PostgreSQL without a superuser. Deploy Sediment on your own host
  replaces its superuser requirement with two ways to create the database
  roles: `sediment db provision` with an administrator that owns the
  database, or SQL from `sediment db provision --print-sql` that a database
  administrator runs. The server's environment holds the migrator and runtime
  URLs, never the administrator's. Deploy Sediment on EC2 provisions once with
  the PostgreSQL superuser. Maintain a deployment covers moving an existing
  deployment off the bootstrap URL, password rotation in both modes, `pg_dump`
  as the migrator, and a restore test into a copy with its own roles. No
  managed PostgreSQL service is qualified yet
  ([ADR 0027](docs/adr/0027-postgresql-without-superuser.md)).
- Restructure the Operate docs into one path: deploy on EC2 or on your own
  host, enroll your team, then measure agent work. Deploy Sediment becomes
  Deploy Sediment on your own host. Enroll your team replaces the Cursor, pi,
  and Codex pilot, creates capture tokens, and covers Claude Code. Maintain a
  deployment collects upgrades, backups, credential rotation, quarantine,
  troubleshooting, and teardown. Secure a deployment collects stored data,
  credential authority, network exposure, and release checks. Retrieval setup
  lives only in Continue a task with captured evidence, and Measure agent work
  absorbs the lifecycle report. Remove Validate a deployment and Review release
  verification. Move Profile reports and Derivations to CONTRIBUTING.md as a
  maintainer procedure.

### Contributor checks

- Generate CLI defaults and lookup indexes, API parameter constraints and
  nested request types, and links to canonical schemas. Correct reference
  descriptions of JSON values, capture timestamps, CI run identity, and
  Quarantine revisions. The optional reference hook also refreshes consumer
  compatibility when profile sources change.
- Test the pi shim against pi-coding-agent 0.87.1. Align the continuation
  comparison's exact version check and task-selection tests with the lockfile.
- Centralize repository agent skills in `.skills/`, including release preparation
  and publication. Route every skill from `AGENTS.md` and remove the repository
  Claude Code settings so agents can read the same procedures across harnesses.
  Require verification of the README PyPI badge during release closeout.
- Run the complete installed release rehearsal once per pull request instead of
  repeating it in the serial test pass. The rehearsal script checks the
  installed module locations, identities, and hashes that the repeated test
  checked, so tag releases enforce them too. Worker cleanup tests use a
  controlled process tree plus one installed-server interruption, and runtime
  failure tests share one validated build.
- Give packagers 14 days to ship an upstream runtime patch before the security
  gate fails. The OpenSSL 3.5.9, 3.6.5, and 4.0.3 releases on 2026-09-29 failed
  every client and gateway scan while no Wolfi, `cryptography`, or uv build
  carried them. The window starts at the first patch that is newer than the
  installed runtime, and the runtime evidence records each pending patch and its
  deadline. Fixes that a vulnerability scanner reports still fail at once.

## 0.3.0 — 2026-09-27

### Deployment

- Move the contributor Compose runbook from `docker/README.md` to
  [Rehearse the single-host Compose deployment](docs/operate/deploy.md)
  and publish it with the operator docs.
- Install EC2 deployments from a published Sediment package version, with the
  published PostgreSQL and Traefik images. Remove the source checkout and local
  image builds from the operator procedure. Document systemd startup,
  persistent data, and package upgrades.
- Stop a failed command block in Deploy Sediment, the Quickstart, or the
  Compose rehearsal without closing your terminal. The blocks chain their
  commands instead of calling `exit 1`.
- Publish the EC2 and Traefik setup as its own page, Deploy Sediment on EC2
  with Traefik. Deploy Sediment keeps the existing-host installation and the
  enrollment, upgrade, and data-handling procedures that both pages share.
- Add `create_deploy_env.py --domain` for a single-host pilot with PostgreSQL,
  the API, LiteLLM, and Traefik HTTPS. Generate private credentials, prompt for
  provider access, and configure one hostname with automatic certificate renewal.
- Wait for gateway readiness during Compose startup. Return 401 for missing or
  incorrect gateway keys without importing the removed Prisma dependency.
- Document checkout permissions required by the private credential generator
  on Ubuntu.
- Exercise both gateway protocols, streaming capture, HTTPS routing, credential
  boundaries, request limits, and persistence in an opt-in Compose acceptance test.

### Command line

- Keep concurrent enqueues to the transport buffer on macOS from declining
  with `storage_unavailable`. On APFS, racing opens that create the shared
  enqueue lock could fail. Callers that allow a direct fallback then sent the
  payload without buffering it. Enqueue creates the lock exclusively and opens
  the existing file when another publisher creates it first.
- Show the compact Sediment logo with `sediment --version` on supported
  interactive terminals, in the terminal's own text color, followed by the
  version number without a name or website footer. Preserve version-only output for pipes,
  `NO_COLOR`, `TERM=dumb`, narrow terminals, and unsupported text encodings.
- Read a missing `--mirror-path` without creating it. Reports and exports treat
  every mirror there as absent instead of writing lock files under that path,
  or failing when the path can't be created.

### Contributor checks

- Skip the artifact scans for pull requests that change only Markdown under
  `docker/` or `security/`, such as the gateway README. No image or scanner
  verdict depends on Markdown.
- Route agents through `AGENTS.md` alone. Claude Code reads it directly, so
  remove `CLAUDE.md` and the `SessionStart` hook that repeated it, and stop
  requiring `CLAUDE.md` in the docs check. Prune the router and correct its
  package map, ingest routes, and tooling notes.
- Test the pi shim against pi-coding-agent 0.86.1 and read its transcript-based
  tool declarations in the native test harnesses. Align the continuation
  comparison's version check with its locked evaluation image.
- Run the Python suite on four pytest-xdist workers. The PostgreSQL role
  contract runs alone first, and the deadline-bound installed rehearsals run
  alone last. Start the local-server platform checks beside the suite instead
  of after it. Keep the Intel macOS runner's libraries so that the job no
  longer compiles OpenSSL from source.
- Bind security dispositions to a review digest of the image build inputs
  instead of all production source, so that application changes no longer
  invalidate every review. Scan artifacts on pull requests only when a scan
  input changes; `main`, a daily run, and releases always scan, and a failure on
  `main` opens or updates one tracking issue.
- Run the required workflows on merge-queue groups.
- Update setup-uv to 10.2.0, uv to 0.12.19, and TruffleHog to 3.97.9. Keep the
  TruffleHog action, executable, and complete-tree scanner image pins aligned.

### Installation

- Ship the MIT-licensed pi extension in the CLI wheel and source distribution.
  `sediment install` registers it without a checkout or npm dependencies.
  With pi present, `doctor` fails when the extension is missing or unregistered.
  `sediment uninstall --agents` removes the registration.
- Load managed capture settings inside Cursor hooks so desktop Agent writes
  don't depend on inherited shell variables. Preserve process-owned settings
  with `install --no-env`. Doctor checks the managed file; capture failures
  retain Session markers and report content-free diagnostics.
- Refresh the Python 3.12.14 and PostgreSQL 17.11 container image digests.
- Use the maintained Hugging Face Hub 2 release in the gateway. Declare and test
  Tokenizers compatibility with that exact version without changing its code.
- Backport CPython's archive hard-link fix to the gateway's released Python
  runtime. Guard the patch against vendor source changes and retain its exact
  file identity in security evidence.
- Keep client installations on the reviewed SQLAlchemy 2.0 series. Pin the
  gateway's reviewed OpenSSL and supporting packages so rolling repository
  updates don't introduce an OpenSSL configuration-file conflict.
- Update the supplied gateway to LiteLLM 1.103.0, the release that the
  latest-stable security gate requires. The guarded vendor patch covers the
  Prisma SQLSTATE lookup that 1.103.0 adds and returns `None` from it when
  Prisma is absent. Remove the Vertex speech SDK that this release adds, which
  the gateway doesn't use. Drop the MCP 1.30.0 override: the vendor image ships
  the MCP 2.2.0 release that LiteLLM 1.103.0 requires.

- Wait for API health in Docker deployment instructions. Support separate
  Compose project image tags and loopback ports for local pilot rehearsals.
  Include operator volumes in the deployment teardown command.
- Generate named pilot capture credentials with repeatable `--ingest-client`
  options. Capture-only installation points developers to ingest enrollment.
- Let deployment smoke checks use the generated operator credential when the
  legacy bearer token is unset.
- Verify capture-only logins in `sediment doctor` without requiring an operator
  credential. Use the doctor user agent when verifying sourced ingest credentials
  through ingress filters. Operator containers no longer rerun role provisioning.
- Add an opt-in Docker rehearsal covering fresh installation, enrollment,
  synthetic capture, duplicate delivery, restart persistence, and cleanup.
- Discover Homebrew's PostgreSQL client library in release rehearsal and test
  setup, matching local server startup without an extra PATH adjustment.

## 0.2.0 — 2026-09-23

### Contributor checks

- Exclude HTTP(S) URLs from local documentation-path checks. Upstream evidence
  links no longer fail as missing Sediment files; local paths remain checked.
- Route changes to the root `README.md` through the existing prose checks in
  continuous integration (CI). Mixed changes, executable files, symlinks,
  deletions, renames, manual runs, and unavailable Git history retain full
  validation.

### Operational evidence

- Stream keyword retrieval one call at a time for fixed and granted Sessions.
  Raise keyword source capacity to 64 MiB and 16,384 parts with an 8 MiB row
  bound and a separate 32 MiB candidate-state budget. Completed answers retain
  exact version-1 ranking, references, counts, and Quarantine behavior. State
  overflow refuses the complete request; factual exact-read limits stay independent.
  Reuse bounded compiled encoding schemas while validating every value; pi
  accepts complete scans through 16,384 parts and preserves the closed
  state-capacity refusal without echoing server content.
- Declare the pilot target as 100 Sessions per week, 100 calls per Session, and
  24 weeks of history. Add resource-free workload planning with explicit limits
  and concurrent exact retrieval to the capture/report/export rehearsal.
  A declared profile does not establish passing capacity.
- Defer migration-only imports during evidence reads. Reject batches of earlier
  Pushes with a native Git ancestry proof before exact owner checks; uncertain
  and divergent batches retain existing range checks.
- Use indexed organization-wide identifier witnesses for scoped model and
  lifecycle report Decision attachment. Historical ambiguity and Quarantine
  remain complete; more than 30,000 requested identifiers refuses the report.
- Add a PostgreSQL storage calibration with repeated and varied message content,
  measured native compression, separate capacity refusals, and verified native
  backup/restore. Distinct Facts and the physical production schema stay intact.
- Let evidence use both existing query/report worker slots. The total remains
  two active reads per API process, with immediate capacity refusal for a third.
  Reports no longer have a reserved slot. Deadlines, cleanup, source limits,
  authority, and Quarantine checks remain unchanged.
- Add grant-scoped factual inventory, manifest, and exact part reads with native
  pi tools. Consumers can inspect authorized evidence independently of keyword
  selection, including uncommitted requirements, failed attempts, and readable
  reasoning. Exact fetch preserves occurrence identity and checks Quarantine
  on each request while avoiding unselected calls and message sides.
- Load report and forge handlers only for their worker operations. Add a
  reproducible agent-evidence benchmark with separate successful latency,
  capacity refusals, database plans, memory, and concurrent capture checks.

- Add bounded candidate discovery across an operator-authorized set of up to
  32 Sessions, with exact previews and optional repository-qualified commit
  witnesses. Pi can discover a source and retrieve its context under the same
  restricted credential. Aggregate source limits, counted output omissions,
  and fresh authorization and Quarantine checks preserve the evidence boundary.
  The fixed-Session tool remains the default; no learned selector is added.
- Add pi's opt-in `sediment_retrieve_context` tool and `POST /query/context` for
  keyword-selected exact evidence from one configured previous Session. Restrict
  retrieval credentials to that Session, preserve Quarantine and exact references,
  and bound complete source reads and whole-part responses. Reads persist nothing
  and don't change Attribution or training export semantics.
- Add a private, isolated pi continuation comparison with three repeated arms,
  enforced transport budgets, captured source verification, and independent
  final checks. Report live outcomes separately from automated contract tests.
- Add `--task env-profile` for a separate environment-profile parsing comparison.
  Freeze task selection and require it to match the source. Preserve the default
  invoice fixture, generation settings, attempt budgets, and acceptance rules.
- Add `--task shipment-totals` for instructed retrieval before task work. Its
  post-run check requires successful source retrieval before the first edit,
  write, or shell invocation. This protocol measures instructed retrieval and
  application, not an autonomous decision to retrieve.
- Preserve empty assistant content during pinned pi evaluation replay so the
  strict captured-prefix check can verify the single-user, text-only baseline.
- Add a native tool preflight with three fresh read, edit, and shell cycles on an
  unrelated fixture. An optional fourth cycle verifies retrieval against an
  accepted source Session, exact references, and subsequent result consumption.
  Passing this check doesn't establish continuation benefit.
- Reserve the ingest client name `retrieval`. Rename an existing client with that
  name before upgrading. Retrieval configuration validates even in development
  mode; changing the source Session requires rotating its token.
- Scope commit Attribution to the requested commit before loading call content.
  Stream Push metadata, retain the earliest eligible owner, and read only its
  candidate windows. Compact repeated repository evidence into original source
  witnesses while preserving names, ambiguity, historical bounds, and Quarantine.
  Captured observations supply note Sessions even when the eligible map is empty;
  mutable Git notes cannot alter a historical commit investigation.
- Investigate a commit without loading unrelated Inference call inputs and raw
  payloads. Supporting reads select exact-commit observations and CI outcomes,
  and decisions from the inferred calls' Sessions. Decision attachment preserves
  organization-wide call ambiguity, Quarantine, and historical boundaries.
  Indexed call-identifier lookup preserves ambiguity without parsing unrelated
  outputs. It retains at most two visible Fact witnesses per requested identifier;
  Attribution keeps its separate payload limits. A physical identifier table and
  parent count migrate from retained Facts, requiring a maintenance window.
  Canonical Fact schemas and complete bundle/report identity reads stay unchanged.
- Inventory a Session, inspect captured Inference-call structure, and fetch up to
  32 exact parts through operator-authenticated API routes and `sediment evidence`.
  Reads enforce fixed source and response limits and recheck Quarantine. The CLI
  publishes a private packet without overwriting an existing destination.
- Document controlled agent continuation with preserved workspace state. Evidence
  reads add no model dependency, persisted domain state, or training interpretation.

### Dependency maintenance

- Remove Expat from the API image. Its only consumer was `git-http-push`,
  which mirror fetches never use; Python's `pyexpat` bundles its own copy. The
  image label `io.sediment.removed-packages` records both removals, so the
  disclosed Bookworm Expat advisory no longer needs a disposition.
- Update the supplied gateway to LiteLLM 1.102.1 and verify the guarded vendor
  patch against its release source.
- Update the supplied gateway to fastapi-sso 0.23.0 to follow upstream's
  latest-release security support policy.

## 0.1.0 — 2026-09-21

### Installation

- Install the PyPI CLI and maintained host libraries through
  `curl -fsSL https://sediment.so/install.sh | sh`, then start with
  `sediment server`. macOS database commands discover Homebrew's keg-only
  PostgreSQL client library without a shell PATH change.
- Use `--capture-only` to install the CLI for an existing deployment without
  installing local-server libraries.

### Local server

- Start a local API and PostgreSQL database with `sediment server`. The command
  downloads verified PostgreSQL binaries, provisions database roles, and keeps
  data and credentials under `~/.sediment/server`. Ctrl+C stops both processes;
  a later start preserves the data. An explicit bootstrap database URL retains
  external database support.

### Dependency maintenance

- Update Python dependencies, consumer compatibility pins, Node 24 typings, uv,
  and GitHub Actions. Preserve Python 3.12, PostgreSQL 17, Node 24, and the
  existing Ruff rule selection.

### Initial public source

- Capture inference calls, Developer decisions, Edit observations, Retry linkages,
  pushes, repository changes, and CI outcomes as immutable Facts.
- Store Facts in PostgreSQL and derive Attribution, accepted-work lifecycle,
  model outcomes, Attributed completions, and Rollouts from retained evidence.
- Export training rows for DPO, SFT, diff-SFT, Recovery, and RLVR with versioned
  Evidence recipes, source metadata, and deterministic validation.
- Provide source installation, opt-in agent capture, self-hosted deployment,
  bounded Derivation execution, deployment verification, public vulnerability
  reporting, and contributor verification procedures.

- Provide a restricted Anthropic gateway based on LiteLLM 1.102.0. The supplied
  image excludes database clients and PgBouncer.

See [Quickstart](docs/quickstart.md) to install and start Sediment and
[Contributing](CONTRIBUTING.md) for development and reporting guidance.
