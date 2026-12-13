# Secure a deployment

Use this page to decide what Sediment may capture, to keep its data and
credentials private, and to verify a release before you install it.

## Review what Sediment stores

Facts can contain model inputs and outputs, patch arguments, applied edit
text, observed file content, and `SessionCommitObservation` records (repository
slugs, commit SHAs, and Session IDs). Mirrors contain pushed Git history.
Before you enroll your team, agree which capture paths to enable.
[Privacy boundaries](../explanation/how-capture-works.md#privacy-boundaries-and-ceilings)
lists the fields that each path sends.

Basic redaction replaces common credential shapes before Sediment stores a
Fact. It isn't complete secret detection. If a Fact contains a credential,
[quarantine it](maintain.md#quarantine-captured-data) and rotate the
credential.

| Location | Contents |
| --- | --- |
| PostgreSQL | Facts and the quarantine audit log |
| `~/.sediment/server/server.env` | Generated API tokens |
| `database-roles.env` (`~/.sediment/` on your own host, `~/sediment-deploy/` on EC2) and the server's private environment | Database role passwords, and the migrator and runtime URLs |
| `~/.sediment/server/mirror` | Git mirrors |
| Export and staging directories that you choose | Training rows and temporary Derivation data |
| Sender buffer directories, if enabled | Unredacted payloads awaiting delivery |

Facts and mirrors never expire. Backups hold the same content, so encrypt
them and keep the decryption key off the server.

## Separate the credentials

| Credential | Who holds it | What it can do |
| --- | --- | --- |
| Capture token | One developer machine or gateway | Send data. It can't read anything. |
| Operator token | Operators | Read Facts, reports, and captured content |
| Retrieval token | One agent environment | Read content from specific Sessions. See [Continue a task with captured evidence](resume-with-evidence.md). |
| Webhook secret | GitHub | Sign forge deliveries |
| Database administrator | The one-time provisioning shell, or your database administrator | Create and change Sediment's roles. The server never receives it. |
| Migrator password | `sediment server` at start, and `sediment db upgrade` | Change the schema and its grants. The server removes it from its environment before the API and its workers start. |
| Runtime password | The API | Append and read Facts. It can't change or delete a Fact. |
| Operator password | The operator shell | Read Facts and append quarantine records. It can't change or delete a Fact. |

Never give an agent the operator token, `server.env`, or a database
credential. A process under the same operating-system account as those files
can read them.

## Limit network exposure

| Direction | Connection |
| --- | --- |
| Inbound | HTTPS to your proxy, which forwards to the API on `127.0.0.1:8000` |
| API to PostgreSQL | A private connection with the runtime role |
| API to Git hosts | Mirror fetches from the hosts in `SEDIMENT_ALLOWED_CLONE_HOSTS` |
| Gateway to API | Capture requests with a capture token |

### Inbound Traefik TLS

Compose builds
`traefik:v3.7.16@sha256:1336e85aaed293bd63d005086e0dd013b04078b26aaeb1c18b26a2f928af7e65`
(Go ≥1.24). `docker/proxy/routes.yml` and the EC2 Traefik example use the same
digest and ship this `tls.options` block:

| Option | Behavior |
| --- | --- |
| `default` | TLS 1.3. No `curvePreferences`, so Go prefers hybrid `X25519MLKEM768` and still accepts classical curves for older peers. |
| `hybrid` | TLS 1.3 and `curvePreferences: [X25519MLKEM768]` only. Classical-only clients fail the handshake. |
| `compat` | Same floor as `default`. Use it as a break-glass router override if you made hybrid the active option. |

Do not set a classical-only `curvePreferences` list. Traefik warns when a TLS
option lists only classical curves, because those handshakes stay exposed to
harvest-now/decrypt-later recording. See
[TLS Algorithms and Post-Quantum Key Exchange](https://doc.traefik.io/traefik/security/tls-algorithms/).

Capture clients (Claude Code, Codex, Cursor, browser agents) and corporate TLS
inspectors vary in hybrid key-exchange support. Confirm negotiation before you
require `hybrid` on a production hostname. With OpenSSL 3.5 or later:

```bash
openssl s_client -connect sediment.example.com:443 \
  -servername sediment.example.com -groups X25519MLKEM768 </dev/null 2>&1 |
  grep -E 'Negotiated TLS1.3 group|Peer Temp Key|alert'
```

### ACME leaf certificates

Compose and the EC2 Traefik example set
`TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_KEYTYPE` to `EC384` so Let's
Encrypt leaf keys use NIST P-384 instead of Traefik's default `RSA4096`.
`EC384` is a classical stopgap that meets this project's floor (ML-DSA, NIST
P-384, or RSA-3072+). Traefik's allowed ACME key types are `EC256`, `EC384`,
`RSA2048`, `RSA4096`, and `RSA8192` — there is no `RSA3072` value.

Public certificate authorities don't generally issue ML-DSA (or PQ hybrid)
server certificates yet. Keep `EC384` until a trusted CA path for ML-DSA
leaves exists, then switch the Traefik ACME `keyType` (or successor setting)
in Compose and the EC2 example together. Don't hand-roll leaf key generation
outside Traefik's ACME resolver.

Traefik reuses certificates already stored in `acme.json` until renewal. If
you need a leaf with `EC384` before the next renewal, stop the proxy, remove
the stored ACME state (`sediment-certificates` in Compose, or
`certificates/acme.json` on EC2), and start the proxy again so Traefik
requests a new certificate.

`GET /health` and the API schema pages (`/docs`, `/redoc`, and
`/openapi.json`) need no credential and return no captured content. To turn
off the schema pages, set `SEDIMENT_ENABLE_DOCS=false`. Every other route
needs a capture token, an operator token, a retrieval token, or a valid webhook
signature. Keep PostgreSQL off the public network.

Each entry in `SEDIMENT_ALLOWED_CLONE_HOSTS` is a host that Sediment trusts to
fetch from. An explicit entry can permit a private address.

### SSH key exchange

Operator SSH to the deployment host and Git mirror fetches over `ssh://` use
OpenSSH key exchange. Prefer the hybrid algorithm `mlkem768x25519-sha256`
(ML-KEM-768 with X25519):

| OpenSSH version | Hybrid KEX behavior |
| --- | --- |
| 9.9 and later | Advertises `mlkem768x25519-sha256`. |
| 10.0 and later | Prefers `mlkem768x25519-sha256` by default. |
| 9.0 through 9.8 | Offers `sntrup761x25519-sha512` (hybrid) but not `mlkem768x25519-sha256`. |
| Before 9.0 | Classical KEX only. |

Ubuntu 24.04's packaged OpenSSH is below 9.9, so an EC2 host that follows
[Deploy Sediment on EC2](deploy-ec2.md) needs an OpenSSH upgrade before that
host can negotiate `mlkem768x25519-sha256`. Sediment doesn't ship `sshd_config`;
configure the host and operator clients as in
[Configure SSH hybrid key exchange](deploy-ec2.md#configure-ssh-hybrid-key-exchange).

Keep classical algorithms in `KexAlgorithms` while any required peer lacks
hybrid support — forges on older GitHub Enterprise Server, jump hosts, or
operator clients on OpenSSH before 9.9. Drop classical entries only after
every peer you need advertises `mlkem768x25519-sha256`. Never put an algorithm
name that the local OpenSSH build doesn't recognize into `KexAlgorithms`; the
daemon or client refuses to start or connect.

To see the negotiated KEX algorithm for a forge SSH remote:

```bash
ssh -v -T git@github.com 2>&1 | grep 'kex: algorithm:'
```

Identity keys are a separate control under
[SSH identity keys](#ssh-identity-keys).

### SSH identity keys

Host keys, operator user keys, and mirror deploy keys authenticate SSH peers.
If every peer that must accept a key supports ML-DSA identities, prefer an
ML-DSA key. If any required peer lacks that support, generate long-lived keys
as RSA-3072 (`ssh-keygen -t rsa -b 3072`). Do not create long-lived
Ed25519-only host, operator, or deploy keys under this project's policy.

| OpenSSH version | Identity-key behavior |
| --- | --- |
| 10.4 and later | Ships experimental composite `mldsa44-ed25519` (wire name `ssh-mldsa44-ed25519@openssh.com`). Off by default; name it in `HostKeyAlgorithms` and `PubkeyAcceptedAlgorithms`. |
| Before 10.4 | No mainline ML-DSA host or user key type. Use RSA-3072 for long-lived keys you generate. |

The composite type pairs ML-DSA-44 with Ed25519 so both must break. That is
the ML-DSA form mainline OpenSSH ships; it is not an Ed25519-only key. Pure
`ssh-mldsa-44` / `ssh-mldsa-65` / `ssh-mldsa-87` names appear in IETF drafts
and are not in mainline OpenSSH.

Sediment doesn't ship host image tooling or packaged `sshd` config. Apply
key generation and algorithm pins on the deployment host, operator clients,
and forge deploy-key settings. The EC2 procedure is
[Configure SSH identity keys](deploy-ec2.md#configure-ssh-identity-keys).
For mirror remotes, also follow
[Configure repository mirrors](../capture/managed-capture.md#configure-repository-mirrors).

If a forge rejects `mldsa44-ed25519` deploy keys, keep the RSA-3072 stopgap
for that remote until the forge accepts an ML-DSA (or OpenSSH composite)
type. Existing Ed25519 keys may remain until you rotate them.

Sediment sends no analytics, crash reports, or update checks. Your model
endpoint, not Sediment, decides where inference content goes. To keep all
content inside your network, run the gateway, model endpoint, and Git remotes
there too.

Run one API process. It serves two concurrent report or evidence reads with a
30-second deadline, and runs two mirror workers with a 120-second deadline and
up to 16 queued jobs. A third concurrent read returns 503.

## Verify a release

Each [GitHub release](https://github.com/sediment-ai/sediment/releases)
publishes checksums, a Sigstore signature bundle for those checksums, software
bills of materials (SBOMs), vulnerability scan results, and a support end date.
To check a release before you install it:

1. Download the release assets into a private directory.
2. Verify `SHA256SUMS` with cosign and the matching
   `SHA256SUMS.sigstore.json` bundle. Cosign must report that the signing
   certificate names this repository's `release.yaml` workflow and the
   GitHub Actions OIDC issuer:

   ```bash
   cosign verify-blob SHA256SUMS \
     --bundle SHA256SUMS.sigstore.json \
     --certificate-identity-regexp \
       '^https://github.com/sediment-ai/sediment/\.github/workflows/release\.yaml@refs/tags/' \
     --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```

3. Verify the other assets against `SHA256SUMS` (`sha256sum -c SHA256SUMS`).
4. Check that `security-support.json` names the expected Git revision and a
   support period that hasn't ended.
5. Match the wheel hashes in the client inventory to the packages that you
   install.
6. Read each `.gate.json` result. A disposition applies only to the exact
   package, version, and architecture that it names.
7. Record the installed version (`sediment --version`) and the support end
   date. Upgrade before that date.

The release workflow signs `SHA256SUMS` with [Sigstore](https://www.sigstore.dev/)
keyless cosign (GitHub Actions OIDC → Fulcio). Fulcio's ephemeral leaf keys are
classical ECDSA. That path is a classical publisher-authentication stopgap, not
ML-DSA. When Fulcio and cosign accept ML-DSA — or when maintainers publish an
RSA-3072 or P-384 long-lived signing key that cosign can use — replace this
keyless path and update the operator verify steps above. Do not add a
hand-rolled signer.

Release scans cover Sediment's packages and images. They don't cover your
operating system, PostgreSQL, reverse proxy, Traefik, or gateway. Keep those
patched through their own channels.

The supplied API and PostgreSQL images build on Debian 13 (Trixie) bases and
link OpenSSL `3.5.10-1~deb13u1` (`libssl3t64`). That floor includes the TLS 1.3
hybrid key-exchange group `X25519MLKEM768`. Python `ssl`, httpx, libpq, and
OpenSSL-backed Git in those images inherit that library. Traefik inbound
`curvePreferences` and client engine floors stay outside this image change.

The API and PostgreSQL images install PCRE2 `10.46-1~deb13u3` from Debian 13.

Maintainers follow
[Security verification and release policy](../../CONTRIBUTING.md#security-verification-and-release-policy).
