# Deploy Sediment on EC2
Run the API under systemd on one Amazon Elastic Compute Cloud (EC2) host. Docker Compose runs PostgreSQL and Traefik.

If you already run PostgreSQL and HTTPS, follow [Deploy Sediment on your own host](deploy.md) instead.

## Prepare the instance
1. Launch 64-bit Ubuntu 24.04 with at least four cores, 8 GB of memory, and encrypted persistent storage.
2. Connect over SSH as a dedicated non-root operator with `sudo`. Install `curl`, OpenSSL, and [Docker Engine with Compose](https://docs.docker.com/engine/install/ubuntu/).
3. [Enable Docker access](https://docs.docker.com/engine/install/linux-postinstall/). This grants root-level control. Sign in again. Verify `docker info` and `docker compose version` without `sudo`.
4. Associate an Elastic IP with the instance. Point the hostname's A record at it. If you publish AAAA, verify IPv6 reachability.
5. In the security group and host firewall, restrict SSH to your address. Keep 5432 and 8000 private. Allow inbound TCP 80 and 443 and outbound certificate requests for renewal.

## Configure SSH hybrid key exchange
1. Check both host and client. Ubuntu 24.04 can require an OpenSSH upgrade. Run `ssh -V`.
   Before pinning `mlkem768x25519-sha256`, require OpenSSH 9.9 or later on both ends; OpenSSH 10.0 prefers it by default. Older peers need a classical fallback.
2. As root, save only supported algorithms in `/etc/ssh/sshd_config.d/99-sediment-hybrid-kex.conf`. An unknown name prevents startup.
   ```text
   # Prefer hybrid ML-KEM; keep classical algorithms for peers that lack it.
   KexAlgorithms mlkem768x25519-sha256,sntrup761x25519-sha512,curve25519-sha256,curve25519-sha256@libssh.org,ecdh-sha2-nistp256,ecdh-sha2-nistp384,ecdh-sha2-nistp521,diffie-hellman-group-exchange-sha256,diffie-hellman-group16-sha512,diffie-hellman-group18-sha512,diffie-hellman-group14-sha256
   ```
   Then validate and reload with `sudo sshd -t && sudo systemctl reload ssh`.
3. In `~/.ssh/config`, configure the instance and SSH mirror hosts.
   ```text
   Host sediment-ec2
     HostName <elastic-ip-or-hostname>
     User <operator>
     KexAlgorithms mlkem768x25519-sha256,sntrup761x25519-sha512,curve25519-sha256,curve25519-sha256@libssh.org,ecdh-sha2-nistp256,ecdh-sha2-nistp384,ecdh-sha2-nistp521,diffie-hellman-group-exchange-sha256,diffie-hellman-group16-sha512,diffie-hellman-group18-sha512,diffie-hellman-group14-sha256
   ```
4. Verify negotiation. Expect `kex: algorithm: mlkem768x25519-sha256`. Run `ssh -v sediment-ec2 exit 2>&1 | grep 'kex: algorithm:'`.
Keep a classical algorithm until every client, jump host, and forge supports hybrid exchange. If you restrict `KexAlgorithms` to `mlkem768x25519-sha256`, retest every connection. See [SSH key exchange](security.md#ssh-key-exchange).

## Configure SSH identity keys
1. Check the host, clients, and forge. Never overwrite live keys. Do not create long-lived Ed25519-only keys. Sediment doesn't ship host image tooling.
   ```bash
   ssh -V
   ssh -Q HostKeyAlgorithms | grep mldsa
   ```
   Use experimental `mldsa44-ed25519` only when every peer supports `ssh-mldsa44-ed25519@openssh.com` (OpenSSH 10.4 or later). Otherwise use RSA-3072.
2. For compatible peers, generate a composite host key at an unused path.
   ```bash
   sudo ssh-keygen -t mldsa44-ed25519 -f /etc/ssh/ssh_host_mldsa44_ed25519_key -N "" -C "sediment-host"
   ```
   In `/etc/ssh/sshd_config.d/99-sediment-mldsa-hostkey.conf`, list all trusted host keys. Explicit `HostKey` entries disable the defaults.
   ```text
   HostKey /etc/ssh/ssh_host_mldsa44_ed25519_key
   HostKey /etc/ssh/ssh_host_ed25519_key
   HostKeyAlgorithms ssh-mldsa44-ed25519@openssh.com,rsa-sha2-512,rsa-sha2-256,ssh-ed25519
   ```
   Keep `rsa-sha2-512`, `rsa-sha2-256`, and `ssh-ed25519` in that list while any required client lacks the composite type. Then validate and reload with `sudo sshd -t && sudo systemctl reload ssh`.
   Update `known_hosts` on every client before retiring the Ed25519 key or algorithm.
3. If any required peer lacks ML-DSA host-key support, generate an RSA-3072 host key on a path that is not the live RSA host key:
   ```bash
   sudo ssh-keygen -t rsa -b 3072 -f /etc/ssh/ssh_host_rsa3072_key -N "" -C "sediment-host"
   ```
   Do not overwrite `/etc/ssh/ssh_host_rsa_key` or other live keys. Save `/etc/ssh/sshd_config.d/99-sediment-rsa3072-hostkey.conf` with the existing Ed25519 key.
   ```text
   HostKey /etc/ssh/ssh_host_rsa3072_key
   HostKey /etc/ssh/ssh_host_ed25519_key
   HostKeyAlgorithms rsa-sha2-512,rsa-sha2-256,ssh-ed25519
   ```
   Then validate and reload with `sudo sshd -t && sudo systemctl reload ssh`.
   Publish `ssh-keygen -lf /etc/ssh/ssh_host_rsa3072_key.pub`. Before retiring old algorithms or keys, update each client’s `known_hosts`. For in-place rotation, notify clients first. Remove the old entry, verify the replacement fingerprint on reconnect, and retain another trusted key throughout.
4. Generate the operator user key the same way. If peers support ML-DSA, on the operator machine run:
   ```bash
   ssh-keygen -t mldsa44-ed25519 -f ~/.ssh/id_sediment_mldsa -N "" -C "sediment-operator"
   ```
   If peers lack that support, use the stopgap:
   ```bash
   ssh-keygen -t rsa -b 3072 -f ~/.ssh/id_sediment_rsa3072 -N "" -C "sediment-operator"
   ```
   Install the matching public key in the instance account's `authorized_keys`. If the host runs OpenSSH 10.4 or later and accepts the composite type, include `ssh-mldsa44-ed25519@openssh.com` in `PubkeyAcceptedAlgorithms` on the host (and keep RSA algorithms while any operator client still uses the stopgap).
5. Apply the same key selection to [private mirrors](../capture/managed-capture.md#configure-repository-mirrors). Give the server account the private key. Register only the public key with read-only access on the forge.

## Install Sediment
1. [Verify a release](security.md#verify-a-release). As the operator, substitute its version and check the result.
   ```bash
   SEDIMENT_VERSION=0.8.0
   SEDIMENT_INSTALLER="$(mktemp)" &&
     curl -fsSL https://sediment.so/install.sh -o "$SEDIMENT_INSTALLER" &&
     UV_NO_BUILD=1 UV_TOOL_BIN_DIR="$HOME/.local/bin" \
       sh "$SEDIMENT_INSTALLER" --method uv --version "$SEDIMENT_VERSION" &&
     rm "$SEDIMENT_INSTALLER" &&
     export PATH="$HOME/.local/bin:$PATH" &&
     sediment --version
   ```
`UV_NO_BUILD=1` requires wheels. For matching agent instructions, run `sediment guide`.

## Configure PostgreSQL and Traefik
1. Substitute your hostname, certificate email, and organization. Use an unused deployment directory.
   ```bash
   umask 077
   if mkdir -m 700 "$HOME/sediment-deploy" && cd "$HOME/sediment-deploy"; then
   POSTGRES_PASSWORD="$(openssl rand -hex 32)"
   MIGRATOR_PASSWORD="$(openssl rand -hex 32)"
   RUNTIME_PASSWORD="$(openssl rand -hex 32)"
   cat > database-roles.env <<EOF_ROLES
   SEDIMENT_MIGRATOR_PASSWORD=$MIGRATOR_PASSWORD
   SEDIMENT_RUNTIME_PASSWORD=$RUNTIME_PASSWORD
   SEDIMENT_OPERATOR_PASSWORD=$(openssl rand -hex 32)
   EOF_ROLES
   cat > .env <<EOF_ENV
   POSTGRES_PASSWORD=$POSTGRES_PASSWORD
   SEDIMENT_DOMAIN=sediment.example.com
   SEDIMENT_ACME_EMAIL=operator@example.com
   EOF_ENV
   cat > server.env <<EOF_SERVER
   SEDIMENT_ORG_ID=acme
   SEDIMENT_MIGRATOR_DATABASE_URL=postgresql+psycopg://sediment_migrator:$MIGRATOR_PASSWORD@127.0.0.1:5432/sediment
   SEDIMENT_DATABASE_URL=postgresql+psycopg://sediment_runtime:$RUNTIME_PASSWORD@127.0.0.1:5432/sediment
   SEDIMENT_ALLOWED_CLONE_HOSTS=["github.com"]
   SEDIMENT_DEV_MODE=false
   EOF_SERVER
   unset POSTGRES_PASSWORD MIGRATOR_PASSWORD RUNTIME_PASSWORD
   sudo install -d -m 700 -o root -g root certificates
   fi
   ```
   Never source or share `.env` (superuser), `database-roles.env` (role passwords), `server.env`, or `certificates/`.
   For a self-hosted GitHub forge, add `SEDIMENT_GITHUB_HOST` to this `server.env`. Use the forge's DNS hostname, with no scheme or port. The service unit in [Run Sediment as a service](#run-sediment-as-a-service) loads this file into the API process. The default is `github.com`. If you change the variable on a running service, restart the service before the API accepts webhooks. Match each checkout's `sediment.repositoryHost`. GitHub webhook routes store this hostname on Facts. They don't read it from the payload URL. `SEDIMENT_ALLOWED_CLONE_HOSTS` lists mirror fetch hosts.
2. Save the following as `compose.yaml` in `~/sediment-deploy`:
   ```yaml
   name: sediment-deployment
   services:
     postgres:
       image: postgres:17.11-trixie
       restart: unless-stopped
       environment:
         POSTGRES_DB: sediment
         POSTGRES_USER: sediment
         POSTGRES_PASSWORD: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD in .env}"
         POSTGRES_INITDB_ARGS: --auth-host=scram-sha-256 --auth-local=scram-sha-256
       ports: ["127.0.0.1:5432:5432"]
       volumes: ["postgres-data:/var/lib/postgresql/data"]
       mem_limit: 1g
       pids_limit: 256
       logging:
         driver: json-file
         options: {max-size: 10m, max-file: "3"}
       healthcheck:
         test: [CMD-SHELL, pg_isready -h 127.0.0.1 -U sediment -d sediment]
         interval: 5s
         timeout: 5s
         retries: 12
     proxy:
       # Same Traefik tag and digest as docker/proxy/Dockerfile (Go ≥1.24).
       image: traefik:v3.7.16@sha256:1336e85aaed293bd63d005086e0dd013b04078b26aaeb1c18b26a2f928af7e65
       restart: unless-stopped
       network_mode: host
       read_only: true
       cap_drop: [ALL]
       cap_add: [NET_BIND_SERVICE]
       security_opt: [no-new-privileges:true]
       mem_limit: 256m
       pids_limit: 64
       environment:
         SEDIMENT_DOMAIN: "${SEDIMENT_DOMAIN:?Set SEDIMENT_DOMAIN in .env}"
         TRAEFIK_GLOBAL_CHECKNEWVERSION: "false"
         TRAEFIK_GLOBAL_SENDANONYMOUSUSAGE: "false"
         TRAEFIK_ENTRYPOINTS_WEB_ADDRESS: :80
         TRAEFIK_ENTRYPOINTS_WEB_HTTP_REDIRECTIONS_ENTRYPOINT_TO: websecure
         TRAEFIK_ENTRYPOINTS_WEB_HTTP_REDIRECTIONS_ENTRYPOINT_SCHEME: https
         TRAEFIK_ENTRYPOINTS_WEBSECURE_ADDRESS: :443
         TRAEFIK_PROVIDERS_FILE_FILENAME: /etc/traefik/routes.yml
         TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_EMAIL: "${SEDIMENT_ACME_EMAIL:?Set SEDIMENT_ACME_EMAIL in .env}"
         TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_STORAGE: /certificates/acme.json
         TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_HTTPCHALLENGE_ENTRYPOINT: web
         # P-384 stopgap leaf keys. ML-DSA waits on public CA support.
         TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_KEYTYPE: EC384
       volumes:
         - ./routes.yml:/etc/traefik/routes.yml:ro
         - ./certificates:/certificates
       logging:
         driver: json-file
         options: {max-size: 10m, max-file: "3"}
   volumes:
     postgres-data:
   ```
3. Save the following as `routes.yml` beside `compose.yaml`:
   ```yaml
   http:
     routers:
       sediment:
         rule: 'Host(`{{ env "SEDIMENT_DOMAIN" }}`)'
         entryPoints: [websecure]
         middlewares: [request-limit]
         service: sediment
         tls:
           certResolver: letsencrypt
     middlewares:
       request-limit:
         rateLimit:
           average: 100
           burst: 200
     services:
       sediment:
         loadBalancer:
           servers:
             - url: http://127.0.0.1:8000
   # TLS 1.3 floor. Omitting curvePreferences on default keeps Go's hybrid
   # X25519MLKEM768 preference with classical fallback. See
   # [Inbound Traefik TLS](security.md#inbound-traefik-tls).
   tls:
     options:
       default:
         minVersion: VersionTLS13
       hybrid:
         minVersion: VersionTLS13
         curvePreferences:
           - X25519MLKEM768
       compat:
         minVersion: VersionTLS13
   ```
4. Make the routing file readable by the proxy, and then start the database:
   ```bash
   chmod 644 routes.yml
   docker compose pull
   docker compose up -d --wait postgres
   ```
   PostgreSQL reports `healthy`. If it doesn't, inspect `docker compose logs --tail 100 postgres` before you continue.
5. Create Sediment's database roles with the PostgreSQL superuser. Its credential reaches only this command, never the server:
   ```bash
   (
     set -a; . ./database-roles.env; set +a
     POSTGRES_PASSWORD="$(sed -n 's/^POSTGRES_PASSWORD=//p' .env)"
     export SEDIMENT_BOOTSTRAP_DATABASE_URL="postgresql+psycopg://sediment:$POSTGRES_PASSWORD@127.0.0.1:5432/sediment"
     sediment db provision
   )
   ```
   The command prints `database roles provisioned and schema upgraded`.

Traefik runs as root on the host network with bind capability only. Keep credentials and the Docker socket out of the proxy. Track upstream image fixes separately.

## Run Sediment as a service
1. Create the systemd user directory: `mkdir -p ~/.config/systemd/user`.
2. Save the following unit as `~/.config/systemd/user/sediment.service`:
   ```ini
   [Unit]
   Description=Sediment API

   [Service]
   ExecStart=%h/.local/bin/sediment server --host 127.0.0.1 --port 8000
   EnvironmentFile=%h/sediment-deploy/server.env
   Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
   Restart=on-failure
   RestartSec=5
   TimeoutStopSec=120
   UMask=0077
   NoNewPrivileges=yes
   MemoryMax=2G
   TasksMax=256

   [Install]
   WantedBy=default.target
   ```
3. Enable startup at boot and after logout, and then start Sediment:
   ```bash
   sudo loginctl enable-linger "$USER"
   systemctl --user daemon-reload
   systemctl --user enable --now sediment.service
   systemctl --user status sediment.service
   curl -fsS http://127.0.0.1:8000/health
   ```
   The health response shows `"status":"ok"` and the version that you selected. If startup fails, inspect `journalctl --user -u sediment.service -n 100 --no-pager`.

Startup migrates as `sediment_migrator`. Only the runtime role serves requests. Protect `~/.sediment/server/server.env` and `~/.sediment/server/mirror`.

## Enable and verify HTTPS
- From `~/sediment-deploy`, start Traefik and check the public endpoint:
  ```bash
  docker compose up -d proxy
  docker compose logs --tail 100 proxy
  curl -fsS https://sediment.example.com/health
  ```
  The health response matches the local check. Don't bypass certificate verification.

If Traefik fails to obtain its `EC384` certificate, check DNS, ports 80 and 443, and proxy logs. After fixing DNS, run `docker compose restart proxy` and retry. See [ACME leaf certificates](security.md#acme-leaf-certificates).

The [TLS options](security.md#inbound-traefik-tls) require TLS 1.3. Before enforcing `hybrid` on each router, test agents, browsers, and inspection appliances. On handshake failure, restore `compat` and restart the proxy.

Each client address shares a limit of 100 requests per second with bursts of 200.

## Set up an operator shell
1. For direct database access as `sediment_operator`, match `SEDIMENT_ORG_ID` to `~/sediment-deploy/server.env`.
   ```bash
   export SEDIMENT_ORG_ID=acme
   export SEDIMENT_MIRROR_PATH="$HOME/.sediment/server/mirror"
   OPERATOR_PASSWORD="$(sed -n 's/^SEDIMENT_OPERATOR_PASSWORD=//p' ~/sediment-deploy/database-roles.env)"
   export SEDIMENT_DATABASE_URL="postgresql+psycopg://sediment_operator:$OPERATOR_PASSWORD@127.0.0.1:5432/sediment"
   unset OPERATOR_PASSWORD
   ```
2. Run `sediment db status`. Expect `at_head`.
3. Sign in to the API with the operator token:
   ```bash
   sediment login http://127.0.0.1:8000
   sediment facts
   ```
   On loopback, `sediment login` reads the operator token from `~/.sediment/server/server.env`. `sediment facts` prints zero counts until the first capture arrives.

## Manage the services
| Task | Command |
| --- | --- |
| Stop the API | `systemctl --user stop sediment.service` |
| Start the API | `systemctl --user start sediment.service` |
| Restart the API | `systemctl --user restart sediment.service` |
| Inspect the API log | `journalctl --user -u sediment.service -n 100 --no-pager` |
| Stop the database and proxy | `docker compose stop`, from `~/sediment-deploy` |
| Start the database and proxy | `docker compose up -d`, from `~/sediment-deploy` |

Stop the API before you stop the database.

**Warning:** `docker compose down --volumes` permanently deletes the database.

For [upgrades](maintain.md#upgrade-sediment), rerun the installer with the target version. Follow upstream release notes for Traefik and PostgreSQL. Never change the PostgreSQL major version on an existing volume.

## Next steps
1. [Enroll your team](run-pilot.md) with `https://sediment.example.com` as the endpoint.
2. A single instance is a single point of failure. Before you rely on the data, set up [backups](maintain.md#back-up-and-restore) of the `postgres-data` volume, `~/sediment-deploy`, and `~/.sediment/server`.
