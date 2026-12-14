# How capture works

Agents, gateways, forges, and continuous integration (CI) systems observe different parts of a Session. Capture records each observation independently.

This page explains the capture boundary. For setup procedures, use [Configure local capture](../capture/local-capture.md) or [Roll out managed capture](../capture/managed-capture.md).

## The capture boundary

Developer-side Facts require a real Session. The API validates source evidence and takes the organization from its deployment settings. [Derivations](how-derivation-works.md) interpret the evidence later.

For CI, capture preserves provider run and attempt identity, the exact provider result, a normalized terminal result, and supplied structured metadata.

## Data flow

First-party hooks send native events. Vendors use OpenTelemetry Protocol (OTLP) logs. The large language model (LLM) gateway sends completed calls.

```text
coding agent & git hooks ── first-party Facts ──► POST /v1/events ─┐
vendor OTLP ─── Claude Code, Codex, Copilot ──► POST /v1/logs ─────│
LLM gateway ── successful inference calls ─────► /ingest/gateway ──│
platform ──── Compute allocations ─────────────► /ingest/compute ──┤
forge ──────── Pushes, pull requests, CI outcomes ► webhooks ─────┼─► immutable Facts
                                                                   │
                                  Facts + mirror + policy ─────────┴─► Derivations
```

The API authenticates each ingest path with a bearer token or webhook HMAC. Database uniqueness enforces idempotency when a client or forge redelivers an event.

## Gateway request and capture paths

The gateway handles the model request. Its callback reports the completed exchange independently.

```text
agent ── model request ──► gateway ── provider request ──► model provider
  ▲                          │                                  │
  └──── model response ──────┴──────── provider response ◄──────┘
                             │
                             └── completed-call payload ──► Sediment API
                                                               │
                                                               └──► InferenceCall Fact
```

Capture failure can lose evidence without failing the model request. Gateway routing, retries, and model parameters can still affect responses.

The ingest envelope identifies the capture gateway and carries its completed call payload. Each payload format needs a registered Sediment adapter that normalizes it into an `InferenceCall`. The repository registers only the LiteLLM adapter. Other gateway names in the schema identify the namespace; they don't claim an implemented integration.

## Captured signals

| Signal | Observer | Stored Fact | What it establishes |
|---|---|---|---|
| Inference call | LLM gateway | `InferenceCall` | The model input and output as ordered typed message parts |
| Developer decision | Agent hook or shim | `DeveloperDecision` | Whether an edit-tool call was accepted |
| Edit observation | Session-end hook | `EditObservation` | The applied text and later observed file text |
| Push | Forge webhook | `Push` | Which commits reached a branch |
| Session-to-commit observation | Local `post-commit` hook | `SessionCommitObservation` | When Sediment observed a Session-to-commit relationship |
| Pull request revision | Forge webhook | `PullRequestRevision` | A head and optional preceding head observed before merge |
| Pull request merge | Forge webhook | `PullRequestMerge` | The final head and merged commit boundaries |
| CI outcome | Forge webhook or CI API | `CIOutcome` | One provider run attempt's exact and normalized terminal result |

A Retry linkage connects a refusal to an accepted correction. It supplies identifiers without correction text or a preference label.

## Developer decisions by agent harness

Count Developer decisions in the unit each agent supplies. One human action can yield several Facts or none.

| Agent harness | Decision unit | Evidence limits |
|---|---|---|
| GitHub Copilot | Explicit feedback or inline verdict. Each apply-patch survival bucket adds an implicit verdict. | Positive `survival_rate_no_revert` indicates acceptance. Inline survival, saved feedback, and malformed values don’t count. |
| Claude Code | One `claude_code.tool_decision` per edit tool call. User choices are explicit. | Configuration, hooks, and unknown sources are implicit. Refusals and missing or unreadable results can leave the path empty. Check `OTEL_LOG_TOOL_DETAILS`. |
| Codex | One `codex.tool_decision` per distinct patch path. Only `source=user` is explicit. | A native decision can lack a path. Shell patches require matching in-batch results. Interactive rejection can produce no event. |
| Cursor | One implicit accept per successful Agent `Write`. | No Tab or failure evidence. Requires `conversation_id` and `tool_use_id`. |
| pi | One implicit accept per successful `edit` or `write`. | No explicit gesture or failed execution. |

`accepted_decisions` counts visible accepts. For explicit eligibility, at least one decision must have both `accepted` and `explicit` set.

Native Cursor successful `Write` receipts have a deterministic Fact identity. PostgreSQL preserves the first receipt across redeliveries with later receipt times. Historical random-ID Facts remain unchanged; the first post-upgrade receipt can coexist with one. Cursor's recorded time is hook receipt time, not a supplied execution timestamp.

