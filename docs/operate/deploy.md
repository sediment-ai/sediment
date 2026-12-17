# Deploy Sediment on one host

Run PostgreSQL 17, migrations and the API with Docker Compose. Terminate
HTTPS at a reverse proxy on the host. For a package installation, see
[bare hosts and EC2](#bare-hosts-and-ec2).

## Prerequisites
- a maintained host with at least 4 vCPUs and 8 GB of memory; allocate these resources to Docker Desktop's virtual machine when using it
- Docker Desktop or Docker Engine with Docker Compose
- Git, curl, uv, and the full hash of the Sediment commit you want to deploy
```bash
docker info >/dev/null && docker compose version
git --version && curl --version && uv --version
```
Require quotas, HTTPS ingress, and tested encrypted backups with an off-host age identity. Bind API and gateway ports to loopback.

## Deploy the API
Review [release security](security.md). Pin the deployment checkout.
```bash
SEDIMENT_REVISION='<full commit hash>'
git clone https://github.com/sediment-ai/sediment.git sediment &&
  cd sediment &&
  git checkout --detach "$SEDIMENT_REVISION" &&
  test "$(git rev-parse HEAD)" = "$SEDIMENT_REVISION"
```
Run the remaining commands from that checkout. Free loopback port 8000
before starting. Keep the Compose project name stable to reuse its volumes.

Generate a private `.env`. Repeat `--ingest-client` for each machine. Use an owner-only directory. Never source or distribute the file.
```bash
uv run --python 3.12.15 --no-project python scripts/create_deploy_env.py \
  --ingest-client alice-laptop --ingest-client bob-laptop
```
Edit these deployment settings in `.env`:

| Setting | Action |
| --- | --- |
| `SEDIMENT_ORG_ID` | Set the deployment's organization identifier. |
| `SEDIMENT_ALLOWED_CLONE_HOSTS` | Set the permitted Git hosts. The default is `["github.com"]`. |
| `SEDIMENT_DEV_MODE` | Keep `false`. |

`SEDIMENT_ALLOWED_CLONE_HOSTS` lists Git hosts the mirror may fetch. `SEDIMENT_GITHUB_HOST` is the hostname GitHub webhook routes store on Facts. It defaults to `github.com`. The routes don't read that host from the payload URL. The API service in `docker-compose.yml` doesn't pass `SEDIMENT_GITHUB_HOST`. While that service omits the variable, a value in `.env` doesn't reach the API. For a self-hosted GitHub forge, add this entry to that service's `environment`:

```yaml
SEDIMENT_GITHUB_HOST: "${SEDIMENT_GITHUB_HOST:-github.com}"
```

Set `SEDIMENT_GITHUB_HOST` in `.env` to the DNS name without scheme or port.
Match the forge hostname to each checkout's `sediment.repositoryHost` before
enabling webhooks. Share credentials only during [enrollment](../capture/team.md).

### Configure PostgreSQL
| Setting | Database role | Used by |
| --- | --- | --- |
| `POSTGRES_PASSWORD` | `sediment` | PostgreSQL initialization and the migration service's bootstrap connection. |
| `SEDIMENT_MIGRATOR_PASSWORD` | `sediment_migrator` | The migration service to own and migrate the schema. |
| `SEDIMENT_RUNTIME_PASSWORD` | `sediment_runtime` | The API to store and read Facts. |
| `SEDIMENT_OPERATOR_PASSWORD` | `sediment_operator` | The operator profile to run database checks, Derivations, exports, and quarantine operations. |

Keep `postgres:5432` internal. Preserve the `sediment-postgres` volume. The gateway receives no database credentials.

Compose builds `SEDIMENT_BOOTSTRAP_DATABASE_URL` for `migrate` and separate `SEDIMENT_DATABASE_URL` values for `api` and `operator`. Keep generated hexadecimal passwords.

### Start the API and database
Refresh both labels before every build. The revision identifies the checked-out commit. The digest includes local edits and new files in the build inputs, so refresh it even if the commit hasn't changed.
```bash
set -e
SEDIMENT_SOURCE_REVISION="$(git rev-parse HEAD)"
SEDIMENT_SOURCE_DIGEST="$(uv run --python 3.12.15 --no-project python scripts/create_deploy_env.py --source-digest)"
export SEDIMENT_SOURCE_REVISION SEDIMENT_SOURCE_DIGEST
docker compose up --build --wait --wait-timeout 120
```

Check readiness on the host.

```bash
curl --retry 30 --retry-connrefused --retry-delay 2 --max-time 5 \
  -fsS http://127.0.0.1:8000/health
```

Expect a healthy status and the release version, for example

```text
{"status":"ok","version":"1.1.0"}
```
PostgreSQL must pass health checks before `migrate` runs. The API waits for migration success. If readiness fails within 120 seconds after build, inspect logs before retrying.
```bash
docker compose ps -a
docker compose logs postgres migrate api
```

### Opt in to multiple API processes

The image pins Uvicorn `--workers 1` by default. Treat two workers with
pool size 3 and overflow 2 as an **opt-in staging** candidate only until
the sustained 87/s × 900 s and 174/s × 300 s gates in
[worker experiments](../../sim/enterprise/workers.md) pass. Keep the
single-process 5+5 default for production until then. For an ingestion
deployment with two workers, put this in a Compose override file such as
`workers.yaml` and apply it after the normal migration has succeeded.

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

Use a positive worker count. Each process validates the schema and roles,
then owns **two** independent SQLAlchemy pools. The request pool handles
ingest. A separate pool lets shutdown cancel expensive queries and mirror
work safely. Both take the same settings at startup. Pool size defaults
to 5 and must be positive. Overflow defaults to 5 and may be zero.
Checkout times out after 30 seconds. Neither setting affects migrations
or single-connection clients. The managed `sediment server` CLI starts one
worker and provisions the local database once. Startup logs
`api_connection_ceiling per_process=…` as `2 × (pool size + overflow)`.

Budget **replicas × workers × 2 × (pool size + overflow)** simultaneous
connections. The example allows ten for requests and ten more for background
work per replica. One default process also allows twenty. **Unsafe without
shrinking pools:** `--workers 2` at the 5+5 default is forty connections
per replica and exhausts Compose `max_connections=40` before migrate,
monitor, exports, backups or rollout overlap. Always set pool env when
raising workers. Include old and new replicas during rollout and other
clients. Two example replicas at 3+2 would also consume all forty slots
before those allowances. Each process validates its own configuration.
Operators must check the deployment total before scaling.

Each process admits two shared query slots (including retrieval), two
mirror threads and a mirror queue of sixteen. Apply any deployment-wide
limit at ingress. Push coalescing is process-local. Duplicate webhook
deliveries can schedule repeated Git work across processes. For
multi-worker deployments that refresh mirrors, sticky-route forge
webhooks so one process owns each repository, or keep a single worker
while mirrors are enabled. No periodic job starts per worker.

`/health` is liveness only: with multiple workers any one healthy child
can answer, so a single 200 does not prove every child is ready. Check
every worker's startup log, readiness, connection use and sender
backlog. To roll back, drain traffic, omit the override and run
`docker compose -f docker-compose.yml up -d --no-deps --force-recreate --wait api`.
Check health and replay pending deliveries. No schema downgrade is needed.
See the [worker experiments](../../sim/enterprise/workers.md) for limits.

## Expose a public HTTPS endpoint

Point your API hostname at the proxy. Forward HTTPS requests to
`http://127.0.0.1:8000`. Preserve request bodies and authorization headers.
Rate-limit authentication and restrict inbound traffic to the proxy.
Keep the database internal. Use a bare HTTPS origin for client login.

For an existing proxy, leave the Compose `https` profile disabled.
The bundled Traefik profile also starts the [gateway](#enable-the-litellm-gateway).
If you need both, configure the gateway first, set `SEDIMENT_DOMAIN` and
`SEDIMENT_ACME_EMAIL` in `.env`, and allow ports 80 and 443 for ACME and TLS.
Run `docker compose --profile https up --build --wait`. Preserve the
certificate volume across restarts. Review [TLS settings](security.md#inbound-traefik-tls).

## Verify the deployment

From a client, run `curl -fsS https://sediment-api.example.com/health` with
your hostname. Require the same version and healthy status as on loopback.
On the host, verify the schema and counts.

```bash
docker compose --profile operator run --rm operator sediment db status
docker compose --profile operator run --rm operator sediment facts
```

Expect `at_head` and zero Facts on a fresh deployment. Record the source
revision, image identities and [restore test](maintain.md#back-up-and-restore).
Then [enroll a test machine](../capture/team.md) and verify real capture.

## Set up an operator shell

For reports, Derivations and Quarantine, start a shell in the operator container.

```bash
docker compose --profile operator run --rm operator sh
```

The service sets the operator database URL, organization, Mirror path and
disk-backed staging directory. Save bundles and exports under `/data/export`
so they survive container removal. For HTTP reads, run `sediment login` with
the HTTPS origin and operator token on a trusted machine. API login alone
doesn't configure database access.

## Optional capture services

### Configure private mirrors
Review [network exposure](security.md#limit-network-exposure) and the image
you built before mounting private Git credentials. Release checks exclude custom
mounts. Add the following volume to `docker-compose.override.yml`.
```yaml
services:
  api:
    volumes:
      - ~/.config/sediment/netrc:/home/sediment/.netrc:ro
```
Create the file privately with mode `0600`. Make it readable by the API container's user without granting access to other host users:
```text
machine github.com login x-access-token password <fine-grained PAT>
```
Restrict the token to **Contents: read-only** on selected repositories. Run `docker compose up -d --no-deps api`. After enrollment, [verify a test Push](../capture/team.md#verify-forge-delivery). Check `docker compose logs --since 10m api` for fetch failures. A Push alone doesn’t prove Mirror access.

### Connect an existing LiteLLM gateway
Beside the gateway configuration, install `litellm/sediment_callback.py` and copy `cli/sediment_cli/delivery.py` as `sediment_delivery.py`. Make both importable.
```yaml
litellm_settings:
  callbacks: sediment_callback.handler
```
Set these variables in the gateway process environment:
```bash
export SEDIMENT_INGEST_URL=https://sediment-api.example.com
export SEDIMENT_API_BEARER_TOKEN='<ingest-only token>'
```
- Match `SEDIMENT_API_BEARER_TOKEN` to a gateway entry in `SEDIMENT_INGEST_TOKENS`. Never use an operator token. After edits or revocation, run `docker compose up -d --no-deps api`.
- Require HTTPS outside loopback (`localhost`, `127.0.0.0/8`, `[::1]`). On a trusted container network, `SEDIMENT_GATEWAY_LOCAL_HTTP_ORIGIN` permits one exact HTTP origin such as `http://api:8000`. No redirects or vendor log exceptions.
- For [replay](../capture/local.md#preserve-prepared-payloads-through-outages), set `SEDIMENT_DELIVERY_DIR` to private persistent storage only with consent. Payloads can contain credentials and code. Without storage the callback attempts direct delivery.
- For authorized debugging only, set `SEDIMENT_CAPTURE_DIR` to a private absolute path on encrypted storage. Raw fixtures can expose prompts, code, responses, and credentials. Require gateway ownership, mode `0700` for directories and `0600` for files, and no links. On `fixture_write_failed`, check permissions. Delete fixtures after use.
- Clients must carry a real Session identifier through metadata or a supported protocol carrier. The API skips unresolved calls and logs `gateway_ingest_skipped_no_session`. Upgrade the server before clients when identity parsing changes.

### Enable the LiteLLM gateway
- You own patches and scans for the pinned upstream LiteLLM image. The profile mounts the callback and `litellm/config.yaml` read-only.
- Add `ANTHROPIC_API_KEY` to `.env` for `claude-*`. Preserve the gateway ingest token. Protect `LITELLM_MASTER_KEY`. It grants administrative access and authenticates agents. Other keys can return 400 `No connected db.`
- Only with consent for unredacted storage, set `SEDIMENT_DELIVERY_DIR=/data/delivery/pending` in `.env`. `gateway-volume` grants the gateway user access to `sediment-delivery`. The gateway runs replay. Leave empty for direct delivery.

Refresh the [build labels](#start-the-api-and-database), then run
`docker compose --profile gateway up --build --wait`. With external ingress,
proxy the gateway hostname to `http://127.0.0.1:4000`. With the bundled
proxy, use the API hostname under `/llm`. Confirm an authenticated model
request and [check the captured call](../capture/team.md#verify-capture).

To retry blocked entries after correcting the API or credentials, stop the gateway so its callback releases the delivery lock. The one-off helper uses the same configured volume, endpoint, and credentials:
```bash
docker compose --profile gateway stop gateway
docker compose --profile gateway run --rm --no-deps --entrypoint python gateway /app/sediment_delivery.py replay --retry-blocked
docker compose --profile gateway run --rm --no-deps --entrypoint python gateway /app/sediment_delivery.py status
```
If blocked entries remain, correct the reported failure and repeat the bounded replay. When recovery is complete, restart the gateway and its automatic worker with `docker compose --profile gateway up -d --no-deps gateway`.
If the gateway exits, inspect `docker compose logs gateway`.

## Bare hosts and EC2

Use a dedicated service account with persistent storage. On EC2, restrict
the security group to the proxy and administrative access, and keep PostgreSQL
private. With Compose the preceding procedure stays the same.

If you already operate PostgreSQL 17 and HTTPS, install the
[verified CLI release](security.md#verify-a-release) on the host. Use a
dedicated empty database. Managed services require [qualification](../adr/0027-postgresql-without-superuser.md).
Run `sediment db provision` once in a private administrator shell with
`SEDIMENT_BOOTSTRAP_DATABASE_URL` and distinct migrator, runtime and operator
passwords as [documented in the CLI](../reference/cli.md#sediment-db-provision).
Close that shell before starting the service.

### Configure the bare service
Substitute your organization, database host, percent-encoded passwords, and allowed Git hosts.
```bash
export SEDIMENT_ORG_ID=acme
export SEDIMENT_MIGRATOR_DATABASE_URL='postgresql+psycopg://sediment_migrator:<migrator password>@db.internal:5432/sediment'
export SEDIMENT_DATABASE_URL='postgresql+psycopg://sediment_runtime:<runtime password>@db.internal:5432/sediment'
export SEDIMENT_ALLOWED_CLONE_HOSTS='["github.com"]'
export SEDIMENT_DEV_MODE=false
```
Provide these settings to the service supervisor. Run
`sediment server --host 127.0.0.1 --port 8000` and repeat the proxy and
verification steps. Preserve `~/.sediment/server` across restarts.
In a separate operator shell set the same organization, `SEDIMENT_DATABASE_URL`
for `sediment_operator` and `SEDIMENT_MIRROR_PATH=$HOME/.sediment/server/mirror`.
Never give the API administrator credentials.
