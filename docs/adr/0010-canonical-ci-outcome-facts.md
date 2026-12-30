# ADR 0010 — CI outcomes preserve provider evidence

Status: accepted; [ADR 0032](0032-fact-clocks-attestation-and-native-json.md) adds the CI instance host, pull request
numbers and verified source to run identity.

[ADR 0019](0019-repository-identity-and-renames.md) amends repository qualification
and the forge-instance namespace for run identity. Attempt semantics remain.

## Context

Sediment needs one vendor-neutral CI fact that preserves what a provider
reported without turning that observation into a quality judgment. A result
vocabulary must preserve timeouts, infrastructure errors, skips, and unknown
provider results. Run identity must distinguish retries that share a URL.

[CDEvents 0.5](https://github.com/cdevents/spec/tree/v0.5.0) defines
vendor-neutral event and subject identity, source event type and version, and
finished build and test semantics. The
[OpenTelemetry CI/CD semantic conventions](https://opentelemetry.io/docs/specs/semconv/cicd/cicd-spans/)
distinguish `success`, workload `failure`, CI-system `error`, `timeout`,
`cancellation`, and `skip`. OpenTelemetry also treats `error.type` as structured,
low-cardinality evidence. Neither standard defines Sediment's repository and
commit attribution keys, tenancy, quarantine behavior, or immutable fact-store
contract.

## Decision

`CIOutcome` remains a Sediment-owned immutable fact aligned with CDEvents and
OpenTelemetry semantics. It is not a native CDEvents or OpenTelemetry wire
shape. [ADR 0019](0019-repository-identity-and-renames.md) defines the Fact
payload version and repository identity additions.

Every CI outcome requires the provider-issued pipeline `run_id`, unique within
the deployment organization and normalized provider namespace. A positive
nullable `run_attempt` distinguishes retries; absence remains null. PostgreSQL
deduplicates each verified source's report of one attempt under
ADR 0032. `run_url`
remains an optional location. `workflow_id` identifies the provider's workflow
definition; `workflow_name` and `workflow_path` remain descriptive and
repository definition fields.

`CIResult` contains `passed`, `failed`, `error`, `timed_out`, `cancelled`,
`skipped`, `neutral`, and `unknown`. Only `passed` and `failed` are binary CI
verdicts; neither proves code quality. Translators preserve the provider's exact
terminal value in `provider_result`. They populate `error_type` and `reason`
only from structured provider evidence. They never parse logs to invent either
field.

`source_event_type`, `source_spec_version`, and `source_event_id` preserve the
source contract when the sender supplies it. GitHub workflow-run capture uses
`github.workflow_run.completed` as the event type and keeps the complete
workflow-run object in Basic-redacted `raw`. Capture retains every valid
number in `workflow_run.pull_requests`. Only an explicit, timezone-aware
`workflow_run.completed_at` can supply the provider completion instant.
The standard GitHub run payload omits that field, so `occurred_at` usually
stays null. A start, update or receipt time cannot date completion.

`POST /ingest/ci` requires the sender to declare the normalized `provider` and
provider-issued `run_id`. Sediment does not infer either value from `run_url`.
The route accepts the optional structured evidence and does not require
`run_url`. GitHub webhooks and the vendor-neutral route produce the same fact
model. The GitHub adapter selects `github_actions` and maps `workflow_run.id` to
`run_id` from the signed webhook payload. On the vendor-neutral route,
`provider`, `run_id`, and source-event fields are assertions by the
bearer-authenticated integration; Sediment does not verify them against the CI
provider.

Derivations may use attempts and structured error evidence to assess reward
eligibility or suspected flakes. They must remain pure functions over facts and
policy. A failure followed by a pass is evidence for a flake assessment; it is
not an immutable `is_flake` fact. CI-system errors, timeouts, cancellations,
skips, neutral results, and unknown results remain visible but neutral unless a
versioned policy explicitly interprets them.

Apply the visibility boundary before comparing copies of a Fact. Collapse
identical copies. If one outcome ID names incompatible evidence in the same
tenant, decline every run it claims, even across different attempt numbers.

Resolve each provider run within its tenant, forge provider and host, CI
provider and `ci_instance_host`. All attempts must name the same repository
lifetime, commit, branch and workflow metadata. Receipts of one attempt
complete each other, so an omitted field doesn't contradict a known one
([ADR 0032](0032-fact-clocks-attestation-and-native-json.md)). A value
missing from every receipt of only one attempt counts as a run conflict.
Never borrow fields from a sibling attempt.
An absent attempt number sorts before numbered attempts. Sort retries by
`run_attempt` alone. Receipts of one attempt must agree on the result and
any supplied completion instants. Retain their verified sources and IDs,
but count the attempt once. Prefer verified sources (`FORGE`, `CI`) over
self-asserted receipts; among verified sources, prefer a dated receipt, then
a signed forge receipt, when selecting an equivalent evidence reference.

Each `WorkflowCIResolution` keeps the last binary verdict, non-verdict
evidence and reliability. A retry that changes verdict defaults to reliability
0.0. Clean runs default to 1.0. The commit takes the minimum reliability
when [ADR 0011](0011-training-objectives-own-evidence-interpretation.md)
supplies a verdict. Count repository declines per source outcome, disputed
runs per run and ambiguous aggregates per commit.

A disputed run can invalidate a surviving verdict from the same workflow.
Carry that verdict's outcome ID in `disputed_ci_outcome_ids` on Attributed
completions and Rollouts. Reapply the dispute before aggregation on replay.
All artifacts carrying a receipt must agree on its dispute status.

Recovery follows a `WorkflowKey` within one repository lifetime, branch,
CI provider and CI instance. Use a workflow ID when present, otherwise a
path in a separate namespace. Names alone cannot identify a workflow.
A disputed or flaky check breaks a transition. A cancellation can intervene.
Agreeing runs on one commit describe the same transition. Cite the last
dated failure or first dated pass, then the lowest provider run ID. GitHub
omits completion times, so their absence must not decline a pair.

Git ancestry orders commits. Pair a failure with a pass when each is the
other's only nearest checked commit, and use their full range diff. Decline
and count a failure with several nearest descendants when any of them passed,
and a pass that merges several checked histories. A commit that is abandoned
or absent from the Mirror declines only its own transition. When both
completion times exist, the pass must be later. Missing source time leaves
ancestry authoritative. Receipt time only limits visibility.

RLVR maps a resolved pass to 1.0 and failure to 0.0. It never blends
reliability or a non-verdict into reward. DPO, SFT, diff-SFT, recovery, and
outcome reports consume the same resolver. Training exports keep the
categorical label, CI reliability, and downstream sample weight as distinct
concepts. Consumers must honor reliability metadata; a suspected-flake verdict
can therefore remain categorical and carry a full RLVR reward beside zero
reliability by design.

Derived bundles preserve the canonical Fact under their declared schema
contract. Unsupported bundle versions require recomputation from retained Facts.

Fact and bundle schema versions describe serialized contracts. The bundle's
`implementation_versions` and each derived artifact's `policy_version` describe
recomputable derivation semantics. Those provenance values do not select a
legacy fact or bundle reader.

## Consequences

- Provider-issued run identity and retry identity replace URLs as database
  identity.
- Exact provider results and normalized results remain independently auditable.
- Reports and training projections cannot silently count non-verdict outcomes
  as failures.
- RLVR rollouts preserve the exact CI fact. Verifier projections use only
  `passed` and `failed`; non-verdict outcomes never supply a verifier result.
- Flake and code-causality classifications require separate, recomputable
  policies rather than persisted guesses.
- Recovery cannot treat a suspected-flake failure as a red state that a later
  commit repaired.
- Native CDEvents ingest, task-level facts, test-case facts, and CI log parsing
  remain outside this decision.
