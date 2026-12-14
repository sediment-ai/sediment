# Rehearse the single-host Compose deployment
Build a source revision with Docker Compose. For production packages, use [EC2](deploy-ec2.md) or [your own host](deploy.md).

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
Run host commands from this checkout. For concurrent stacks, [isolate projects and ports](#run-a-second-local-deployment).

If `sediment server` occupies port 8000, stop it with Ctrl+C or select another port. Compose uses a separate database.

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

Set `SEDIMENT_GITHUB_HOST` in `.env` to the forge's DNS hostname, with no scheme or port. Recreate the API before it accepts webhooks:

```bash
docker compose up -d --no-deps api
```

Match each checkout's `sediment.repositoryHost`. If the hostnames differ, webhook Facts can't join Session-to-commit observations.

Privately distribute only each machine’s entry in `SEDIMENT_INGEST_TOKENS`. Reserve `SEDIMENT_OPERATOR_TOKEN` for reads. [Rotate credentials](#upgrade-the-deployment) to add clients.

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
```bash
curl --retry 30 --retry-connrefused --retry-delay 2 --max-time 5 \
  -fsS http://127.0.0.1:8000/health
```
```text
{"status":"ok","version":"0.8.0"}
```
PostgreSQL must pass health checks before `migrate` runs. The API waits for migration success. If readiness fails within 120 seconds after build, inspect logs before retrying.
```bash
docker compose ps -a
docker compose logs postgres migrate api
```

### Run a second local deployment
Before its first start, set these values in the second checkout's private `.env`:
```dotenv
COMPOSE_PROJECT_NAME=sediment-evaluation
SEDIMENT_API_PORT=18080
SEDIMENT_GATEWAY_PORT=14000
```
Keep the project name stable to reuse volumes. Check this instance at `http://127.0.0.1:18080`. Examples assume the default `sediment` project and ports 8000 and 4000.

## Expose a public HTTPS endpoint
- If you operate external ingress, leave the `https` profile disabled.
- Forward HTTPS to `http://127.0.0.1:8000`. Keep ports on loopback. Preserve bodies and authorization headers. Rate-limit authentication at ingress.
- If you use Cloudflare, follow its [local tunnel setup](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/create-local-tunnel/) and [service installation](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/as-a-service/linux/). Cloudflare carries requests through its network. If your data must stay within your own network, use an internal proxy.
- For `sediment login`, use a bare HTTPS origin without credentials, query, fragment, or path. Only literal loopback permits HTTP.

## Configure capture
1. For private repositories, [configure read-only mirror credentials](#configure-private-mirrors).
2. [Configure GitHub webhooks](../capture/managed-capture.md#configure-push-and-ci-capture) for Pushes, pull requests, repository changes, and continuous integration (CI) outcomes.
3. Optional: [Enable the LiteLLM gateway](#enable-the-litellm-gateway) or [connect an existing gateway](#connect-an-existing-litellm-gateway) for Inference calls. Keep the developer's selected model unchanged.

### Configure private mirrors
Before mounting private Git credentials, review the image and Git configuration requirements in [Secure a deployment](security.md). The supplied release evidence doesn't cover custom credential mounts. Then mount a deployment-local `.netrc` through `docker-compose.override.yml`:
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
Restrict the token to **Contents: read-only** on selected repositories. Run `docker compose up -d --no-deps api`. After enrollment, [verify a test Push](run-pilot.md#verify-forge-delivery). Check `docker compose logs --since 10m api` for fetch failures. A Push alone doesn’t prove Mirror access.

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
- For [replay](../capture/local-capture.md#preserve-prepared-payloads-through-outages), set `SEDIMENT_DELIVERY_DIR` to private persistent storage only with consent. Payloads can contain credentials and code. Without storage the callback attempts direct delivery.
- For authorized debugging only, set `SEDIMENT_CAPTURE_DIR` to a private absolute path on encrypted storage. Raw fixtures can expose prompts, code, responses, and credentials. Require gateway ownership, mode `0700` for directories and `0600` for files, and no links. On `fixture_write_failed`, check permissions. Delete fixtures after use.
- Clients must carry a real Session identifier through metadata or a supported protocol carrier. The API skips unresolved calls and logs `gateway_ingest_skipped_no_session`. Upgrade the server before clients when identity parsing changes.

## Verify the deployment
For remote clients, run `curl -sf https://sediment-api.example.com/health`. For Docker Desktop, use the [loopback check](#start-the-api-and-database).
Run the operator profile to check database access and create its export and staging volumes:
```bash
docker compose --profile operator run --rm operator sediment facts
docker compose ps -a postgres migrate api
```
Expect healthy API and database containers, `Exited (0)` for migration, and zero counts from `sediment facts` before capture. Run `docker compose --profile operator run --rm operator sediment db status`.
Require `at_head`. Record revision, images, health, schema, and [restore results](#back-up-and-restore). Verify live evidence with [team enrollment](run-pilot.md).

To restart, run `docker compose down` then `docker compose up --wait --wait-timeout 120`. Retain `.env`. Omit `--volumes` to keep Facts.

### Enable the LiteLLM gateway
- You own patches and scans for the pinned upstream LiteLLM image. The profile mounts the callback and `litellm/config.yaml` read-only.
- Add `ANTHROPIC_API_KEY` to `.env` for `claude-*`. Preserve the gateway ingest token. Protect `LITELLM_MASTER_KEY`. It grants administrative access and authenticates agents. Other keys can return 400 `No connected db.`
- Only with consent for unredacted storage, set `SEDIMENT_DELIVERY_DIR=/data/delivery/pending` in `.env`. `gateway-volume` grants the gateway user access to `sediment-delivery`. The gateway runs replay. Leave empty for direct delivery.

```bash
set -e
SEDIMENT_SOURCE_REVISION="$(git rev-parse HEAD)"
SEDIMENT_SOURCE_DIGEST="$(uv run --python 3.12.15 --no-project python scripts/create_deploy_env.py --source-digest)"
export SEDIMENT_SOURCE_REVISION SEDIMENT_SOURCE_DIGEST
docker compose --profile gateway up --build --wait --wait-timeout 120
docker compose --profile gateway ps gateway
```
Compose checks gateway liveness. Also require a successful authenticated model request and captured Inference call before declaring that path ready. If you use external ingress, route its HTTPS gateway hostname to `http://127.0.0.1:4000`. The supplied proxy instead serves the gateway at `/llm` on the API hostname. The gateway receives provider and ingest credentials, but no database credentials. Its callback sends Inference calls to `http://api:8000`. A capture failure doesn't retract a successful model response.

On `best_effort`, repair unsafe, busy, or unavailable storage. Upgrade the API first. An incompatible callback envelope blocks replay with 422.

To retry blocked entries after correcting the API or credentials, stop the gateway so its callback releases the delivery lock. The one-off helper uses the same configured volume, endpoint, and credentials:
```bash
docker compose --profile gateway stop gateway
docker compose --profile gateway run --rm --no-deps --entrypoint python gateway /app/sediment_delivery.py replay --retry-blocked
docker compose --profile gateway run --rm --no-deps --entrypoint python gateway /app/sediment_delivery.py status
```
If blocked entries remain, correct the reported failure and repeat the bounded replay. When recovery is complete, restart the gateway and its automatic worker with `docker compose --profile gateway up -d --no-deps gateway`.
If the gateway exits, inspect `docker compose logs gateway`.

Use [Configure inference-call capture](../capture/managed-capture.md#configure-inference-call-capture) to route clients and verify both the model request path and the capture path.

### Enable agent-requested retrieval
Rename any ingest client called `retrieval`. Add [retrieval settings](resume-with-evidence.md#enable-agent-requested-retrieval) to `.env` and run `docker compose up -d --no-deps api`.

## Upgrade the deployment
Review `CHANGELOG.md` and [release security](security.md). Back up and test restoration. Time blocking migrations on the copy before scheduling downtime.

Stop the API and gateway before changing database roles or credentials. Preserve `POSTGRES_PASSWORD`: changing it in `.env` doesn't rotate an initialized server.

If your existing `.env` predates separate database roles and operator tokens, prepare its replacement before running Compose against the updated checkout:
1. From the existing checkout, stop the API and gateway. Save the encrypted database backup and its restore record.
2. Update the checkout. Restrict the existing credential file before opening it, then generate a separate private candidate:
   ```bash
   SEDIMENT_REVISION='<full commit hash to deploy>'
   git fetch --tags origin &&
     git checkout --detach "$SEDIMENT_REVISION" &&
     test "$(git rev-parse HEAD)" = "$SEDIMENT_REVISION" &&
     chmod 600 .env &&
     uv run --python 3.12.15 --no-project python scripts/create_deploy_env.py --output .env.next
   ```
3. In `.env.next`, preserve `POSTGRES_PASSWORD`, `SEDIMENT_ORG_ID`, webhook secret, clone hosts, provider and gateway keys, and retention settings. Keep the generated role passwords, operator token, and gateway ingest credentials. Retain `SEDIMENT_API_BEARER_TOKEN` only for older clients. Require `SEDIMENT_DEV_MODE=false`.
4. Replace the old file with `mv .env.next .env`. The candidate is mode 0600 throughout.
5. Rerun the build and start commands from [Deploy the API](#deploy-the-api). If provisioning rejects unknown ownership or objects, investigate them instead of granting the API bootstrap authority. Do not start the old API against the confined roles.
6. After the API is healthy, reenroll operator clients with the operator token. Old capture clients can retain the compatibility ingest token until you migrate them.

For a deployment already using separate credentials, preserve its private `.env` and use the same update sequence:
```bash
set -e
SEDIMENT_REVISION='<full commit hash to deploy>'
git fetch --tags origin
docker compose --profile gateway stop gateway api
git checkout --detach "$SEDIMENT_REVISION"
test "$(git rev-parse HEAD)" = "$SEDIMENT_REVISION"
SEDIMENT_SOURCE_REVISION="$(git rev-parse HEAD)"
SEDIMENT_SOURCE_DIGEST="$(uv run --python 3.12.15 --no-project python scripts/create_deploy_env.py --source-digest)"
export SEDIMENT_SOURCE_REVISION SEDIMENT_SOURCE_DIGEST
docker compose up --build --force-recreate --wait --wait-timeout 120 postgres migrate api
curl --retry 30 --retry-connrefused --retry-delay 2 --max-time 5 \
  -fsS http://127.0.0.1:8000/health
```
If you use the gateway, rebuild and start that profile after the API is healthy. Run fresh scans against the images you built; release evidence for different image identities doesn't attest to your local build.

- For database rotation, stop the API and gateway. Change the relevant `.env` passwords and provision again before restarting clients.
- For enrollment, generate a unique token with `uv run --no-project python -c 'import secrets; print(secrets.token_hex(32))'`. Reserve `operator`, `legacy`, and `retrieval`.
- Add or rotate only the affected `SEDIMENT_INGEST_TOKENS` entry. Update its client, including the gateway if applicable. Run `docker compose up --wait --wait-timeout 120 api`. Never regenerate `.env`.
- Rotate operator access separately. After migrating older clients, remove `SEDIMENT_API_BEARER_TOKEN`.

Upgrade the API before gateway callbacks and capture clients. Verify `sediment db status` reports `at_head` before resuming capture.

Before `0011_inference_call_aliases`, stop all replicas and Fact writers. [Call indexing](../adr/0023-indexed-call-identifiers.md) blocks reads and writes across retained history including Quarantine. Measure disk growth and duration on a restore. Budget memory for the largest output. Restart only the matching API after success.

## Operating cadence
Each week, inspect storage usage, review failed scans and upstream fixes, and check Fact growth and outcomes:
```bash
docker compose --profile operator run --rm operator sediment facts
docker compose --profile operator run --rm operator sediment report model
```
Apply security fixes within your deployment's update deadlines. Track the support end date in `security-support.json`.

### Back up and restore
On a separate recovery machine, generate an [age identity](https://github.com/FiloSottile/age). Keep its private key off the deployment host. Put only its public recipient in `BACKUP_RECIPIENT` on that host. In Bash, stream a PostgreSQL custom archive directly into encryption:
```bash
(
  set -euo pipefail
  umask 077
  install -d -m 700 "$HOME/sediment-backups"
  backup="$HOME/sediment-backups/sediment-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
  set -o noclobber
  if ! docker compose exec -T postgres sh -ec \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump -U sediment -d sediment --format=custom' \
    | age --recipient "${BACKUP_RECIPIENT:?Set the recovery public recipient}" > "$backup"; then
    echo 'Backup failed; inspect and remove the incomplete encrypted file.' >&2
    exit 1
  fi
  test -s "$backup"
  ls -l "$backup"
)
```
Keep the mode-0600 encrypted backup off-host. Reject incomplete pipelines. `pg_dump` excludes Mirrors and exports.
1. On the recovery host, use the original revision and an empty disposable database. Use a private credential file. With `pipefail`, decrypt into `pg_restore --exit-on-error --no-owner --no-privileges --dbname <disposable-database>`.
2. Provision roles after restoration. Compare schema revision, Fact counts, Quarantine history, and a representative export.
3. Record backup time, result, and recovery duration. Destroy only the disposable database. Retest before enrollment and after schema or backup-tool changes.

If you enable the gateway, review unresolved completion identity with `docker compose logs api | grep gateway_ingest_skipped_no_session`.
Each line names an inference call that arrived without a resolvable Session id.

## Privacy and data handling
### Where data lives
| Volume | Contents |
| --- | --- |
| `sediment-postgres` | Facts and schema |
| `sediment-mirror` | Bare Git mirrors |
| `sediment-export` | Operator-created exports |
| `sediment-certificates` | HTTPS certificate private keys and renewal state |
| `sediment-staging` | Private, disposable Derivation and export payloads; may contain unredacted content |
| `sediment-delivery` | Optional unredacted gateway retries |

- Host administrators can read environments and mounts. Operator reads expose content. Retrieval grants expose selected Sessions. Capture tokens grant no reads.
- Facts and Mirrors never expire. Authorize raw retention explicitly. Protect Mirrors, fixtures, and backups independently of Basic redaction.
- Enforce quotas on Docker and export storage. Alert before 80% use. Reserve backup space and at least 1 GiB free for Mirror work.

### Quarantine and wholesale deletion
Quarantine excludes a Fact from every Derivation and export without changing the Fact row. An append-only audit log records each quarantine and release.

Bulk inference-call quarantine dry-runs unless you pass `--apply`:
```bash
docker compose --profile operator run --rm operator sediment quarantine-inference-calls \
  --session-id sess-smoke --reason 'smoke-test facts'
docker compose --profile operator run --rm operator sediment quarantine-inference-calls \
  --session-id sess-smoke --reason 'smoke-test facts' --apply
```
Quarantine other Fact tables by Fact id:
```bash
docker compose --profile operator run --rm operator sediment quarantine pushes '<fact_id>' --reason '...'
docker compose --profile operator run --rm operator sediment release pushes '<fact_id>' --reason '...'
```
`sediment facts` shows the visible count. `sediment quarantine-log` shows the audit trail and the quarantine-state Provenance value.

[Quarantine captured data](maintain.md#quarantine-captured-data) explains the effect of a partial Edit observation quarantine.

To delete the deployment data, remove its Compose volumes. **This deletes Facts, mirrors, exports, staging, and buffered deliveries. You can't undo it.** Save any required database backup and exports first:
```bash
docker compose --profile gateway --profile https --profile operator down --volumes
```
To remove only the mirror, stop the stack, remove its volume, and restart:
```bash
docker compose down
docker volume rm sediment_sediment-mirror
docker compose up --wait --wait-timeout 120
```
The API recreates mirrors after later push webhooks.

### Network exposure
| Direction | Connection |
| --- | --- |
| Inbound | API on `127.0.0.1:8000`; gateway on `127.0.0.1:4000`. The `https` profile exposes proxy ports 80 and 443; external ingress supplies access otherwise. |
| Outbound from API | Git fetches to permitted clone hosts when mirroring is enabled. |
| Outbound from gateway | Model requests to Anthropic and capture callbacks to the API over the Compose network. |

- An empty `SEDIMENT_ALLOWED_CLONE_HOSTS` list admits public hosts only.
- To disable mirror fetches in this deployment, remove `SEDIMENT_MIRROR_PATH` from the API's `environment` in `docker-compose.yml` and recreate the API. Compose sets it directly; unsetting it in `.env` has no effect.
- PostgreSQL has no published port. Only provisioning, API, and operator services join its internal network. Local and TCP connections require password authentication through SCRAM (Salted Challenge Response Authentication Mechanism). The gateway has no database-network access.
- Compose applies read-only roots, temporary-storage and resource limits, rotated logs, and `no-new-privileges`. The API and gateway have no Linux capabilities. PostgreSQL keeps only the capabilities required to initialize volume ownership and drop privileges.
- Keep one API process within [execution limits](security.md#bound-api-work). Reserve 2 GiB each for API and gateway, 1 GiB for PostgreSQL, and extra capacity for migration and operator jobs.
- Review [image exceptions](../../security/vex.json) before a deployment. Database isolation and resource limits reduce exposure to unresolved native parser vulnerabilities. They don't remove vulnerable code or protect stored Facts after a database-process compromise. A custom network, SQL client, image, Git configuration, or credential distribution needs another review.
- For operation without public network access, provision software, container images, and dependencies inside your network.

## Troubleshooting
- **Image builds or pulls hang:** check Docker registry access and the configured credential helper.
- **`/health` responds but other requests reach the wrong process:** inspect `docker ps`. Another container may own port 8000.
- **`503 database_unavailable`** Restore database access. Retry the original bytes. Batches commit independently. Only retained events can replay.
- **API startup failure** Run `docker compose logs migrate api` and `docker compose --profile operator run --rm operator sediment db status`. Check for `at_head`.
- **Compose recreates another checkout's containers:** both checkouts selected the same project name. Keep the original deployment's `.env` intact. Set a distinct project name and ports in the evaluation checkout before starting it.
- **The gateway exits during startup:** run `docker compose logs gateway-volume gateway`. Its entrypoint names a missing `ANTHROPIC_API_KEY` or `LITELLM_MASTER_KEY` before LiteLLM starts.
- **An agent receives no model response through the gateway:** inspect `docker compose logs gateway` for client authentication, model routing, or Anthropic errors. The Sediment callback doesn't run until a model call succeeds.
- **An agent receives a response but no Inference call appears:** inspect `docker compose logs gateway api`. A callback authentication or ingest failure doesn't retract the successful model response.

Capture-path failures belong in [Configure local capture](../capture/local-capture.md#repair-or-recover-capture) or [Roll out managed capture](../capture/managed-capture.md#verify-the-rollout).

## Teardown
1. Use [Uninstall capture](../capture/local-capture.md#uninstall-capture) on developer machines that received a local install.
2. Follow [Remove managed capture](../capture/managed-capture.md#remove-managed-capture) to remove fleet hooks, gateway callbacks, telemetry, and forge webhooks.
3. If you need the dataset, create and extract the backup from [Operating cadence](#operating-cadence).
4. **Warning:** This permanently deletes the deployment volumes, including buffered deliveries. Run `docker compose --profile gateway --profile https --profile operator down --volumes` on the host.
5. Remove the ingress routes and DNS records that served this deployment.
