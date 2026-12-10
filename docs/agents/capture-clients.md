# What a harness client sends

Implement sections 1–3 only where the harness supplies evidence. Sections 4–5
cover gateway calls. The pi shim (`shims/pi/`) is the reference client. Its independent `SEDIMENT_RETRIEVAL_ENDPOINT` / `SEDIMENT_RETRIEVAL_TOKEN` opt-in registers `sediment_retrieve_context` under [ADR 0022](../adr/0022-agent-requested-session-context.md); reads never substitute for capture.

Contributor doc. It is not published to the docs site.

ADR 0007 requires client-side transcript parsing. The client sends narrow,
purpose-built Facts. It never sends prompts, conversations, file reads, tool
results, environment variables, or raw transcripts. If the client can't know a
value, it omits the value so the server can log and count the skip.

## 1. Decisions — `developer_decision`

An edit tool writes a file. Its name differs by harness. The shim must exclude
all other tools. For each edit-tool call, send a native JSON batch to
`POST <endpoint>/v1/events` with `schema_version: 1` and an `events` entry:

| key | type | required | meaning |
|---|---|---|---|
| `kind` | string | yes | literal `"developer_decision"` |
| `agent_harness` | string | yes | the harness's registered `AgentHarness` enum value (for example, `pi`). The server skips unregistered values under `invalid_event` |
| `session_id` | string | yes | the harness Session id |
| `call_id` | string | no | the per-call id; joins the decision to inference calls and Edit observations |
| `accepted` | bool | yes | strict boolean: `true` for accept, `false` for reject |
| `explicit` | bool | yes | strict boolean: `true` = a human explicitly approved or rejected the edit; `false` = the decision was automatic or inferred. A harness with no approval gesture always emits `false` |
| `interaction_mode` | string | no | `"agent"` (default) or `"inline"` |
| `tool_name` | string | no | the harness's tool name (audit provenance) |
| `file_path` | string | no | the edited path; `""` (default) is the reject convention (a rejected edit was never observed on disk) |
| `user_id` | string | no | forwarded from `OTEL_RESOURCE_ATTRIBUTES` (`user.id`) when present. A blank or non-string value is absent |
| `occurred_at` | string | yes | timezone-aware ISO-8601 source event time. Native Cursor has no execution timestamp; its adapter records hook receipt time instead |

One event carries everything; the shim observes the edit directly.
Shim decisions remain covered by the natural-key index.
Native Cursor's implicit successful `Write` events use a deterministic Fact id;
the PostgreSQL primary key also preserves the first receipt across changing receipt times.
Other tools and verdicts retain existing behavior. Historical random-ID Facts remain;
a first later receipt can coexist once after upgrade. The exact tuple and encoding
live in `apps/api/sediment_api/routers/events.py`.

## 2. Attribution — `sediment mark`

After every edit-tool call, including failed calls, run:

```text
sediment mark --tool <agent>
```

Send JSON on standard input with `session_id` (or `thread_id`) and `cwd` inside the edited repository.
For a workspace-root Session, locate the repository from an absolute edit path; otherwise use Session `cwd`. `cmd_mark` ignores `tool_name`, so the hook matcher alone decides which calls mark: `CLAUDE_MATCHER` includes `Bash` and the Codex block has no matcher, so read-only calls mark too. `cmd_stamp` writes every pending marker into the next commit's note in that working tree, whoever commits; a note names candidate Sessions, not editors.

A shim without `sediment` on PATH runs `python3 <dir>/sediment_attribution.py mark --tool <agent>`; fleet hooks use the MDM `--prefix` and pi uses `SEDIMENT_SCRIPT_DIR`.

