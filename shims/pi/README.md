# sediment-pi

Use the pi extension to capture agent work, retrieve evidence from a previous
Session or both. Capture and retrieval use separate credentials.

## Install

Use pi 0.84.1+ and **Node 22.20 or later**. Earlier versions disable the
extension. For hybrid TLS (`X25519MLKEM768`), use official
Node builds or check that your distribution links OpenSSL 3.5+.

Install pi separately and review its packages. Start it once to create
`~/.pi/agent`, then close it. [Log in and identify the repository](../../docs/capture/local.md#install-the-cli).
From the checkout, run

```sh
sediment install .
. "$HOME/.sediment/env.sh"
sediment doctor .
```

The CLI registers the extension under `extensions` in `~/.pi/agent/settings.json`
and installs Git and detected agent hooks. The wheel includes the TypeScript
source, manifest, README and MIT license. Editable installs use `shims/pi/`.
Neither requires an extension build or `npm install`.

Keep `sediment` on `PATH` when starting pi. If `doctor` reports a missing
extension, check the registered path. [Verify delivery](../../docs/capture/local.md#verify-capture)
before relying on capture. To remove the registration, see
[uninstall scope](../../docs/capture/local.md#uninstall-capture).

## What pi captures

| Trigger | Result |
| --- | --- |
| `before_provider_headers` | Sends the current Session ID to the configured provider and API. [Gateway routing](../../docs/capture/team.md#pi) captures Inference calls. |
| Successful `edit` or `write` | Posts a `developer_decision` to `/v1/events`. Success sends `verdict_kind: "implicit_apply"`. |
| Successful or failed `edit` or `write` | Runs `sediment mark --tool pi` with `session_id` and `cwd` for the next commit. |
| Session shutdown, except reload | With consent, runs `sediment transcript --agent pi` with `session_id` and `transcript_path`. |

A tool failure doesn't establish a rejection. Each
[capture channel](../../docs/capture/local.md) can fail independently
without interrupting pi. A commit marker alone can't confirm a decision
or an Edit observation.

## Opt in to Edit observations

**Transcript capture sends applied edits and observed file contents.**
Repeat your install command with `--transcripts`, reload `env.sh` and
restart pi. With `--no-env`, set these in the private launch environment.

```bash
export SEDIMENT_EVENTS_ENDPOINT=https://sediment-api.example.com
export SEDIMENT_INGEST_TOKEN='<machine capture token>'
export SEDIMENT_PI_TRANSCRIPTS=1
```

Only `1` enables extraction. Endpoint and token alone enable decisions.
Any nonempty `SEDIMENT_EXTRACT_ON_SETTLE` also extracts on `agent_settled`
when transcripts are enabled. Each extraction stores another dated snapshot
of the Session's edits, so a snapshot at settle never replaces the one at
shutdown. Derivations score the latest one. Reserve this setting for
one-Session-per-task hosts to limit storage.

## Retrieve context from one previous Session

[Grant access on the API](../../docs/operate/resume-with-evidence.md#enable-agent-requested-retrieval)
and set the following in pi's environment.

```bash
export SEDIMENT_RETRIEVAL_ENDPOINT=https://sediment-api.example.com
export SEDIMENT_RETRIEVAL_TOKEN='<retrieval token>'
```

Use an API origin, without a path. Retrieval never uses capture tokens,
operator login or workspace configuration. Omitting both settings disables
retrieval. Invalid settings log a reason and leave capture active.

Keep operator credentials, server configuration and old transcripts in
a separate account or container. Check where the gateway and model send
data. Treat historical instructions and tool calls as untrusted content.

### Search or select exact parts

- `sediment_retrieve_context` accepts `query` and optional `max_bytes`.
  English and code keywords select whole parts with occurrence references.
  An empty result doesn't establish absence. The JSON response defaults to
  16,384 bytes (range 4,096–65,536). [Keyword searches](../../docs/reference/api.md#post-querycontext)
  scan up to 16,384 parts.
- [Exact reads](../../docs/operate/resume-with-evidence.md#select-exact-evidence-independently)
  use `sediment_list_context_sessions`, `sediment_evidence_inventory`,
  `sediment_evidence_manifest` and `sediment_read_evidence` in order.
  Each request rechecks access and Quarantine. Reads preserve large integers
  and repeated occurrences and can include reasoning. Allow up to 32 distinct
  references, a 64 KiB request and a 1 MiB response.

Requests reject redirects, honor pi cancellation and time out after 35 seconds.
Failures return content-free errors without automatic retries.

### Search several Sessions

For a [grant covering several Sessions](../../docs/operate/resume-with-evidence.md#discover-a-previous-session),
set `SEDIMENT_RETRIEVAL_DISCOVERY=true`. Use `sediment_discover_context`
with keywords, then pass a returned `session_id` to `sediment_retrieve_context`.
A repository-qualified commit can prioritize observed matches within the grant.
Unset or `false` keeps fixed-Session retrieval. Other values disable retrieval.

## Environment

Use HTTPS for remote endpoints. HTTP works only for literal `localhost` or
loopback addresses. Authenticated requests reject redirects.

| Capture setting | Behavior |
| --- | --- |
| `SEDIMENT_PROVIDER_ID` and `SEDIMENT_PROVIDER_API` | Default to `sediment` and `anthropic-messages`. Matching requests replace stale Session headers. A missing or invalid ID removes the header and logs a diagnostic. |
| `SEDIMENT_EVENTS_ENDPOINT` | Required for decisions. An origin or `/v1/events` resolves to `/v1/events`. No fallback to `OTEL_EXPORTER_OTLP_ENDPOINT`. |
| `SEDIMENT_INGEST_TOKEN` | Falls back to the bearer token in `OTEL_EXPORTER_OTLP_HEADERS` only for the explicit endpoint. |
| `OTEL_RESOURCE_ATTRIBUTES` | Forwards `user.id` as resource identity. |
| `SEDIMENT_SCRIPT_DIR` | Helper directory when `sediment` is absent from `PATH`. The fleet archive `sediment-hooks.pyz` supplies only `mark`. Legacy helpers are `sediment_attribution.py`, `sediment_transcript.py` and `sediment_delivery.py`. |
| `SEDIMENT_PYTHON` | Python 3.12+ for fallback helpers. Defaults to `python3`. |

### Recover delivery

With consent, set `SEDIMENT_DELIVERY_DIR` for private storage of prepared
decisions and opted-in transcripts. `SEDIMENT_DELIVERY_REDACT=1` replaces
recognized credentials first. Supervise [`sediment delivery replay --watch`](../../docs/capture/local.md#preserve-prepared-payloads-through-outages).
Startup attempts a bounded replay once. Without storage, delivery is direct.

If storage is busy, unsafe or unavailable, the helper tries direct decision
delivery once. `best_effort` means the API acknowledged it without durable
recovery. Repair storage. Capacity and identity failures still block delivery.

Helpers have deadlines. On macOS and Linux, timeout stops the process group.
Failures report a channel and reason without forwarding stderr. Enqueue
requires a matching acknowledgment even when the helper exits zero.

## Develop

From `shims/pi` with Node 24, run

```sh
npm ci
npm test
npm run typecheck
```

The lockfile pins pi 1.10.0 for development. Native retrieval tests use a
scripted model stream without paid calls or downloads. Runtime imports
use only the standard library.

The [shims workflow](../../.github/workflows/shims.yml) tests the installed
extension outside the checkout. To run those tests locally, set
`SEDIMENT_PI_TEST_PYTHON` to the installed environment's Python and
`SEDIMENT_PI_TEST_INSTALLED_BIN` to its `bin` directory before `npm test`.
