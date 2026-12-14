# Enroll a team and roll out capture

Start with a [verified deployment](../operate/deploy.md). Agree with participants
on repositories, agents and [captured content](../architecture.md#privacy-boundaries-and-ceilings).
Test one machine before distributing settings to a fleet.

## Create a capture token for each developer

Use each machine's existing entry in `SEDIMENT_INGEST_TOKENS`. For a new
machine, generate a unique secret with `openssl rand -hex 32`. Add the name
and secret to the existing JSON object in the private Compose `.env`.
Reserve `operator`, `legacy` and `retrieval`. Keep the file mode at `0600`.

```text
SEDIMENT_INGEST_TOKENS={"alice-laptop":"<token>","bob-laptop":"<token>"}
```

Preserve gateway entries. Recreate the API with `docker compose up -d --no-deps api`.
For `sediment server`, stop the service, edit `~/.sediment/server/server.env`
and restart. Give each developer only their own token, the HTTPS origin
and the version from `/health` through a private channel.

## Configure push and CI capture

Match `SEDIMENT_GITHUB_HOST` to the [checkout hostname](local.md#identify-the-repository).
For a forge other than `github.com`, [pass the hostname to the API](../operate/deploy.md#deploy-the-api)
and restart before enabling deliveries.

On each captured GitHub repository, create four webhooks. Set each content type to `application/json` and each secret to `SEDIMENT_GITHUB_WEBHOOK_SECRET` from the private deployment environment:

| Payload URL | Event |
|---|---|
| `https://sediment-api.example.com/ingest/github/push` | Pushes |
| `https://sediment-api.example.com/ingest/github/ci` | Workflow runs |
| `https://sediment-api.example.com/ingest/github/pull-request` | Pull requests |
| `https://sediment-api.example.com/ingest/github/repository` | Repository changes |

Inspect **Recent Deliveries**. Check the webhook secret if authentication fails.
After outages, [redeliver failed events](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks).
For other CI systems, use the [CI endpoint](../reference/api.md#post-ingestci)
with a dedicated capture token and verified forge identity.

## Configure repository mirrors

For private repositories, give the server read-only access to selected
contents. [Mount the credential file](../operate/deploy.md#configure-private-mirrors)
or use the bare service account's credential manager. Confirm a successful
fetch in API logs after a test Push.

## Install Sediment on each machine

Follow [local capture](local.md) in each checkout. For many machines, use the
[fleet bundle](#build-the-fleet-bundle) for commit markers. Distribute decision
telemetry separately. Leave transcripts off unless each user opts in.

## Configure inference-call capture

[Enable LiteLLM](../operate/deploy.md#enable-the-litellm-gateway) or
[register the callback](../operate/deploy.md#connect-an-existing-litellm-gateway)
with your existing gateway. Keep provider keys there. Give the callback an
ingest-only token and the HTTPS API origin. Preserve each developer's chosen model.

The [gateway endpoint](../reference/api.md#post-ingestgateway) needs a real
Session identifier. If calls are missing, check for `gateway_ingest_skipped_no_session`.

## Capture Compute allocations

For [compute comparisons](../operate/measure-agent-work.md#measure-whether-more-compute-shortens-sessions),
have the platform [send allocations](../reference/api.md#post-ingestcompute)
at startup and each resize using the gateway Session ID. Omit unknown limits.
In randomized comparisons, mark both arms and every resize as randomized.
Exclude teardown resizes because the report uses the final allocation.

## Distribute gateway routing

Distribute the URL and a non-administrative client credential through managed
settings. The bundled gateway accepts only its administrative `LITELLM_MASTER_KEY`.
Restrict that setup to machines you control. Routed requests use the gateway's
provider key, including for developers with a Claude subscription.

### Claude Code

Merge `ANTHROPIC_BASE_URL` into `env` in `managed-settings.json`. Set
`apiKeyHelper` to a command that prints the gateway credential. Use
`/Library/Application Support/ClaudeCode/` on macOS or `/etc/claude-code/` on Linux.
Claude desktop uses separate settings.

### Codex

Codex needs a gateway with a Responses API route for the developer's model. The Compose gateway's configuration routes only `claude-*` models. Distribute these files:

1. A provider in `<Codex home>/config.toml`:

   ```toml
   [model_providers.sediment]
   name = "Sediment gateway"
   base_url = "https://sediment-llm.example.com/v1"
   env_key = "SEDIMENT_GATEWAY_KEY"
   wire_api = "responses"
   ```

2. A `gateway` profile in `<Codex home>/gateway.config.toml` that selects the provider and disables the image tool, which the LiteLLM bridge rejects:

   ```toml
   model_provider = "sediment"

   [features]
   image_generation = false
   ```

3. `SEDIMENT_GATEWAY_KEY` in the environment that starts Codex.

[Capture Codex work](local.md#codex) adds telemetry to the profile.

### pi

Add a `sediment` provider to `~/.pi/agent/models.json` with the gateway
`baseUrl`, `anthropic-messages` API and literal `"$SEDIMENT_GATEWAY_KEY"`
as the `apiKey`. Copy the existing model ID, capabilities and limits into
`models`. Set the key in the launch environment and [select the provider](local.md#pi).

## Distribute decision telemetry

The fleet bundle installs commit Attribution hooks only. Distribute decision telemetry separately.

For Claude Code, set this environment for each Claude Code process through shell profiles, MDM, or the agent's service definition:

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT=https://sediment-api.example.com
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <capture token>"
export OTEL_LOG_TOOL_DETAILS=1
export OTEL_RESOURCE_ATTRIBUTES='user.id=<developer>'
```

Restart Claude Code after you change its environment. `OTEL_LOG_TOOL_DETAILS=1` lets Sediment record the file path of each edit.

For Codex, Cursor and pi, follow the [agent steps](local.md#what-the-installer-changes).

## Build the fleet bundle

```bash
sediment install --fleet --out sediment-fleet --prefix /opt/sediment
```

Deploy the archive and executable Git template to that same prefix on each
machine through mobile device management. Merge the Git configuration into
system settings, Claude Code settings into the platform's managed settings
and the Codex fragment into each user's hooks. Preserve unrelated entries.

New clones get `post-commit` through `init.templateDir`. In existing clones,
run `git init` in place to copy the template or install individually.
[Set repository identity](local.md#identify-the-repository) in every checkout.
Use the full CLI for transcript extraction and replay. Each user
[opts in separately](local.md#opt-in-to-transcript-capture).

## Verify capture

Follow the [scratch branch test](local.md#verify-capture) for each agent.
Commit each test file before starting the next Session. Schedule `sediment doctor`
on managed machines to catch configuration drift.

For each routed model, an operator should confirm the model and provider
for that exact Session. Keep the response private.

```bash
curl -fsS -H "Authorization: Bearer $SEDIMENT_OPERATOR_TOKEN" \
  "https://sediment-api.example.com/v1/facts/session/<session_id>/inference-calls"
```

If the model replies but the call is missing, inspect callback and API logs
and check the [gateway contract](../reference/api.md#post-ingestgateway).

## Verify forge delivery

From the test checkout, push the approved scratch branch. With an operator login,
inspect the commit after CI finishes.

```bash
git push --set-upstream origin HEAD
sediment commit "$(git rev-parse HEAD)"
```

Confirm the expected Session and CI outcome. Verify a real pull request merge
before using [Merge retention](../operate/measure-agent-work.md#measure-retention-through-merge).

## Remove a developer

Drain and stop any replay worker, [uninstall capture](local.md#uninstall-capture)
in each clone and [revoke the machine token](../operate/maintain.md#rotate-credentials).
Stored Facts remain.

## Remove managed capture

1. Retire the distribution policy, remove webhooks and disable CI senders.
2. Drain workers, remove gateway callbacks and routing, and revoke capture tokens.
3. Remove distributed telemetry variables and Sediment entries from managed settings and user hooks. Restart agents.
4. Check `git config --system --get init.templateDir`. Only if the value points to your fleet prefix, remove that exact value with `sudo git config --system --fixed-value --unset-all init.templateDir /opt/sediment/git-template`. Substitute your actual prefix.
5. [Uninstall local capture](local.md#uninstall-capture) in every clone. Remove the fleet prefix after the last hook stops using it. Revoke Mirror credentials once no repository needs them.
