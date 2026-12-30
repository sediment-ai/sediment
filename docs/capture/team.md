# Enroll a team and roll out capture

[Verify the deployment](../operate/deploy.md#verify-the-deployment).
Agree on repositories, agents and [captured content](../architecture.md#privacy-boundaries-and-ceilings).
Verify one machine before rolling out to the fleet.

## Create a capture token for each developer

Use one `SEDIMENT_INGEST_TOKENS` entry per machine. For a new machine,
generate a secret with `openssl rand -hex 32`. Add `"alice-laptop":{"scope":"ingest:client","token":"<secret>"}`
under a unique name in the existing JSON object. Preserve `gateway` and other
entries. Reserve `operator`, `legacy` and `retrieval`.

- **Compose** — Edit the private `.env` (mode `0600`), then run
  `docker compose up -d --no-deps api`.
- **Bare host** — Stop `sediment server`, edit `~/.sediment/server/server.env`
  and restart.

Privately send each developer only their token, the HTTPS origin and
the version from `/health`.

## Install Sediment on each machine

Follow [local capture](local.md) or distribute the [fleet bundle](#build-the-fleet-bundle)
and [decision telemetry](#distribute-decision-telemetry). Transcripts require
individual consent.

## Configure push and CI capture

Match `SEDIMENT_GITHUB_HOST` to the [checkout hostname](local.md#identify-the-repository).
For GitHub Enterprise, [pass the host to the API](../operate/deploy.md#deploy-the-api)
and restart before enabling webhooks.

Create four GitHub webhooks per repository. Use your API origin,
`application/json` and the deployment's `SEDIMENT_GITHUB_WEBHOOK_SECRET`.

| Payload URL | Event |
|---|---|
| `https://sediment-api.example.com/ingest/github/push` | Pushes |
| `https://sediment-api.example.com/ingest/github/ci` | Workflow runs |
| `https://sediment-api.example.com/ingest/github/pull-request` | Pull requests |
| `https://sediment-api.example.com/ingest/github/repository` | Repository changes |

Check **Recent Deliveries** for authentication failures.
[Redeliver missed events](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks)
after outages. For other CI systems, send outcomes and verified repository IDs to
[`/ingest/ci`](../reference/api.md#post-ingestci) with a dedicated `ingest:ci` token. A GitHub provider value alone cannot establish a signed delivery.

## Configure repository mirrors

For private repositories, [mount read-only credentials](../operate/deploy.md#configure-private-mirrors)
or use the service account's credential manager. Limit access to selected
repositories. Confirm a successful fetch in API logs after a test Push.

## Configure inference-call capture

[Enable LiteLLM](../operate/deploy.md#enable-the-litellm-gateway) or
[add the callback](../operate/deploy.md#connect-an-existing-litellm-gateway)
to your gateway. Keep provider keys there. Give the callback an `ingest:gateway`
token and API origin. Preserve each developer's model.

## Distribute gateway routing

Use managed settings to supply the gateway URL and a non-administrative
client credential. **The bundled gateway accepts only its administrative
`LITELLM_MASTER_KEY`.** Limit it to machines you control. Routed calls use
the gateway's provider key even for Claude subscribers.

### Claude Code

Merge `ANTHROPIC_BASE_URL` into `env` in `managed-settings.json`. Set
`apiKeyHelper` to a command that prints the gateway credential. Use
`/Library/Application Support/ClaudeCode/` on macOS or `/etc/claude-code/` on Linux.
Claude desktop uses separate settings.

### Codex

Codex needs a Responses API route for the chosen model. The bundled gateway
routes only `claude-*`.

1. Register the provider in `<Codex home>/config.toml`.

   ```toml
   [model_providers.sediment]
   name = "Sediment gateway"
   base_url = "https://sediment-llm.example.com/v1"
   env_key = "SEDIMENT_GATEWAY_KEY"
   wire_api = "responses"
   ```

2. Select it in `<Codex home>/gateway.config.toml`. Disable the image tool
   because the LiteLLM bridge rejects it.

   ```toml
   model_provider = "sediment"

   [features]
   image_generation = false
   ```

3. Set `SEDIMENT_GATEWAY_KEY` in the launch environment. [Enable telemetry](local.md#codex)
   on the same `gateway` profile.

### pi

Add a `sediment` provider to `~/.pi/agent/models.json` with the gateway
`baseUrl`, `anthropic-messages` API and literal `"$SEDIMENT_GATEWAY_KEY"`
as the `apiKey`. Copy the existing model ID, capabilities and limits into
`models`. Set the key in the launch environment and [select the provider](local.md#pi).

## Capture Compute allocations

For [compute comparisons](../operate/measure-agent-work.md#measure-whether-more-compute-shortens-sessions),
[send limits](../reference/api.md#post-ingestcompute) with the gateway Session ID
at startup and each resize. Authenticate with the platform’s `ingest:compute` token. Omit unknown limits and teardown resizes.
The report uses the final allocation. In randomized trials, mark both arms
and every resize as randomized.

## Build the fleet bundle

```bash
sediment install --fleet --out sediment-fleet --prefix /opt/sediment
```

The bundle configures commit markers only. Distribute it through mobile device management.

1. Deploy the archive and executable Git template at the same prefix.
   Merge the Git configuration into system settings, the Claude Code fragment
   into managed settings and the Codex fragment into user hooks. Preserve unrelated entries.
2. New clones inherit `post-commit` from `init.templateDir`. In existing
   clones, run `git init` in place or install individually if a hook exists.
3. [Set repository identity](local.md#identify-the-repository) in every checkout.
   Supply `SEDIMENT_EVENTS_ENDPOINT` and `SEDIMENT_INGEST_TOKEN` to Git hooks.
   Use the full CLI for transcripts and replay.

## Distribute decision telemetry

For Claude Code, set these variables privately for each process and restart
the agent. Tool details supply edit paths.

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT=https://sediment-api.example.com
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <capture token>"
export OTEL_LOG_TOOL_DETAILS=1
export OTEL_RESOURCE_ATTRIBUTES='user.id=<developer>'
```

For Codex, Cursor and pi, follow [local setup](local.md#install-capture).

## Verify capture

**Developer.** Repeat the [scratch branch test](local.md#verify-capture)
for each agent. Commit each file before the next Session. Schedule
`sediment doctor` to detect configuration drift. Capture credentials can't
read Facts — send the operator the Session ID and commit SHA.

**Operator.** For each routed model, use an operator token to verify the
Session's model and provider. Keep the response private.

```bash
curl -fsS -H "Authorization: Bearer $SEDIMENT_OPERATOR_TOKEN" \
  "https://sediment-api.example.com/v1/facts/session/<session_id>/inference-calls"
```

If the model replies but the call is missing, check callback and API logs.
`gateway_ingest_skipped_no_session` means the [gateway](../reference/api.md#post-ingestgateway)
didn't supply a usable Session ID.

## Verify forge delivery

Push the approved scratch branch with `git push --set-upstream origin HEAD`.
Send the operator the full SHA from `git rev-parse HEAD`. After CI finishes,
the operator runs `sediment commit <full SHA>`.
Check the Session and CI outcome. Verify a real pull request merge before
measuring [Merge retention](../operate/measure-agent-work.md#measure-retention-through-merge).

## Remove a developer

Drain and stop replay, [uninstall capture](local.md#uninstall-capture) in
each clone and [revoke the token](../operate/maintain.md#rotate-credentials).
Stored Facts remain.

## Remove managed capture

1. Retire the distribution policy, webhooks and CI senders.
2. Drain workers, remove gateway callbacks and routing, then revoke capture tokens.
3. Remove telemetry variables and Sediment settings and hooks. Restart agents.
4. Check `git config --system --get init.templateDir`. If it points to the
   fleet template, remove only that value, substituting your prefix.

   ```bash
   sudo git config --system --fixed-value --unset-all init.templateDir /opt/sediment/git-template
   ```

5. [Uninstall local capture](local.md#uninstall-capture) in each clone.
   Remove the prefix after the last hook stops using it. Revoke unused Mirror credentials.

## Scale vendor log ingest

Send each client's `/v1/logs` traffic to any API worker. PostgreSQL holds both
halves of [split tool exports](local.md#split-tool-exports). Give unrelated clients
separate credentials, because halves from two credentials never match.
