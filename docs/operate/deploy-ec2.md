# Deploy Sediment on EC2

Use this page to run Sediment for a team on one Amazon Elastic Compute Cloud
(EC2) instance with one public hostname. The Sediment API runs under systemd
from the published package. Docker Compose runs PostgreSQL and the Traefik
proxy, which serves HTTPS. You don't need a Sediment checkout or an image
build.

If you already run PostgreSQL and HTTPS, follow
[Deploy Sediment on your own host](deploy.md) instead.

## Prepare the instance

1. Launch an Ubuntu 24.04 instance on 64-bit Intel, AMD, or Arm hardware. Give
   it at least 4 virtual CPUs (vCPUs), 8 GB of memory, and encrypted persistent
   storage for the database, credentials, mirrors, and backups.
2. Sign in over SSH as a dedicated non-root operator account that has `sudo`
   access. Run the remaining commands on this page from that session.
3. Install `curl`, OpenSSL, and Docker Engine with its Compose plugin. For
   Docker, follow [Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/).
4. To run Docker as a non-root user, follow
   [Linux post-installation steps for Docker Engine](https://docs.docker.com/engine/install/linux-postinstall/),
   and then sign in again. Docker access gives this account root-level control
   of the host.
5. Run `docker info` and `docker compose version` without `sudo`. Both commands
   succeed.
6. Associate an [Elastic IP address](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/elastic-ip-addresses-eip.html)
   with the instance.
7. Point your hostname's DNS A record at the Elastic IP address. If you also
   publish an AAAA record, make the host reachable over IPv6.
8. Configure the instance security group and the host firewall:
   - Allow inbound TCP ports 80 and 443. Certificate renewal requires inbound
     port 80 and outbound access to the certificate authority.
   - Restrict SSH to the operator's IP address.
   - Keep ports 5432 and 8000 private.

## Configure SSH hybrid key exchange

When you open operator SSH into this host, or when the API fetches a mirror
over `ssh://`, OpenSSH negotiates a key-exchange (KEX) algorithm before it
encrypts the session. Prefer the hybrid `mlkem768x25519-sha256` algorithm
(ML-KEM-768 combined with X25519) so a recorded session resists
harvest-now/decrypt-later attacks. Identity keys (host, operator, and mirror
deploy keys) are a separate control; configure them under
[Configure SSH identity keys](#configure-ssh-identity-keys).

OpenSSH advertises `mlkem768x25519-sha256` from version 9.9 and prefers it by
default from version 10.0. Ubuntu 24.04's packaged OpenSSH is older than 9.9
and doesn't offer that algorithm until you upgrade the OpenSSH packages, or
move to a release that ships OpenSSH 9.9 or later. Sediment doesn't ship host
`sshd` config; apply the following on the instance and on each operator
client.

1. Check the OpenSSH version on the instance and on your operator machine:

   ```bash
   ssh -V
   ```

   The output must show OpenSSH_9.9 or later before you pin
   `mlkem768x25519-sha256`. If either side is older, upgrade OpenSSH first,
   or keep classical KEX until both sides meet the floor.

2. Prefer hybrid KEX on the host. As root, write
   `/etc/ssh/sshd_config.d/99-sediment-hybrid-kex.conf`:

   ```text
   # Prefer hybrid ML-KEM; keep classical algorithms for peers that lack it.
   KexAlgorithms mlkem768x25519-sha256,sntrup761x25519-sha512,curve25519-sha256,curve25519-sha256@libssh.org,ecdh-sha2-nistp256,ecdh-sha2-nistp384,ecdh-sha2-nistp521,diffie-hellman-group-exchange-sha256,diffie-hellman-group16-sha512,diffie-hellman-group18-sha512,diffie-hellman-group14-sha256
   ```

   Then validate and reload:

   ```bash
   sudo sshd -t && sudo systemctl reload ssh
   ```

   List only algorithm names that this `sshd` recognizes. An unknown name in
   `KexAlgorithms` makes `sshd` refuse to start.

3. Mirror the preference on the operator client in `~/.ssh/config` for the
   instance host (and for any forge host that you reach over SSH for mirrors):

   ```text
   Host sediment-ec2
     HostName <elastic-ip-or-hostname>
     User <operator>
     KexAlgorithms mlkem768x25519-sha256,sntrup761x25519-sha512,curve25519-sha256,curve25519-sha256@libssh.org,ecdh-sha2-nistp256,ecdh-sha2-nistp384,ecdh-sha2-nistp521,diffie-hellman-group-exchange-sha256,diffie-hellman-group16-sha512,diffie-hellman-group18-sha512,diffie-hellman-group14-sha256
   ```

4. Confirm negotiation:

   ```bash
   ssh -v sediment-ec2 exit 2>&1 | grep 'kex: algorithm:'
   ```

   A successful hybrid session prints `kex: algorithm: mlkem768x25519-sha256`.

If a peer (forge, jump host, older operator client, or GitHub Enterprise
Server before the hybrid-capable release) omits
`mlkem768x25519-sha256`, OpenSSH falls back to the next shared algorithm in
the list. Keep at least one classical algorithm in that list until every peer
you need offers hybrid KEX. To require hybrid only after those peers upgrade,
shorten `KexAlgorithms` to `mlkem768x25519-sha256` alone, then re-check every
operator client and every SSH mirror remote before you keep the setting.

Details and mirror-credential notes:
[SSH key exchange](security.md#ssh-key-exchange).

## Configure SSH identity keys

KEX protects the session secret. Host keys, operator user keys, and mirror
deploy keys authenticate the peers. If every peer that must accept a key
supports ML-DSA identities, prefer an ML-DSA key. If any required peer lacks
that support, generate long-lived keys as RSA-3072. Do not create long-lived
Ed25519-only host, operator, or deploy keys under this project's policy.

OpenSSH 10.4 and later ship one experimental ML-DSA identity type:
`mldsa44-ed25519` (wire name `ssh-mldsa44-ed25519@openssh.com`). That type is a
composite of ML-DSA-44 and Ed25519; an attacker must break both. Pure
`ssh-mldsa-*` types from IETF drafts are not in mainline OpenSSH. The type is
off by default — you must name it in `HostKeyAlgorithms` and
`PubkeyAcceptedAlgorithms`. Sediment doesn't ship host image tooling or
`sshd` config; run the following on the instance and on each operator client.

1. Check OpenSSH on the instance, on every operator client, and on every forge
   that must accept a deploy key:

   ```bash
   ssh -V
   ssh -Q HostKeyAlgorithms | grep mldsa
   ```

   If every required peer reports OpenSSH_10.4 or later and lists
   `ssh-mldsa44-ed25519@openssh.com`, use `mldsa44-ed25519`. If any required
   peer is older, or a forge rejects that key type, use the RSA-3072 stopgap
   in the following steps instead.

2. If every required peer supports ML-DSA host keys, generate a composite
   host key on a path that is not a live host-key file. As root:

   ```bash
   sudo ssh-keygen -t mldsa44-ed25519 -f /etc/ssh/ssh_host_mldsa44_ed25519_key -N "" -C "sediment-host"
   ```

   Write `/etc/ssh/sshd_config.d/99-sediment-mldsa-hostkey.conf`. List every
   host key that must stay reachable — any `HostKey` directive disables the
   packaged defaults, so name the composite key and the live keys clients
   still trust (typically the packaged Ed25519 key):

   ```text
   HostKey /etc/ssh/ssh_host_mldsa44_ed25519_key
   HostKey /etc/ssh/ssh_host_ed25519_key
   HostKeyAlgorithms ssh-mldsa44-ed25519@openssh.com,rsa-sha2-512,rsa-sha2-256,ssh-ed25519
   ```

   Keep `rsa-sha2-512`, `rsa-sha2-256`, and `ssh-ed25519` in that list while
   any required client lacks the composite type. Then validate and reload:

   ```bash
   sudo sshd -t && sudo systemctl reload ssh
   ```

   After the first connection that presents the composite host key, each
   operator client updates `known_hosts` for this host. Do not remove the
   live Ed25519 `HostKey` line or drop `ssh-ed25519` from
   `HostKeyAlgorithms` until every client trusts the composite key.

3. If any required peer lacks ML-DSA host-key support, generate an RSA-3072
   host key on a path that is not the live RSA host key:

   ```bash
   sudo ssh-keygen -t rsa -b 3072 -f /etc/ssh/ssh_host_rsa3072_key -N "" -C "sediment-host"
   ```

   Do not overwrite `/etc/ssh/ssh_host_rsa_key` (or any other live host-key
   path). A silent replace breaks every client's `known_hosts` entry for
   that key. Write `/etc/ssh/sshd_config.d/99-sediment-rsa3072-hostkey.conf`
   and keep the packaged Ed25519 host key available during the transition:

   ```text
   HostKey /etc/ssh/ssh_host_rsa3072_key
   HostKey /etc/ssh/ssh_host_ed25519_key
   HostKeyAlgorithms rsa-sha2-512,rsa-sha2-256,ssh-ed25519
   ```

   Then validate and reload:

   ```bash
   sudo sshd -t && sudo systemctl reload ssh
   ```

   Before any client prefers the RSA-3072 host key, publish its fingerprint
   (`ssh-keygen -lf /etc/ssh/ssh_host_rsa3072_key.pub`) and have each
   operator update `known_hosts`. Only after every client trusts that key
   may you drop `ssh-ed25519` from `HostKeyAlgorithms` and remove unused
   `HostKey` lines. If you must replace a live RSA host key in place,
   warn every client first, remove the old `known_hosts` entry, verify the
   new fingerprint on reconnect, and keep an Ed25519 (or other) host key
   offered until that rotation finishes.

4. Generate the operator user key the same way. If peers support ML-DSA, on
   the operator machine run:

   ```bash
   ssh-keygen -t mldsa44-ed25519 -f ~/.ssh/id_sediment_mldsa -N "" -C "sediment-operator"
   ```

   If peers lack that support, use the stopgap:

   ```bash
   ssh-keygen -t rsa -b 3072 -f ~/.ssh/id_sediment_rsa3072 -N "" -C "sediment-operator"
   ```

   Install the matching public key in the instance account's
   `authorized_keys`. If the host runs OpenSSH 10.4 or later and accepts the
   composite type, include `ssh-mldsa44-ed25519@openssh.com` in
   `PubkeyAcceptedAlgorithms` on the host (and keep RSA algorithms while any
   operator client still uses the stopgap).

5. If the forge and the server OpenSSH both accept
   `ssh-mldsa44-ed25519@openssh.com`, create the mirror deploy key as
   `mldsa44-ed25519`. Otherwise create it as RSA-3072. Do not create an
   Ed25519-only deploy key. Install the private key for the server account
   that runs mirror fetches, and register the public key as a read-only
   deploy key on the forge. Details:
   [SSH identity keys](security.md#ssh-identity-keys) and
   [Configure repository mirrors](../capture/managed-capture.md#configure-repository-mirrors).

Existing Ed25519 host or user keys may remain until you rotate them. The
policy applies to long-lived keys you generate under this guidance.

## Install Sediment

1. Select a [published release](https://github.com/sediment-ai/sediment/releases).
   Optional: check it with [Verify a release](security.md#verify-a-release).
2. As the operator account, run the installer. This example installs version
   0.7.1:

   ```bash
   SEDIMENT_VERSION=0.7.1
   SEDIMENT_INSTALLER="$(mktemp)" &&
     curl -fsSL https://sediment.so/install.sh -o "$SEDIMENT_INSTALLER" &&
     UV_NO_BUILD=1 UV_TOOL_BIN_DIR="$HOME/.local/bin" \
       sh "$SEDIMENT_INSTALLER" --method uv --version "$SEDIMENT_VERSION" &&
     rm "$SEDIMENT_INSTALLER" &&
     export PATH="$HOME/.local/bin:$PATH" &&
     sediment --version
   ```

   The output shows the version that you selected.

The installer also installs Python 3.12 and the host libraries.
`UV_NO_BUILD=1` makes the installation fail instead of building a missing wheel
from source.

If a coding agent helps you operate this deployment, give it the output of
`sediment guide` for guidance that matches the installed release.

## Configure PostgreSQL and Traefik

1. Create a private deployment directory and its environment files. Before you
   run the following commands, replace the example hostname, certificate contact
   email, and organization. The commands stop if the directory already exists.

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

   Keep `.env`, `database-roles.env`, `server.env`, and `certificates/`
   private. Don't source these files in your shell or share them with
   developers. `.env` holds the PostgreSQL superuser password;
   `database-roles.env` holds the passwords of Sediment's three database
   roles.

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

   PostgreSQL reports `healthy`. If it doesn't, inspect
   `docker compose logs --tail 100 postgres` before you continue.

5. Create Sediment's database roles with the PostgreSQL superuser. Its
   credential reaches only this command, never the server:

   ```bash
   (
     set -a; . ./database-roles.env; set +a
     POSTGRES_PASSWORD="$(sed -n 's/^POSTGRES_PASSWORD=//p' .env)"
     export SEDIMENT_BOOTSTRAP_DATABASE_URL="postgresql+psycopg://sediment:$POSTGRES_PASSWORD@127.0.0.1:5432/sediment"
     sediment db provision
   )
   ```

   The command prints `database roles provisioned and schema upgraded`.

Host networking lets Traefik reach the API on loopback. The Traefik container
runs as root with only the capability to bind ports 80 and 443. It gets no
Docker socket, database password, or Sediment credential. Sediment's release
scans don't cover the upstream PostgreSQL and Traefik images, so track their
releases yourself.

## Run Sediment as a service

1. Create the systemd user directory:
   `mkdir -p ~/.config/systemd/user`.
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

   The health response shows `"status":"ok"` and the version that you
   selected. If startup fails, inspect
   `journalctl --user -u sediment.service -n 100 --no-pager`.

On each start, Sediment migrates the database as `sediment_migrator` and
applies its grants. The API runs with the runtime role only. Sediment writes
its generated API tokens to `~/.sediment/server/server.env`, and its Git
mirrors to `~/.sediment/server/mirror`.

## Enable and verify HTTPS

- From `~/sediment-deploy`, start Traefik and check the public endpoint:

  ```bash
  docker compose up -d proxy
  docker compose logs --tail 100 proxy
  curl -fsS https://sediment.example.com/health
  ```

  The health response matches the local check. Don't bypass certificate
  verification.

Traefik obtains and renews the certificate and redirects HTTP to HTTPS. The
Let's Encrypt leaf private key uses Traefik ACME `keyType` `EC384` (NIST
P-384), the classical stopgap until public CAs issue ML-DSA leaves. See
[ACME leaf certificates](security.md#acme-leaf-certificates). If certificate
issuance fails, check public DNS, ports 80 and 443, and the proxy log. After
you correct DNS, run `docker compose restart proxy` and repeat the public
health check.

The shipped `tls.options.default` requires TLS 1.3 and leaves Traefik's Go
curve defaults in place, so clients that offer `X25519MLKEM768` negotiate the
hybrid key exchange and classical-only clients still connect. To require the
hybrid key exchange, set each router's `tls.options` to `hybrid`, then check
capture agents, browsers, and any TLS inspection appliance before you keep
that setting. If a peer fails the handshake, point the router at `compat` (or
remove the `hybrid` override) and restart the proxy. Details:
[Inbound Traefik TLS](security.md#inbound-traefik-tls).

The request limit applies to each client address: an average of 100 requests
per second, with bursts of 200. Clients behind one outbound address share that
limit.

## Set up an operator shell

Reports, Derivations, exports, and quarantine commands read PostgreSQL
directly through the `sediment_operator` role.

1. In your SSH session, set the following variables. Set `SEDIMENT_ORG_ID` to
   the value in `~/sediment-deploy/server.env`:

   ```bash
   export SEDIMENT_ORG_ID=acme
   export SEDIMENT_MIRROR_PATH="$HOME/.sediment/server/mirror"
   OPERATOR_PASSWORD="$(sed -n 's/^SEDIMENT_OPERATOR_PASSWORD=//p' ~/sediment-deploy/database-roles.env)"
   export SEDIMENT_DATABASE_URL="postgresql+psycopg://sediment_operator:$OPERATOR_PASSWORD@127.0.0.1:5432/sediment"
   unset OPERATOR_PASSWORD
   ```

2. Check the schema:

   ```bash
   sediment db status
   ```

   The output shows `at_head`.

3. Sign in to the API with the operator token:

   ```bash
   sediment login http://127.0.0.1:8000
   sediment facts
   ```

   On loopback, `sediment login` reads the operator token from
   `~/.sediment/server/server.env`. `sediment facts` prints zero counts until
   the first capture arrives.

## Manage the services

Where another page tells you to stop, start, restart, or inspect Sediment, use
these commands:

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

To upgrade Sediment, follow
[Maintain a deployment](maintain.md#upgrade-sediment), and rerun the installer
command from [Install Sediment](#install-sediment) with the target version. To
upgrade PostgreSQL or Traefik, follow its own release notes. Don't change the
PostgreSQL major version on an existing volume.

## Next steps

1. [Enroll your team](run-pilot.md) with `https://sediment.example.com` as the
   endpoint.
2. A single instance is a single point of failure. Before you rely on the
   data, set up [backups](maintain.md#back-up-and-restore) of the
   `postgres-data` volume, `~/sediment-deploy`, and `~/.sediment/server`.
