# What a harness client sends

Follow the [pi extension](../../shims/pi/README.md). Extract locally (ADR 0007).
Never send raw transcripts, prompts, file reads, tool results, or environment
variables from edit hooks. Omit unknown fields. Retrieval uses separate
`SEDIMENT_RETRIEVAL_ENDPOINT` and `SEDIMENT_RETRIEVAL_TOKEN` credentials.

## 1. Decisions — `developer_decision`

An edit tool writes a file. Its name differs by harness. The shim must exclude
all other tools. For each edit-tool call, send a native JSON batch to
`POST <endpoint>/v1/events` with `schema_version: 1` and an `events` entry:

| key | type | required | meaning |
|---|---|---|---|
| `kind` | string | yes | literal `"developer_decision"` |
| `agent_harness` | string | yes | the harness's registered `AgentHarness` enum value (for example, `pi`). The server skips unregistered values under `invalid_event` |
| `session_id` | string | yes | the harness Session id |
| `source_event_id` | string | no | the harness's stable ID for this event. Send it when one exists, because it is the strongest dedup key. Never derive one from a time or the payload |
| `call_ref_kind`, `call_ref_id` | string | no | the call that the decision names. The kind is `"tool_call"` or `"model_call"`. Send both or neither. The server skips an incomplete or unknown kind as `unsupported_call_ref` |
| `verdict_kind` | string | yes | `"explicit_accept"` or `"explicit_reject"` for a person's choice, `"implicit_apply"` for an edit applied without asking, `"policy_deny"` for a configured rule, or `"auto_classifier_deny"` for an automated classifier. A harness with no approval gesture always emits `"implicit_apply"` |
| `interaction_mode` | string | no | `"agent"` (default) or `"inline"` |
| `tool_name` | string | no | the harness's tool name |
| `file_path` | string | no | the edited path. Omit an unknown path. Don't send `""` |
| `user_id` | string | no | forwarded from `OTEL_RESOURCE_ATTRIBUTES` (`user.id`) when present. A blank or non-string value is absent |
| `occurred_at` | string | no | timezone-aware ISO-8601 source event time. Omit it when the harness gives none, as native Cursor does. Never send the hook's receipt time |