All marker writers use short generation transactions; local notes writers share a mutex in the common Git directory.
[Concurrent marker capture](../explanation/attribution.md#concurrent-marker-capture) defines locks, cleanup, and interruption limits.
`_CAPTURE_FAILURE_REASONS` in `cli/sediment_cli/attribution.py` owns closed content-free diagnostics; doctor treats their historical log entries as informational. `notes-push-failed` carries the remote and Git's error line; `_strip_userinfo` removes URL userinfo from both, and from every printed remote. Notes sync only with `origin` (`_is_notes_remote`); `push-notes` to another remote logs `notes-push-skipped`, and `repair-notes` refuses it.

## 3. Edit observations — `edit_observation` (opt-in)

At Session end, send the applied text and later observed file text per edit as
`edit_observation` events in a `POST <endpoint>/v1/events` batch. Extraction
runs client-side (ADR 0007). The edit retention score stays a re-derivable
server-side policy.
See [Edit retention and external deltas](../explanation/how-capture-works.md#edit-retention-and-external-deltas)
for the pipeline and ceilings, and [Opt in to transcript capture](../capture/local-capture.md#opt-in-to-transcript-capture)
for installation.

- `kind`: `"edit_observation"`
- fields: `session_id`, `call_id`, `file_path`, `tool_name`, `applied_text`,
  `observed_file_text`, `occurred_at`, optional `user_id`, and mandatory
  `agent_harness` (the same semantics as decisions)
- `observed_file_text` is the file's content at Session end (`""` when the
  file is gone). Each text side caps at 256 KiB before shipping. The server
  re-enforces the cap at the trust boundary and counts violations under
  `oversized_text`
- `external_lines_added` / `external_lines_removed` are optional
  non-negative integer counts: lines changed by something other than the
  agent between this edit and the next observation of the file. Absent
  means no window covered the call — a different claim from `0`, which
  means nothing else touched it. A boolean, non-integer, negative, or
  past-int64 count is absent, and the server still stores the text pair.
  Counts only, never text.

The counts need a baseline the transcript can't supply, so a second
hook produces them. [External edit windows](../explanation/how-capture-works.md#external-edit-windows)
covers the measurement and its ceilings. A shim emitting this wire shape
directly may omit them. They are optional precisely so a harness without the
snapshot hook still sends a valid record.

The sanctioned client, `cli/sediment_cli/transcript.py`, runs as `sediment transcript --agent <name>`;
`scripts/sediment_transcript.py` is the checkout shim. Harness parsers register in `_PARSERS`;
the client pairs, caps, and POSTs records. JSONL framing splits on LF, preserving Unicode separators in content.
A non-Python harness may emit the wire shape directly and owns its privacy contract.
Pi resolves relative paths from header `cwd` and excludes proven inherited fork messages; [Pi source boundaries](../capture/agents/pi.md#configure-edit-observations) define bounded parent reads and counted declines.
Codex Add reads `content`; Update reads complete unified-diff hunks. Shell Update patches permit the first hunk without `@@`, including move and end-of-file markers. Shell patches use explicit `workdir` (Session cwd only when absent) and anchored result headers before stdout.
Codex 0.153.4 `item_completed` / `FileChange` requires matching Session identity,
an event timestamp, native `item.id`, and `status=completed`; stdout isn't success evidence.
Codex declines `execution_directory_invalid`, `execution_directory_unknown`, `observation_unreadable`, `unsupported_patch_kind`, `malformed_patch`, `execution_status_unknown`, `execution_status_conflict`, or `execution_failed` once per affected observation.

A missing Session-end event loses its Edit observations; Attribution can still link commits.
Repeated events collapse first-write-wins on `(org, agent_harness, session, call_id)`.

### Refused edits — `rejected_edit`

The Session-end POST carries one event per Edit/Write call the developer refused.
A tool failure emits no refusal: it carries no developer preference signal.

- `kind`: `"rejected_edit"`
- fields: `session_id`, `call_id`, `file_path`, `tool_name`, `occurred_at`,
  optional `user_id`, mandatory `agent_harness`, and `proposed` — the denied
  `new_string`/Write content, capped at 256 KiB and re-capped server-side
- no `observed_file_text`: a refused edit never reached the file, so there is
  no file state to observe, and the shim sends none

The client must distinguish developer refusal from tool failure in the transcript.
The server trusts the event kind. Pi can't distinguish these outcomes and emits
no refused-edit events.

`call_id` joins the event to the rejecting `DeveloperDecision` (which
carries `file_path=""` and no content). Dedup is first-write-wins on
`(org, agent_harness, session, call_id)`. Edit observations add `file_path`.

### Correction retries — `retry_linkage`

At Session end, emit `kind: "retry_linkage"` after a human refusal, developer correction, and a
successful retry of the same tool on the same file. Every transcript entry must carry the same explicit, nonempty `sessionId`.
The event contains `session_id`, `agent_harness`, `tool_name`, exact `file_path`, both call IDs (`rejected_call_id`, `accepted_call_id`), and `occurred_at`, but no text or label.
Failures, implicit or agent-only rewrites, regenerations, and calls that cross files or Sessions emit nothing.
PostgreSQL deduplicates the structural tuple.

## 4. Inference calls — gateway request headers

For harnesses without request metadata, including pi, LiteLLM preserves `x-*`
headers in the logging payload. `session_identity.py` maps these headers:

- `x-sediment-session` — the harness's real Session id. The pi shim's native
  `before_provider_headers` hook stamps it per request. The server
  requires a UUID shape so an invalid header can't create a fake
  Session (ADR 0002, Session aggregate root).
- `x-sediment-agent` — the static agent name from the fleet's
  `models.json` (`docs` → `user_id` `agent:docs`). The server uses this
  value only when every richer identity source leaves `user_id` blank.

Keep headers consistent across `shims/pi/lib/provider.ts::SESSION_HEADER`,
`packages/capture/sediment_capture/session_identity.py`, and the fleet's
`models.json` renderer. Missing identity produces a logged skip, never a placeholder Session.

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
The callback preserves `litellm_call_id`; the server uses the response ID only as
its existing fallback. Neither source present means `model_call_id` stays absent.

Privacy: The server receives a payload before it can skip a missing Session identifier.
The server rejects non-string identity carriers and tries lower-priority sources.
On the SLO-absent fallback path, the original `end_user` value and
request metadata persist in `InferenceCall.raw`.

**Upgrade order: server before callback.** A server that predates `capture` rejects
the envelope with 422. Buffered requests remain blocked until an explicit retry.
The callback and transcript client share `cli/sediment_cli/delivery.py`; pi invokes
`enqueue --fallback-direct`. Copy the implementation as `sediment_delivery.py` beside
standalone clients. See [Sender replay operations](../capture/local-capture.md#preserve-prepared-payloads-through-outages)
for limits, private storage, worker enrollment, and acknowledgment meanings.

## Environment contract

| variable | meaning |
|---|---|
| `SEDIMENT_OTLP_ENDPOINT` | explicit ingest origin, `/v1/events`, or legacy `/v1/logs` URL, generated from authenticated login. First-party hooks normalize all three forms to `/v1/events`. The vendor OTLP delivery channel accepts the same three forms and rewrites them to `/v1/logs`. Remote hosts require HTTPS; HTTP accepts only literal `localhost`, IPv4 loopback, `[::1]`, or an IPv4-mapped loopback address. Credentials, query, fragment, and redirects are rejected. Unset disables endpoint-dependent capture; no generic `OTEL_EXPORTER_OTLP_ENDPOINT` fallback. Managed Cursor hooks read the endpoint, ingest token, and resource identity as literal exports through `cursor-hook --env-file`; inherited values and generic headers don't override this file. The adapter never executes it. `install --no-env` retains process-environment configuration. pi content also requires its separate opt-in. |
| `SEDIMENT_INGEST_TOKEN` | bearer token; falls back to an `Authorization: Bearer` entry in `OTEL_EXPORTER_OTLP_HEADERS`, only ever sent to the explicit `SEDIMENT_OTLP_ENDPOINT` |
| `SEDIMENT_PI_TRANSCRIPTS` | only `1` permits pi transcript extraction. `install --transcripts` writes it; ordinary reinstall preserves a generated opt-in. `--no-env` requires manual setup. Decisions and Attribution remain independent. |
| `SEDIMENT_DELIVERY_DIR` | explicit opt-in to private prepared-payload storage; doesn't enable capture. Unset or whitespace-only selects best-effort delivery. Storage faults permit one visible direct fallback; capacity/identity declines don't. Pi and workstation transcript clients require a supervised replay worker. |
| `SEDIMENT_EXTRACT_ON_SETTLE` | a nonempty value adds pi `agent_settled` extraction when content is opted in. Use only for one-Session-per-task hosts; reload never extracts. |
| `OTEL_RESOURCE_ATTRIBUTES` | the client forwards `user.id` as resource identity |
| `SEDIMENT_PROVIDER_ID` / `SEDIMENT_PROVIDER_API` | provider and API whose native header hook receives the live Session identifier (defaults `sediment` / `anthropic-messages`; pi 0.84.1 or later) |

## Register a harness

Create a harness extension under `shims/<name>/`, or use a packaged child-process
adapter like Cursor. Implement each of sections 1 through 3 that the harness
can support with evidence, then add the harness to `AgentHarness` in
`packages/core/sediment_core/models.py`. Document unsupported evidence instead
of fabricating its fields. Cursor implements sections 1 and 2 only.

Until registration lands, the server skips the agent's events under `invalid_event`
and logs each skip instead of storing records under a placeholder. Tests before
registration expect skips, not errors. A Python extractor needs a parser in
`_PARSERS` in `cli/sediment_cli/transcript.py`. The decision payload must match
`DeveloperDecisionEvent` in `apps/api/sediment_api/routers/events.py`.

## Out of contract

- Vendor-native GenAI *spans*: they carry no edit text pairs and can't fire
  the stamper.
- Raw transcript upload: rejected while no consumer exists that a narrow
  extraction can't serve (ADR 0007).
- Per-agent event names such as `pi.tool_decision`. Identity rides the `agent`
  attribute, and a shim must not impersonate a vendor's event name.
