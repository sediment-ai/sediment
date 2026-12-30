# Sediment domain vocabulary

Use these terms for domain concepts. Keep literal identifiers intact.
See the [architectural decisions](docs/adr/).

## Glossary

### Fact
An immutable observation. Only Facts persist as domain state. _Avoid:_ "event" for stored rows (events arrive, and Facts are stored).

### Verified source (`AttestationSource`, `attestation`)
The authority the API verified for a claim. Storage persists it on CI outcomes, Compute allocations, Session-to-commit observations and Tool-call observations. A scoped token supplies `client_self_asserted`, `gateway`, `ci_integration` or `platform`. A valid signature for the configured forge host supplies `forge_hmac`. A provider name or a link to a Push cannot change this source. See [ADR 0032](docs/adr/0032-fact-clocks-attestation-and-native-json.md).

### Receipt time (`captured_at`)
When the server received a Fact. It alone decides what an `as_of` read can see. _Avoid:_ using it to order source events.

### Event time (`occurred_at`)
When the source says the event happened, or null when it doesn't say. _Avoid:_ filling it from the receipt time or the gateway's `observed_at`.

### Session (`sessions` table)
The aggregate root for developer Facts. The table holds only the organization and Session ID. Visible Facts determine whether a Session exists, its earliest and latest receipt times and its user. Multiple known users clear `user_id` and set `user_id_conflict` until the conflict leaves the visible evidence. _Avoid:_ treating `session_id` as an opaque string to thread through — it is an entity.

### Training bundle
A frozen Derivation run for offline export. [Bundle v10](docs/adr/0030-scoped-training-evidence.md) declares complete selected Session identities and evidence for the repositories it names.

### Inference call (`InferenceCall`)
One model exchange with ordered, typed input and output messages. `actor_kind` distinguishes a human from a fleet agent. Only `user_id` supplies a Session user. The fleet name stays in `agent_id`. _Avoid:_ "completion" for the Fact, "log", "trace", "request", "gateway event".

### Basic redaction
The storage guard replaces recognized keys and bearer credentials with `[REDACTED_CREDENTIAL]`. Review sensitive content separately. _Avoid:_ "secret scanner" — the fixed patterns don't claim comprehensive secret detection.

### Ingest transformation (`IngestTransformation`)
The audit of one change that capture made to content: a redaction, or a replacement for a value that PostgreSQL can't store. Changed content doesn't train. _Avoid:_ copying the original value into it.

### Model call id (`model_call_id`)
The gateway's identifier for an Inference call. The upstream service reports a separate `upstream_response_id`. When present, it supports deduplication within its Session. _Avoid:_ `call_id`, which doesn't say which namespace it means.

### Call reference (`call_ref_kind`, `call_ref_id`)
A pointer from a decision or an edit to one call in the same Session. The kind is `model_call` or `tool_call`. It attaches only when exactly one visible call in the Session has that ID in that namespace. _Avoid:_ guessing a missing kind; matching equal text across namespaces or Sessions; narrowing to a cohort before checking uniqueness.

### Tool-call part (`ToolCallPart`)
An ordered response part with `type="tool_call"`, `id`, `name`, and `arguments`. Null arguments mark a malformed or missing object. `arguments_raw` retains the supplied value and `degradation_counts` records the loss on the Inference call. _Avoid:_ "function call" (the OpenAI wire name for one source shape, not the normalized part), `input` on the canonical contract.

### Reasoning part (`ReasoningPart`)
A readable `type="reasoning"` part with `content`. Opaque continuation data stays separate. _Avoid:_ provider wire names such as "thinking block" for the canonical part, and treating opaque continuation state as readable content.

### Translator
A source adapter that maps wire data to normalized Facts. _Avoid:_ "parser" (a translator normalizes onto the Fact shape, not merely parses the wire payload).

### Keyed / keyless Fact
A source-keyed Fact carries the producer's event ID. A naturally keyed Fact has other fields that name only one occurrence. A UNIQUE index enforces both. Keyless Facts insert freely, because nothing proves that two deliveries are one event. A reused event ID with different content is a `source_event_conflict`, not a duplicate. See the [identity matrix](docs/adr/0003-database-enforced-fact-identity.md#identity-matrix). _Avoid:_ an identity made from a receipt time, a missing field or a payload digest.