[Inspect Confidence](../reference/cli.md#sediment-report-label-confidence-inspection) to compare the selected branch and factors for Attributed completions.

Quarantined Facts are absent from Derivation reads. Database uniqueness indexes handle Fact deduplication before Derivation.

## Capture receipts

After an authenticated `POST /v1/logs` completes every storage call, the receiver logs an `otlp_logs_received` receipt with its deployment `org_id`. The HTTP success body remains `{}`. A batch whose log-record body is `sediment.tool_decision`, `sediment.edit_observation`, `sediment.rejected_edit`, or `sediment.retry_linkage` returns 409 before storage and emits no receipt. The receipt separates three units:

- `record_counts` partitions every supplied `logRecords` list entry into `translated` (emits at least one Fact), `untranslated` (an object emits no Fact), or `malformed` (the entry isn't an object). Their sum is `received`. Unsupported and declined records are untranslated. A tool-result record that supplies context but emits no Fact itself is also untranslated.
- `malformed_containers` counts non-list repeated fields and non-object resource or scope entries that prevent record enumeration. Missing repeated fields mean empty lists. Invalid containers don't imply a record count.
- `fact_counts` reports `candidates`, `stored`, and `duplicates` for `developer_decisions`, including zeros. Candidates equal stored plus duplicates. A Codex decision can emit several Facts while counting as one translated record.

After an authenticated `POST /v1/events` completes every storage call, the receiver logs an `events_received` receipt with its deployment `org_id`, `stored`, `duplicates`, closed `skipped` counts, and per-type `fact_counts` across `developer_decisions`, `edit_observations`, `rejected_edits`, `retry_linkages`, and `session_commit_observations`. The HTTP 200 body returns `stored`, `duplicates`, and `skipped`.

A storage failure emits no completed receipt. Earlier storage calls can have committed Facts before the failure. On replay, PostgreSQL uniqueness indexes count those Facts as duplicates while the remaining Facts store. These receipts describe ingest operations; they don't count later quarantine or export exclusions.

## Session identity

Harness hooks know the Session identifier directly. First-party shims carry it in native event fields; vendor OTLP exporters carry it in OTLP attributes. Gateway clients use request metadata or a protocol-specific field that the server resolves.

The server skips an Inference call whose `session_id` can't be resolved. It never stores the call under a placeholder Session. Structured logs name the skip so an operator can distinguish missing capture from an empty Session.

## Commit Attribution

The [Attribution stamper](attribution.md#concurrent-marker-capture) runs `sediment stamp` to submit pending markers as Session-to-commit observations over HTTP. The zipapp writes no Git notes. The historical `git_notes` value identifies an Attribution source.

## Edit retention and external deltas

The client pairs applied text with later file content. The server derives an Edit retention score.

The edit retention deriver uses four-gram containment. The comparison asks what fraction of the model's snippet remains in the larger file, so a symmetric similarity metric would answer the wrong question.

The final Fate Derivation maps that score into `deleted`, `partially_modified`, or `unmodified`. The default policy uses inclusive outer thresholds: scores through 0.1 are deleted, and scores from 0.9 are unmodified. The outcome report and dataset diagnostics expose Fate as a diagnostic. Fate doesn't change Reward, Confidence, Evidence recipes, or training rows.

### Transcript extraction

At Session end, the extractor reads applied Edit and Write calls. It excludes failed and rejected calls from `EditObservation` pairs. It also ignores history stamped with another Session identifier.

For a rejected Claude Code edit, the extractor emits the model's proposed text as a separate `RejectedEdit`. It doesn't attach observed file state because the tool never applied the proposal. Failed calls emit neither Fact.

When a developer text entry follows that refusal and precedes a later accepted Edit or Write for the same file and Session, the extractor emits a `RetryLinkage`.

It excludes tool failures, implicit refusals, agent-only rewrites, pure regenerate sequences, and cross-file or cross-Session attempts.

The extractor reads the Session-end content of each edited file and sends a native batch to `POST /v1/events`. It drops an `EditObservation` when either text side exceeds 256 KiB and a `RejectedEdit` when the proposed text exceeds 256 KiB.

The client is best-effort and exits successfully after logging a dropped pair. A Session that crashes or never fires its end hook can miss this signal without losing decisions or Attribution.

PostgreSQL keeps the first Edit observation per organization, Agent harness, Session, call ID, file path, and edit part index.

### External edit windows

External line counts measure changes outside the agent’s edit tools. A person, formatter, or generator could cause them. Absent counts indicate missing coverage.

The measurement needs the file state between two agent edits. Claude Code's transcript can omit `originalFile`, so transcript fields alone cannot provide complete pre-edit file state.

A PreToolUse hook therefore records per-line hashes before an Edit or Write. It also computes the hashes that the applied edit is expected to produce. Raw snapshot lines never enter the cache or payload.

An edit window closes when the next applied edit of that file begins. The last window closes against Session-end content. Rejected and failed calls don't close a window because they didn't change the file.

Counts ship only when every applied edit on a file has a complete window and a pair. Other files in the Session remain eligible. This all-or-nothing rule prevents a partial chain from reporting the agent's own later edit as external.

That capture guarantee doesn't detect later partial quarantine. If one Edit observation is hidden, `external_lines_after` sums the surviving windows for that file, Session, agent harness, and organization. The remaining Facts don't identify the missing window. Their external-line totals can therefore understate the change without a partial-coverage flag, including reporting zero when a hidden window contained changes.

This limitation affects diagnostic Fate `external_lines_added` and `external_lines_removed`, plus external-change counts and rates in outcome, lifecycle, and dataset diagnostic reports. It doesn't change the surviving observation's text-based retention score or Fate category. These external counts don't supply training labels or Rewards. Missing windows aren't reconstructed from quarantined content. The [quarantine procedure](../operate/maintain.md#quarantine-captured-data) explains how to exclude affected diagnostics from interpretation.

## Delivery guarantees

Hooks favor the developer workflow. A successful hook exit doesn’t prove receipt. [Delivery replay](../capture/local-capture.md#preserve-prepared-payloads-through-outages) can preserve prepared payloads through outages.

A transcript hook logs and drops an invalid or oversized pair. A gateway callback logs and swallows an API failure.

Database constraints deduplicate keyed Facts. Keyless receipts can repeat.

## Facts and Derivations

[Facts and Derivations](how-sediment-works.md#facts-and-derivations) separate observations from scores. Missing evidence never implies a negative verdict.

## Privacy boundaries and ceilings

Inference-call capture contains full prompt and response content. A repository mirror contains pushed code. Decision Facts contain metadata such as file path, tool name, Session id, and user id.

Claude Code native Developer decisions retain the decision record and its joined `tool_result` in `raw`. The installed environment enables `OTEL_LOG_TOOL_DETAILS=1` to recover file paths. This also captures `tool_input`, which can contain an Edit's `old_string` and `new_string` or a Write's content. Codex native Developer decisions retain patch code and other tool arguments in `raw`. Both paths operate independently of the transcript hook and `--transcripts`. Codex's `log_user_prompt=false` disables native user-prompt logging; it doesn't strip tool-argument content. pi's decision-only path carries no applied or observed file text.

Before creating Developer decisions, the Claude Code and Codex translators remove the record attributes `user.email`, `user.account_id`, and `user.account_uuid` from `raw`. Claude Code documents these keys in [Standard attributes](https://code.claude.com/docs/en/monitoring-usage#standard-attributes). The translators preserve explicit `user.id` and join identifiers. Source text can still contain personal information.

Before PostgreSQL writes a content-bearing Fact, Basic redaction replaces high-confidence API keys and bearer credentials with `[REDACTED_CREDENTIAL]`. The fixed pattern set covers normalized inference-call content, tool inputs, applied and rejected edit text, and every `raw` payload.

Basic redaction logs counts without logging source text. Identity and dedup fields never change, so redaction can't alter Attribution or idempotency.

Basic redaction has no operator configuration and isn't a comprehensive secret scanner. It doesn't support per-org redaction policies.

Existing Facts remain immutable. Quarantine excludes a Fact captured before redaction without rewriting it.

Session-to-commit observations carry repository identity, name, commit, and Session metadata. Transcript extraction can send applied text and Session-end file contents. For pi, only `SEDIMENT_PI_TRANSCRIPTS=1` enables that content.

Rejected edits include the refused proposal. Retry linkages omit correction text. Neither includes a raw transcript.

The transcript payload contains no raw transcript, prompts, Read results, tool results, or environment.

Operator evidence reads expose selected canonical Inference-call parts and message metadata, excluding `raw` and user identity. A tool result needs a captured model request that contains it. Reads cannot establish complete capture or reconstruct missing workspace state. See [Continue a task with captured evidence](../operate/resume-with-evidence.md).

The external-delta cache stores per-line hashes under `<base>/sediment/deltas`. The base is `SEDIMENT_DELTA_CACHE`, then `XDG_CACHE_HOME`, then `~/.cache`.

If none resolves because no home directory exists, the cache no-ops and the emit proceeds without deltas.

The extractor removes its Session snapshots after SessionEnd. A crash can leave snapshots behind; the next cleanup reaps sibling Session directories older than seven days.

Claude Code transcript survival covers Edit, Write, MultiEdit, and NotebookEdit. MultiEdit parts share the parent tool-call id and `file_path`, and distinguish members with `edit_part_index`. NotebookEdit pairs one cell per call under `file_path=notebook_path` (applied `delete` skips observations; a refused delete still ships a `RejectedEdit`). Codex covers successful authored patches, including multi-file `apply_patch` members distinguished by `file_path`; pi covers successful `edit` and `write` calls. External line counts cover Claude Code Edit, Write, and MultiEdit; NotebookEdit, pi, and Codex have no snapshot equivalent.