The [identity matrix](../adr/0003-database-enforced-fact-identity.md#identity-matrix)
says which fields collapse a retry. A decision without enough of them is keyless,
so a retry stores another row. See
[decision units](../capture/local.md#compare-integrations).

## 2. Attribution — `sediment mark`

After every edit-tool call, including failed calls, run:

```text
sediment mark --tool <agent>
```

Send JSON on standard input with `session_id` (or `thread_id`) and `cwd` inside the edited repository.
For a workspace-root Session, locate the repository from the edit path, resolved against the Session `cwd`. `cmd_mark` ignores `tool_name`, so the hook matcher alone decides which calls mark: `CLAUDE_MATCHER` includes `Bash` and the Codex block has no matcher, so read-only calls mark too. `cmd_stamp` submits every pending marker for `HEAD` as `session_commit_observation` events to `POST /v1/events` via `delivery.py`, whoever commits; an observation names candidate Sessions, not editors.

A shim without `sediment` on PATH runs `python3 <dir>/sediment-hooks.pyz mark --tool <agent>`; fleet hooks use the MDM `--prefix` and pi uses `SEDIMENT_SCRIPT_DIR`.

All marker writers use short generation transactions under a worktree-local marker lock.
Pin HEAD and snapshot marker generations before sending outside the lock.
After queueing or acknowledgement, remove only those generations. A concurrent
refresh survives. If delivery is interrupted, [compare HEAD before retrying](../capture/local.md#repair-or-recover-capture).
`_MISSES` in `cli/sediment_cli/attribution.py` owns closed content-free diagnostics; doctor treats their historical log entries as informational.

## 3. Edit observations — `edit_observation` (opt-in)

Use `sediment transcript --agent <name>`. Register parsers in `cli/sediment_cli/transcript.py`.
Split JSON Lines on LF to preserve Unicode separators.

- Preserve Session, Agent harness, typed call reference, `tool_name`, file path,
  and `edit_part_index`. Multiple edits can share a call.
- Send `operation`: `create`, `replace`, `delete` or `rename`. Send `replace`
  when the source doesn't say whether a written file was new.
- Send `observed_at`, the time that you read the file. Each reading is another
  Fact. Reuse the prepared payload on a retry.
- Send `removed_text` when the source has it. Send `context_before` and
  `context_after` only with a deletion that the harness's own patch locates. Cap
  each side at 4 KiB and set `context_coverage`.
- Never send the edit's event ID as `source_event_id`. It would turn a second
  reading into a conflict. For a multipart edit or an empty write, issue the
  [reading ID](../adr/0007-transcript-parsing-client-side.md#edit-evidence)
  `sediment:read:v1:<uuid-hex>:<parts>:<state>` once for each call and file.
  Reuse it across parts and retries. `<parts>` counts omitted parts too.
- A missing file supplies empty observed text.
- Cap each text side at 256 KiB. Recheck on ingest and count `oversized_text`.
  Invalid external counts leave the text pair intact. Never send external text.
- Close each external edit window at the next applied edit or Session end.
  Compare per-line hashes read from disk before and after each edit. Never
  predict a tool's result. Emit counts only for complete coverage of that
  file. Missing counts differ from zero.
- [pi](../capture/local.md#pi) resolves paths from
  header `cwd`. Exclude proven inherited fork messages.
- For Codex, use Add `content` and complete Update hunks. Shell updates can omit
  the first `@@`. Honor explicit `workdir`. Require anchored result headers
  before stdout. For native `FileChange` require matching Session, timestamp,
  `item.id`, and `status=completed`. Count each declined observation once.

### Refused edits — `rejected_edit`

Send `proposed` text only for a developer refusal. Apply the 256 KiB cap
on both sides of the connection. Send the same call reference as the rejecting
decision, plus `operation`. Send one event with an `edit_part_index` for each part
when a call proposed several. Send the refusal's own ID as `source_event_id`. Omit observed text. pi cannot distinguish refusal from failure.

### Correction retries — `retry_linkage`

At Session end, emit `kind: "retry_linkage"` after a human refusal, developer correction, and a
successful retry of the same tool on the same file. Every transcript entry must carry the same explicit, nonempty `sessionId`.
The event contains `session_id`, `agent_harness`, `tool_name`, exact `file_path`, both call IDs (`rejected_call_id`, `accepted_call_id`), and `occurred_at`, but no text or label.
Failures, implicit or agent-only rewrites, regenerations, and calls that cross files or Sessions emit nothing.
PostgreSQL deduplicates the structural tuple.

## 4. Inference calls — gateway request headers

In `before_provider_headers`, send the real Session UUID as `x-sediment-session`.
`x-sediment-agent` supplies `agent_id` and never a user.
Keep `shims/pi/lib/provider.ts` and fleet `models.json` consistent.

## 5. Inference calls — gateway envelope

The gateway wire shape is a bearer-authenticated `POST /ingest/gateway`
with `{"provider": "litellm", "session_id"?, "user_id"?, "capture"?, "payload":
<SLO>}`. Envelope ids are optional: present ids win; absent ids resolve
from the payload via `session_identity.py::resolve_identity` (litellm
provider only — the heuristics are LiteLLM-SLO-specific). A
present-but-empty id is a 422 (ADR 0002). When no source yields a
Session id, the server answers 200
`{"skipped": true, "reason": "no_session"}` and logs the call id. No
placeholder Session ever reaches the store.

`capture` contains both `id` (UUID) and `observed_at` (aware datetime). The callback
prepares them once; the adapter derives an organization-scoped Fact ID and preserves
the observation instant. Legacy envelopes retain receiver-time behavior. Database
uniqueness owns dedup; duplicate receipts name the retained Fact. Contradictory
primary/natural identities return content-free 409 `inference_call_identity_conflict`.
The callback preserves `litellm_call_id`; it alone supplies
`model_call_id`. The response ID goes to `upstream_response_id`.

Privacy: The server receives a payload before it can skip a missing Session identifier.
The server rejects non-string identity carriers and tries lower-priority sources.
On the SLO-absent fallback path, the original `end_user` value and
request metadata persist in `InferenceCall.raw`.

**Upgrade order: server before callback.** A server that predates `capture` rejects
the envelope with 422. Buffered requests remain blocked until an explicit retry.
The callback, `post-commit` stamper, Cursor hook, and transcript client share `cli/sediment_cli/delivery.py`; pi invokes `enqueue --fallback-direct`. The fleet archive contains only the stdlib hook runtime and its delivery dependency. `cli/sediment_cli/capture.py` owns installation and diagnostics. Standalone gateway proxies mount `cli/sediment_cli/delivery.py` as `sediment_delivery.py`. See [Sender replay operations](../capture/local.md#preserve-prepared-payloads-through-outages)
for limits, private storage, worker enrollment, and acknowledgment meanings.

## Environment contract

| variable | meaning |
|---|---|
| `SEDIMENT_EVENTS_ENDPOINT` | explicit ingest origin or `/v1/events` URL, generated from authenticated login. First-party hooks normalize both forms to `/v1/events`. Remote hosts require HTTPS; HTTP accepts only literal `localhost`, IPv4 loopback, `[::1]`, or an IPv4-mapped loopback address. Credentials, query, fragment, and redirects are rejected. Unset disables endpoint-dependent capture; no generic `OTEL_EXPORTER_OTLP_ENDPOINT` fallback. Managed Cursor hooks read the endpoint, ingest token, delivery settings, and resource identity as literal exports through `cursor-hook --env-file`; inherited values and generic headers don't override this file. The adapter never executes it. `install --no-env` retains process-environment configuration. pi content also requires its separate opt-in. |
| `SEDIMENT_INGEST_TOKEN` | bearer token; falls back to an `Authorization: Bearer` entry in `OTEL_EXPORTER_OTLP_HEADERS`, only ever sent to the explicit `SEDIMENT_EVENTS_ENDPOINT` |
| `SEDIMENT_PI_TRANSCRIPTS` | only `1` permits pi transcript extraction. `install --transcripts` writes it; ordinary reinstall preserves a generated opt-in. `--no-env` requires manual setup. Decisions and Attribution remain independent. |
| `SEDIMENT_DELIVERY_DIR` | explicit opt-in to private prepared-payload storage; doesn't enable capture. Unset or whitespace-only selects best-effort delivery. Storage faults permit one visible direct fallback; capacity/identity declines don't. Pi and workstation transcript clients require a supervised replay worker. |
| `SEDIMENT_EXTRACT_ON_SETTLE` | a nonempty value adds pi `agent_settled` extraction when content is opted in. Each run stores another dated reading, so use it for one-Session-per-task hosts. The shutdown reading still stores. Reload never extracts. |
| `SEDIMENT_DELIVERY_REDACT` | any value but `0` applies Basic redaction before a payload is buffered. Direct delivery sends the original body. |
| `OTEL_RESOURCE_ATTRIBUTES` | the client forwards `user.id` as resource identity |
| `SEDIMENT_PROVIDER_ID` / `SEDIMENT_PROVIDER_API` | provider and API whose native header hook receives the live Session identifier (defaults `sediment` / `anthropic-messages`; pi 0.84.1 or later) |

## Register a harness

Add the client to `AgentHarness` and match `DeveloperDecisionEvent` in
`packages/capture/sediment_capture/events.py`. Unregistered events count as
`invalid_event`. Document unsupported evidence. Cursor implements only
decisions and markers.

## Out of contract

- Vendor-native GenAI *spans*: they carry no edit text pairs and can't fire
  the stamper.
- Raw transcript upload: rejected while no consumer exists that a narrow
  extraction can't serve (ADR 0007).
- Per-agent event names such as `pi.tool_decision`. Identity rides the
  `agent_harness` field, and a shim must not impersonate a vendor's event name.