### Agent harness (`AgentHarness`, `agent_harness`)
The coding agent that captured a decision, observation, refusal, or retry. _Avoid:_ bare `source` for this provenance.

### Interaction mode (`InteractionMode`, `interaction_mode`)
The edit interface, either `agent` or `inline`. _Avoid:_ `surface`, harness names as interaction modes.

### Developer decision (`DeveloperDecision`)
What happened to a proposed change. Its `verdict_kind` says who decided. A person gives `explicit_accept` or `explicit_reject`. The harness gives `implicit_apply` without asking. A configured rule gives `policy_deny`, and an automated classifier gives `auto_classifier_deny`. _Avoid:_ treating a denial by a rule or classifier as human judgment; treating an automatic apply as approval; "feedback", "signal" (retired "developer signal").

### Tool-call observation (`ToolCallObservation`)
One half of a tool call that Claude Code or Codex reported: the verdict (`phase="decision"`) or the outcome and its input (`phase="result"`). A Derivation matches the halves into Developer decisions. See [ADR 0033](docs/adr/0033-split-tool-call-facts.md). _Avoid:_ counting a half as a decision; "pending" for a half without its counterpart.

### Edit observation (`EditObservation`)
One part of an applied edit and the file contents at one later moment. A later reading is another observation. The `operation` is `create`, `replace`, `delete` or `rename`. _Avoid:_ "edit outcome", "survival fact"; claiming `create` when the source doesn't say that the file was new.

### Vendor retention observation (`VendorRetentionObservation`)
A retention score that a vendor measured and reported, with its metric and window. _Avoid:_ reading it as a decision or as human approval.

### External line counts (`external_lines_added` / `external_lines_removed`)
Counts of lines changed outside agent edits during an observation window. The window opens when a hook reads the file after an edit. Missing coverage leaves counts absent. _Avoid:_ "human edits" and "manual corrections". Never read absent as zero.

### Rejected edit (`RejectedEdit`)
One part of the proposed text of an edit that a developer refused. _Avoid:_ "failed edit", because a tool failure is not a refusal. Do not assume it is already a DPO rejected side.

### Retry linkage (`RetryLinkage`)
A human refusal and a later accepted retry in the same Session and Agent harness. _Avoid:_ "retry pair" when referring to the Fact, and any claim that the relationship is a training label.

### Compute allocation (`ComputeAllocation`)
The platform's report of Session CPU and memory limits. _Avoid:_ "resource request" for the Fact; "autoscaling event".

### Allocation source (`ComputeAllocationSource`, `allocation_source`)
Who chose the allocation. Compare sources separately to limit selection bias. _Avoid:_ reading an `agent_request` difference as the effect of compute.

### Edit retention score (`EditRetention`, `edit_retention_score`)
A score from 0 to 1 derived from the latest visible reading of each edit part. A deletion scores 1 when the removal held and 0 when the text returned at the same site. Unknown evidence leaves the score absent. A partial or vendor score keeps its own source label. It can lower Confidence but never grants eligibility. _Avoid:_ `survival_rate` or `survival_window_ms` as normalized Fact fields; those names describe vendor wire data, not the canonical value.

### Fate (`Fate`, `EditFate`)
A diagnostic classification of retention as `deleted`, `partially_modified`, or `unmodified`. _Avoid:_ treating Fate as a training label or interpreting external line changes as human changes.

### CI outcome (`CIOutcome`)
The terminal result of one continuous integration run attempt on a commit. _Avoid:_ "build result", "status".

### CI resolution (`CIResolution`)
Per-workflow evidence ordered by provider attempt, plus an optional aggregate under `CommitVerdictPolicy`. A `WorkflowKey` scopes an ID or path to a repository lifetime, branch, provider and CI instance. _Avoid:_ "latest CI outcome"; treating fact ordering as attempt ordering; persisting a resolution.

### CI reliability
A trust value from 0 to 1 that can discount Confidence without changing the verdict. _Avoid:_ "reward"; using reliability as a verdict.

### Repository identity
A tenant-scoped `RepositoryIdentity(provider, host, repository_id)` identifies one repository lifetime. _Avoid:_ treating a name or Git history as a repository lifetime.

### Repository rename (`RepositoryRename`)
A forge receipt for a name change within one Repository identity. _Avoid:_ a persisted alias map or an inferred current-name record.

