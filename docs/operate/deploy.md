# Deploy Sediment on your own host
Use an existing PostgreSQL host, HTTPS proxy, and process supervisor. For an empty instance, follow [Deploy on EC2](deploy-ec2.md).

## Before you begin
- A Debian or Ubuntu host, or macOS with Homebrew, with at least 4 CPU cores and 8 GB of memory
- Git, `curl`, and OpenSSL
- A dedicated operating-system account to run Sediment
- A dedicated, empty PostgreSQL 17 database on a private network, and either an administrator connection to it or a database administrator who creates Sediment's roles for you. The administrator is a superuser, or a role with `CREATEROLE` that owns the database.
- A reverse proxy that serves a stable HTTPS hostname
- Persistent storage for the account's home directory

## Install Sediment
As the service account, [verify a release](security.md#verify-a-release) and substitute its version.
```bash
SEDIMENT_VERSION=0.8.0
SEDIMENT_INSTALLER="$(mktemp)" &&
  curl -fsSL https://sediment.so/install.sh -o "$SEDIMENT_INSTALLER" &&
  UV_NO_BUILD=1 sh "$SEDIMENT_INSTALLER" --method uv --version "$SEDIMENT_VERSION" &&
  rm "$SEDIMENT_INSTALLER"
```
Follow any `PATH` instructions. Check the version with `sediment --version`.
For matching agent instructions, run `sediment guide`.

## Create the database roles
Never share the database with another application. Separate schema ownership (`sediment_migrator`), API access (`sediment_runtime`), and operations (`sediment_operator`).

Sediment doesn't claim support for a managed PostgreSQL service, such as Amazon RDS, until the service passes the [qualification in ADR 0027](../adr/0027-postgresql-without-superuser.md#qualification-before-compatibility-claims).

Use an empty database for a new deployment. When moving an existing single-owner deployment to separate roles, a superuser can transfer Sediment tables to the migrator only if `public.alembic_version` is present. Provisioning refuses untracked Sediment tables even when their columns match.

1. For custom names, export `SEDIMENT_MIGRATOR_ROLE`, `SEDIMENT_RUNTIME_ROLE`, and `SEDIMENT_OPERATOR_ROLE` here and on the server. Use matching names in all URLs.
2. As the service account, create the only password copy. Keep it private. Never overwrite it.
   ```bash
   (
     umask 077
     mkdir -p ~/.sediment
     set -o noclobber
     cat > ~/.sediment/database-roles.env <<EOF_ROLES
   SEDIMENT_MIGRATOR_PASSWORD=$(openssl rand -hex 32)
   SEDIMENT_RUNTIME_PASSWORD=$(openssl rand -hex 32)
   SEDIMENT_OPERATOR_PASSWORD=$(openssl rand -hex 32)
   EOF_ROLES
   )
   ```
3. With administrator access, enter the administrator URL only at the prompt. Percent-encode reserved password characters.
     ```bash
     (
       set -a; . ~/.sediment/database-roles.env; set +a
       read -rs -p 'Administrator URL: ' SEDIMENT_BOOTSTRAP_DATABASE_URL; echo
       export SEDIMENT_BOOTSTRAP_DATABASE_URL
       sediment db provision
     )
     ```
     Expect `database roles provisioned and schema upgraded`. If a check fails, apply the suggested fix and retry.

   Alternatively, print the SQL for your administrator. Run `sediment db provision --print-sql --database sediment > sediment-roles.sql`.
     Run `sediment-roles.sql` as administrator in `sediment`. Set passwords from `~/.sediment/database-roles.env` separately.

## Configure the server
Substitute your organization, database host, percent-encoded passwords, and allowed Git hosts.
```bash
export SEDIMENT_ORG_ID=acme
export SEDIMENT_MIGRATOR_DATABASE_URL='postgresql+psycopg://sediment_migrator:<migrator password>@db.internal:5432/sediment'
export SEDIMENT_DATABASE_URL='postgresql+psycopg://sediment_runtime:<runtime password>@db.internal:5432/sediment'
export SEDIMENT_ALLOWED_CLONE_HOSTS='["github.com"]'
export SEDIMENT_DEV_MODE=false
```
`SEDIMENT_ALLOWED_CLONE_HOSTS` lists Git hosts the mirror may fetch. `SEDIMENT_GITHUB_HOST` is the hostname GitHub webhook routes store on Facts. It defaults to `github.com`. The routes don't read that host from the payload URL. For a self-hosted GitHub forge, export `SEDIMENT_GITHUB_HOST` in this environment, set to that forge's DNS hostname, with no scheme or port. If you change it on a running server, restart the server before it accepts webhooks. Match each checkout's `sediment.repositoryHost`. `sediment server` reads the process environment at startup. It doesn't load this variable from `~/.sediment/server/server.env`.
Give the supervisor this private environment on every start. Never include administrator credentials. URL options support only TLS settings such as `sslmode` and `sslrootcert`.
```bash
SEDIMENT_DATABASE_URL="$SEDIMENT_MIGRATOR_DATABASE_URL" sediment db check
```
Expect `passed`. Apply any suggested fixes. Manual provisioning leaves the schema `absent` until startup.

## Start the API
1. Start the server with `sediment server --host 127.0.0.1 --port 8000`.
   Startup checks grants, removes the migrator credential, and serves as runtime only. Concurrent migrations wait up to two minutes.
2. In a second terminal, check readiness with `curl -fsS http://127.0.0.1:8000/health`.
   The response shows `"status":"ok"` and the installed version.
3. Stop the server. Configure automatic restart after failure or reboot with the same command, account, and environment.

Sediment writes its generated API tokens to `~/.sediment/server/server.env`, and its Git mirrors to `~/.sediment/server/mirror`. Keep `~/.sediment` on persistent storage.

## Expose HTTPS
1. Configure your reverse proxy to forward your HTTPS hostname to `http://127.0.0.1:8000`. Preserve request bodies and `Authorization` headers, and rate-limit authentication attempts. The API doesn't rate-limit them.
2. From another machine, check the public endpoint with `curl -fsS https://sediment.example.com/health`.
   The response matches the local check.

## Set up an operator shell
1. For direct database commands as `sediment_operator`, substitute your organization and database host.
   ```bash
   export SEDIMENT_ORG_ID=acme
   export SEDIMENT_MIRROR_PATH="$HOME/.sediment/server/mirror"
   OPERATOR_PASSWORD="$(sed -n 's/^SEDIMENT_OPERATOR_PASSWORD=//p' ~/.sediment/database-roles.env)"
   export SEDIMENT_DATABASE_URL="postgresql+psycopg://sediment_operator:$OPERATOR_PASSWORD@db.internal:5432/sediment"
   unset OPERATOR_PASSWORD
   ```
2. Run `sediment db status`. Expect `at_head`.
3. Sign in to the API with the operator token:
   ```bash
   sediment login http://127.0.0.1:8000
   sediment facts
   ```
   On loopback, `sediment login` reads the operator token from `~/.sediment/server/server.env`. `sediment facts` prints zero counts until the first capture arrives.

## Next steps
1. [Enroll your team](run-pilot.md).
2. Before you rely on the data, set up backups with [Maintain a deployment](maintain.md#back-up-and-restore).
