# Deploy Sediment on one host

Docker Compose starts PostgreSQL 17, migrations and the API. Terminate HTTPS
at a reverse proxy. If you manage PostgreSQL yourself, use the
[bare host instructions](#bare-hosts-and-ec2).

## Prerequisites

- A patched host with 4 vCPUs and 8 GB RAM or more. On Docker Desktop,
  allocate these resources to its VM.
- Docker Compose, Git, curl and uv. Reserve loopback port 8000.
- HTTPS ingress, storage quotas and [tested encrypted backups](maintain.md#back-up-and-restore)
  with an off-host age identity.

```bash
docker info >/dev/null && docker compose version
git --version && curl --version && uv --version
```

## Deploy the API

[Verify the release](security.md#verify-a-release). Substitute its full commit hash.

```bash
SEDIMENT_REVISION='<full commit hash>'
git clone https://github.com/sediment-ai/sediment.git sediment &&
  cd sediment &&
  git checkout --detach "$SEDIMENT_REVISION" &&
  test "$(git rev-parse HEAD)" = "$SEDIMENT_REVISION"
```

Run Compose from this private checkout. Keep the project name stable to
reuse volumes. Generate `.env` once, repeating `--ingest-client` per machine.
Never source or distribute this file.

```bash
uv run --python 3.12.16 --no-project python scripts/create_deploy_env.py \
  --ingest-client alice-laptop --ingest-client bob-laptop
```

In `.env`, set `SEDIMENT_ORG_ID` to your organization and
`SEDIMENT_ALLOWED_CLONE_HOSTS` to the Git hosts Mirrors may fetch
(default `["github.com"]`). Keep `SEDIMENT_DEV_MODE=false`.

**GitHub webhooks.** The primary binding uses `SEDIMENT_GITHUB_HOST`, independent
of the fetch list. Set it in `.env` to the checkout's `sediment.repositoryHost`
without scheme or port. Compose passes the host to the API. Use a unique
webhook secret for that host. A valid signature with a conflicting forge URL
returns 403 before storage.

For additional GitHub hosts, set `SEDIMENT_GITHUB_WEBHOOK_SECRETS` to a JSON
object mapping each additional hostname to a distinct secret of at least
24 printable ASCII characters without spaces. Omit the primary host from this
map. Each signature selects one host. All hosts use the deployment organization.
Restart the API after rotating or removing a binding.

### Assign ingest credentials

The generator creates `gateway`, `ci` and `compute` entries plus one
`ingest:client` entry per `--ingest-client`. Give each sender only its own
`token` value. Each name in `SEDIMENT_INGEST_TOKENS` requires one scope.

```json
{
  "alice-laptop": {"scope":"ingest:client","token":"<client secret>"},
  "gateway": {"scope":"ingest:gateway","token":"<gateway secret>"},
  "ci": {"scope":"ingest:ci","token":"<CI secret>"},
  "compute": {"scope":"ingest:compute","token":"<platform secret>"}
}
```

Before upgrading, replace each old string entry with a scoped object.
Keep the JSON on one line in the private environment file. Generate distinct
secrets with `openssl rand -hex 32`. Restart the API and re-enroll clients
with `sediment login --capture`. The legacy `SEDIMENT_API_BEARER_TOKEN`
can only send client events and logs. Check the returned `authority` at
`/v1/me` before enabling a sender.

For a remote demo on a disposable deployment, log in as an operator,
enroll a client and set `SEDIMENT_GATEWAY_INGEST_TOKEN` in the operator
process before running `sediment demo --force`. The demo checks all three
credentials before writing. Never distribute the gateway key to developers.

### Configure PostgreSQL

Keep the generated hexadecimal passwords and the `sediment-postgres` volume.
Keep `postgres:5432` internal. Compose builds separate connection URLs.
The gateway gets no database credentials.

| Password | Role | Purpose |
| --- | --- | --- |
| `POSTGRES_PASSWORD` | `sediment` | Initialize PostgreSQL and provision roles |
| `SEDIMENT_MIGRATOR_PASSWORD` | `sediment_migrator` | Own and migrate the schema |
| `SEDIMENT_RUNTIME_PASSWORD` | `sediment_runtime` | Read and append Facts for the API |
| `SEDIMENT_OPERATOR_PASSWORD` | `sediment_operator` | Run checks, reports, exports and Quarantine |

### Start the API and database

Refresh both labels before every build. The digest includes local edits
and new build inputs even when the commit is unchanged.

```bash
set -e
SEDIMENT_SOURCE_REVISION="$(git rev-parse HEAD)"
SEDIMENT_SOURCE_DIGEST="$(uv run --python 3.12.16 --no-project python scripts/create_deploy_env.py --source-digest)"
export SEDIMENT_SOURCE_REVISION SEDIMENT_SOURCE_DIGEST
docker compose up --build --wait --wait-timeout 120
```

Check the API on the host.

```bash
curl --retry 30 --retry-connrefused --retry-delay 2 --max-time 5 \
  -fsS http://127.0.0.1:8000/health
```

Expect `"status":"ok"` and the release version. If startup times out,
check the services in order. Migrations wait for healthy PostgreSQL.
The API waits for successful migrations.

```bash
docker compose ps -a
docker compose logs postgres migrate api
```

## Expose a public HTTPS endpoint

Point the API hostname at your proxy. Forward HTTPS to `http://127.0.0.1:8000`,
preserving bodies and authorization headers. Rate-limit authentication
and restrict inbound traffic to the proxy. Clients log in at the HTTPS origin.

With an existing proxy, leave the `https` profile off. **Bundled Traefik
also starts LiteLLM.** To use it, [configure the gateway](#enable-the-litellm-gateway),
set `SEDIMENT_DOMAIN` and `SEDIMENT_ACME_EMAIL` in `.env`, and open ports
80 and 443 for ACME and TLS. Review [TLS settings](security.md#inbound-traefik-tls)
and preserve the certificate volume. Refresh the [build labels](#start-the-api-and-database)
before `docker compose --profile https up --build --wait`.

## Verify the deployment

From a client, substitute your hostname in
`curl -fsS https://sediment-api.example.com/health`. Check that status and
version match loopback. On the host, verify the database.

```bash
docker compose --profile operator run --rm operator sediment db status
docker compose --profile operator run --rm operator sediment facts
```

Expect `at_head` and zero Facts on a new deployment. Record the revision,
image identities and [restore test](maintain.md#back-up-and-restore).
[Enroll one machine](../capture/team.md) and verify capture.

## Set up an operator shell

For database reports, Derivations, exports and Quarantine, run this on the host.

```bash
docker compose --profile operator run --rm operator sh
```

The container sets the operator database URL, organization, Mirror path
and disk staging directory. Save results under `/data/export` to survive
container removal. For HTTP reads, use `sediment login <HTTPS origin>` on a
trusted machine with an operator token. Login doesn't grant database access.

## Optional capture services

### Configure private mirrors

Review [network exposure](security.md#limit-network-exposure) and the API
image. Release checks exclude custom mounts. Create `~/.config/sediment/netrc`
with mode `0600`, readable by the API user. Grant read-only access to contents
of selected repositories.

```text
machine github.com login x-access-token password <fine-grained PAT>
```

Mount it in `docker-compose.override.yml`.

```yaml
services:
  api:
    volumes:
      - ~/.config/sediment/netrc:/home/sediment/.netrc:ro
```

Run `docker compose up -d --no-deps api`. After a
[test Push](../capture/team.md#verify-forge-delivery), check
`docker compose logs --since 10m api` for fetch errors. A Push alone
doesn't prove Mirror access.

### Connect an existing LiteLLM gateway

Beside the gateway config, install `litellm/sediment_callback.py` and copy
`cli/sediment_cli/delivery.py` as `sediment_delivery.py`. Make both importable.

```yaml
litellm_settings:
  callbacks: sediment_callback.handler
```

Set these in the gateway's private environment.

```bash
export SEDIMENT_INGEST_URL=https://sediment-api.example.com
export SEDIMENT_GATEWAY_INGEST_TOKEN='<gateway secret>'
```

- Match the token to a gateway entry in `SEDIMENT_INGEST_TOKENS`.
  Never use an operator token. After changing the token map, recreate the API
  with `docker compose up -d --no-deps api`.
- Use HTTPS outside loopback. On a trusted container network,
  `SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN` permits one exact HTTP origin,
  such as `http://api:8000`. Redirects remain disabled.
- Send a real Session ID through metadata or a supported protocol.
  Missing IDs cause `gateway_ingest_skipped_no_session`. Upgrade the API
  before clients when Session parsing changes.
- For [replay](../capture/local.md#preserve-prepared-payloads-through-outages),
  set `SEDIMENT_DELIVERY_DIR` with consent. Otherwise delivery is direct.
- Only for authorized debugging, set `SEDIMENT_CAPTURE_DIR` to an absolute,
  encrypted path. Raw fixtures can expose prompts, responses, code and keys.
  Require gateway ownership, directories `0700`, files `0600` and no links.
  On `fixture_write_failed` check permissions. Delete fixtures after use.

### Enable the LiteLLM gateway

With the default `.env`, `docker compose up` omits the gateway. The
`gateway` and `https` profiles mount [the model routes](../../litellm/config.yaml), callback and
delivery helper read-only. Scan and patch the pinned LiteLLM image yourself.

In `.env`, set `ANTHROPIC_API_KEY` for `claude-*`. Keep
`SEDIMENT_GATEWAY_INGEST_TOKEN` equal to the `token` of the generated `gateway` entry in
`SEDIMENT_INGEST_TOKENS`. Compose passes only this ingest key to the callback.

**Restrict clients to machines you control.** This gateway requires the
administrative `LITELLM_MASTER_KEY` for model requests. Other keys can
return `400 No connected db.`

With consent to store captured data, set
`SEDIMENT_DELIVERY_DIR=/data/delivery/pending` for automatic replay. To replace
recognized credentials first, set `SEDIMENT_DELIVERY_REDACT=1`.
Leave it empty for direct delivery.

Refresh [build labels](#start-the-api-and-database). The gateway waits for
a healthy API and a writable delivery volume.

```bash
docker compose --profile gateway up --build --wait
docker compose --profile gateway ps gateway
curl -fsS http://127.0.0.1:4000/health/liveliness
```

Proxy the gateway hostname to `http://127.0.0.1:4000` or use the bundled
proxy's `/llm` path. Make an authenticated model request and
[verify the captured call](../capture/team.md#verify-capture).
For startup failures, inspect `docker compose logs gateway`. To reload
route changes, run `docker compose --profile gateway restart gateway`.

For blocked deliveries, fix the API or credentials. Stop the gateway to
release the replay lock before retrying.

```bash
docker compose --profile gateway stop gateway
docker compose --profile gateway run --rm --no-deps --entrypoint python gateway /app/sediment_delivery.py replay --retry-blocked
docker compose --profile gateway run --rm --no-deps --entrypoint python gateway /app/sediment_delivery.py status
```

Resolve remaining failures and repeat until the blocked count clears.
Restart automatic replay with `docker compose --profile gateway up -d --no-deps gateway`.

## Bare hosts and EC2

Use a dedicated service account and persistent storage. On EC2, restrict
inbound access to the proxy and administrators. Keep PostgreSQL private.

With existing PostgreSQL 17 and HTTPS, install the [verified CLI](security.md#verify-a-release)
and create an empty database. [Qualify managed services](../adr/0027-postgresql-without-superuser.md)
first. In a private administrator shell, set `SEDIMENT_BOOTSTRAP_DATABASE_URL`
and [distinct role passwords](../reference/cli.md#sediment-db-provision).
Run `sediment db provision` once. Close that shell.

### Configure the bare service

Give the supervisor your organization, database host, percent-encoded
passwords and allowed Git hosts.

```bash
export SEDIMENT_ORG_ID=acme
export SEDIMENT_MIGRATOR_DATABASE_URL='postgresql+psycopg://sediment_migrator:<migrator password>@db.internal:5432/sediment'
export SEDIMENT_DATABASE_URL='postgresql+psycopg://sediment_runtime:<runtime password>@db.internal:5432/sediment'
export SEDIMENT_ALLOWED_CLONE_HOSTS='["github.com"]'
export SEDIMENT_DEV_MODE=false
```

Start `sediment server --host 127.0.0.1 --port 8000`. Preserve
`~/.sediment/server`. Configure [HTTPS](#expose-a-public-https-endpoint)
and check `/health`. In a separate operator shell, set the same organization,
`SEDIMENT_DATABASE_URL` for `sediment_operator` and `SEDIMENT_MIRROR_PATH`
to the service account's `~/.sediment/server/mirror`. Check `sediment db status`
and `sediment facts`.

## Opt in to multiple API processes

**Staging only.** Keep one worker with pool size 5 and overflow 5 in
production pending [sustained load tests](../../sim/enterprise/workers.md).
The local `sediment server` runs one worker.

Budget **replicas × workers × 2 × (pool size + overflow)** PostgreSQL
connections. Each process has separate request and background pools.
Reserve room for overlapping deployments, migrations, monitoring, backups
and exports. Two default workers alone exhaust Compose's 40 connections.

After migration, test two workers with this `workers.yaml` override.
It allows 20 connections per replica, the same as one default worker.

```yaml
services:
  api:
    command: ["uvicorn", "sediment_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
    environment:
      SEDIMENT_API_POOL_SIZE: "3"
      SEDIMENT_API_MAX_OVERFLOW: "2"
```

```bash
docker compose -f docker-compose.yml -f workers.yaml up -d --no-deps --wait api
docker compose logs api
```

Use a positive worker count, pool size 1–100 and overflow 0–100.
Checkout times out after 30 seconds. Check `api_connection_ceiling`,
startup logs, connections and backlog per worker. Any healthy worker
can answer `/health`.

Each process has two query slots, two Mirror threads and a 16-entry Mirror
queue. Enforce shared limits at ingress. Duplicate Pushes can trigger Git
work in multiple workers. Route each repository's webhooks to one worker
or use a single process with Mirrors. Route each credential's `/v1/logs`
traffic to one worker too. Workers don't share
[split tool exports](../capture/local.md#split-tool-exports), and a restart
loses the decisions still waiting for a result.

To roll back, drain traffic and omit the worker override.

```bash
docker compose -f docker-compose.yml up -d --no-deps --force-recreate --wait api
```

Check health and replay pending deliveries. No schema downgrade is needed.