### Representative repository label
The display name of an identity: its only name, or the name that its visible renames end on. When the evidence can't settle it, the label is the smallest name and counts as ambiguous. _Avoid:_ "current repository name"; attaching evidence or choosing a Mirror by label; ordering names by capture time.

### Interned repository
The immutable `repositories` row that stores one Repository identity for the Facts that reference it. _Avoid:_ treating the row as evidence, or exposing its `repository_pk`.

### Push (`Push`)
A forge receipt with repository, ref, and before and after commit identifiers. _Avoid:_ storing diffs on the push; reading an unlisted commit as absent unless its commit coverage is `complete`.

### Session-to-commit observation (`SessionCommitObservation`)
One verified source's first report that a Session reached a repository-qualified commit. It proves its own repository and needs no Push. _Avoid:_ "attribution observation"; backfilling capture time from a Push timestamp.

### Pull request merge (`PullRequestMerge`)
A forge receipt with final head, target branch, and merge commit. _Avoid:_ "accepted commit"; storing the pull request diff or review text on the Fact.

### Pull request revision (`PullRequestRevision`)
An observed head and target boundary, optionally with the preceding head. _Avoid:_ "commit mapping"; inferring membership from timestamps; persisting a derived mapping.

### Quarantine (`QuarantineRecord`, `fact_quarantine`)
An append-only exclusion or release. The latest action controls visibility to Derivations and exports. _Avoid:_ "delete" and "purge" for Fact removal, because facts are never deleted; `quarantine_state`; treating quarantine as a mutation of the fact.

### Mirror
A local bare Git repository with branches and pull request heads, scoped by Repository identity.

### Derivation
A pure function of Facts and Policy. Recompute its output when either changes. _Avoid:_ "backfill", "healing" (ordering-dependent repair concepts — Derivations make them unnecessary).

### Policy (`*Policy`, `policy_version`)
Frozen parameters for a Derivation. `DerivationPolicy` defines the shared TOML contract. _Avoid:_ "config", "settings" (env-loaded `BaseSettings` are a different layer).

### Evidence recipe
A versioned rule for interpreting evidence for one objective's eligibility, label, or Reward. _Avoid:_ an unlabeled mixture of human judgment, edit retention, and CI outcomes; "all signals" as a recipe.

### Canonical schema
A versioned wire contract with a stable JSON Schema Draft 2020-12 `$id`. _Avoid:_ using `recipe_version`, `policy_version`, or an Alembic revision as a row schema version.

### Compatibility profile
A versioned mapping from a Canonical schema to one consumer contract. _Avoid:_ treating a target name such as `swe-bench` as a claim of compatibility with every consumer release.

### Label source
The named evidence for a categorical target on each side of a preference pair. _Avoid:_ mixing human and CI sources in one pair; reading a source as a downstream sample weight.

### Eligibility source
The evidence that admits a supervised target, such as `explicit_accept` or `edit_retention`. _Avoid:_ a broad positive classification; treating a veto or Confidence as an eligibility source.

### Provenance
Structured `policy_version`, `quarantine_revision`, and full `policy_digest` on a derived artifact. _Avoid:_ compact provenance strings; `quarantine_state`; digest prefixes.

### Grain
The unit an aggregation counts. Commit Grain counts distinct commits by default. _Avoid:_ conflating grain (the policy choice of what counts as a trial) with CI trial (the specific dedup unit that choice resolves to).

### CI trial
One repository-qualified commit with CI evidence, regardless of how many calls share it.

### Fail-soft
Skip malformed inputs, count reasons, and retain valid siblings. Never fabricate missing evidence. _Avoid:_ "best-effort" without naming what degrades.

### Seam
An internal boundary where callers can substitute an implementation. _Avoid:_ "hook", "plugin" — an installed client-side mechanism (see Attribution stamper) is a different kind of extension point.

### Harness
A qualified runner, such as the Agent harness or simulation harness. _Avoid:_ bare "harness", and "the sediment harness" for the agent docs layer — say "agent docs layer".

### Attribution
A derived association between an Inference call and a commit. _Avoid:_ "correlation", "match record", "link", `score`, "Tier 0"/"Tier 1".

### Attribution source (`attribution_source`)
The wire value `git_notes` denotes captured Session-to-commit observations. `jaccard` denotes token overlap. _Avoid:_ `notes`, "tier", "match type".

### Merge retention (`MergeRetention`)
A diagnostic measure of attributed additions that survive at final head and merge. _Avoid:_ "correctness score"; using it as training eligibility.

### Session compute timing (`SessionComputeTiming`)
A comparison of final Compute allocation with gateway call intervals and gaps. _Avoid:_ "tool time" for between-call time, because a person waiting lands in the same gap; "task" for the Session unit.

### Attribution stamper
The post-commit zipapp command `sediment stamp` submits pending Session markers over HTTP. _Avoid:_ "hook" alone.

### Attributed completion (`AttributedCompletion`)
The canonical artifact for one Inference call with resolved decisions, retention, and Verifier results. _Avoid:_ "labeled completion", "triple", "clean triple"; building any export directly from Facts (sole sanctioned exception: the Recovery pair, whose commit-pair shape cannot project out of a canonical artifact — ADR 0004).

### Unique-or-drop
Attach evidence only when exactly one candidate qualifies. Drop ambiguous attachments. _Avoid:_ "best guess", "first match" for this behavior — it is a deliberate drop, not a heuristic pick.

### Outcome report
A per-model comparison over Attributed completions from `sediment report model`. _Avoid:_ "dashboard" — there is no persisted or served dashboard, only a report over a fresh read.

### Reversal detection / stratification
A check for aggregate comparisons that reverse within repository groups.

### Attribution rate
Attributed calls divided by captured calls for a model. Missing evidence makes this a lower bound. _Avoid:_ `survival_rate`; confusing this report-level attribution metric with the per-decision edit retention score.

### Rollout
The canonical Session trajectory with ordered Turns grouped into Segments. _Avoid:_ "trace", "transcript" (a rollout is derived from inference-call facts, not captured).

### Turn
One request and response with associated tools and decisions. _Avoid:_ "step" and "message" (a turn *contains* messages).

### Segment
A chain of Turns whose inputs replay the preceding typed conversation and output. _Avoid:_ treating rows of the same Rollout as one continuous trajectory.

### Eval split (`split`)
A deterministic Session-level holdout. A normalized SHA-256 value below `eval_fraction` selects evaluation. _Avoid:_ treating the split as stored — it is recomputed, never persisted.

### Training row (`DPOPair`, `SFTSample`, `DiffSFTSample`)
A trainer projection under one Evidence recipe. Keep audit evidence separate. _Avoid:_ "example"; putting evidence fields into the trainer input; deriving a downstream sample weight in an exporter.

### Prompt bucket
The group of identical prompts and models within which the exporter forms preference pairs.

### Recovery pair (`RecoverySample`)
The last clean failure and next clean pass on a strict Git descendant in one workflow lineage. _Avoid:_ treating a same-commit rerun (flaky test) as a recovery; pairing across different workflows.

### Retry/regenerate pair
A proposed pairing of a response with its replacement within a task. Sediment doesn't export it.

### Verifier
A mechanism that evaluates a candidate, such as a CI workflow. _Avoid:_ using "reward" for the mechanism.

### Verifier result
An observed evaluation outcome. `CIOutcome` records this Fact. _Avoid:_ "reward result".

### Verification configuration
Operator-supplied instructions for running a Verifier again. _Avoid:_ "rerun command" and inferring it from workflow YAML.

### Reference patch
A historical diff from `base_commit` to the attributed commit in the Mirror. _Avoid:_ "gold patch", which falsely implies correctness.

### Reward
A numeric reinforcement learning target. NeMo Gym maps resolved passes to 1 and failures to 0. _Avoid:_ using Reward for a CI outcome, Verifier, Verification configuration, CI reliability, or confidence.

### Confidence
The evidence ladder's value from 0 to 1 for an Attributed completion or Training row. _Avoid:_ "reward ladder" (legacy phrasing; the code says confidence ladder); conflating with Reward (a numeric reinforcement-learning value).

### Downstream sample weight
A trainer-defined coefficient. Version the mapping and honor zero reliability. _Avoid:_ using "confidence", "reliability", and "weight" interchangeably.

### Confidence floor
The minimum `SFTPolicy.min_confidence` (default 0.6). Count exclusions as `below_confidence_floor`. _Avoid:_ confusing with Quarantine — a Confidence floor skip is a per-export eligibility rule over a visible Fact, not Fact exclusion.

### Org / tenant (`org_id`)
The deployment's isolation boundary. `normalize_org_id` folds case to match `^[a-z0-9][a-z0-9._-]{0,63}$`.
