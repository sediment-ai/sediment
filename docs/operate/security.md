# Secure a deployment
## Review what Sediment stores
Facts can contain model inputs and outputs, patch arguments, applied edit text, observed file content, and `SessionCommitObservation` records (repository identities, names, commit SHAs, and Session IDs). Mirrors contain pushed Git history. Before you enroll your team, agree which capture paths to enable. [Privacy boundaries](../explanation/how-capture-works.md#privacy-boundaries-and-ceilings) lists the fields that each path sends.

Basic redaction replaces common credential shapes before Sediment stores a Fact. It isn't complete secret detection. If a Fact contains a credential, [quarantine it](maintain.md#quarantine-captured-data) and rotate the credential.

| Location | Contents |
| --- | --- |
| PostgreSQL | Facts and the quarantine audit log |
| `~/.sediment/server/server.env` | Generated API tokens |
| `database-roles.env` (`~/.sediment/` on your own host, `~/sediment-deploy/` on EC2) and the server's private environment | Database role passwords, and the migrator and runtime URLs |
| `~/.sediment/server/mirror` | Git mirrors |
| Export and staging directories that you choose | Training rows and temporary Derivation data |
| Sender buffer directories, if enabled | Unredacted payloads awaiting delivery |

Facts and mirrors never expire. Backups hold the same content, so encrypt them and keep the decryption key off the server.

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

Never give an agent the operator token, `server.env`, or a database credential. A process under the same operating-system account as those files can read them.

## Limit network exposure
| Direction | Connection |
| --- | --- |
| Inbound | HTTPS to your proxy, which forwards to the API on `127.0.0.1:8000` |
| API to PostgreSQL | A private connection with the runtime role |
| API to Git hosts | Mirror fetches from the hosts in `SEDIMENT_ALLOWED_CLONE_HOSTS` |
| Gateway to API | Capture requests with a capture token |

- `GET /health` and the API schema pages (`/docs`, `/redoc`, and `/openapi.json`) need no credential and return no captured content. To turn off the schema pages, set `SEDIMENT_ENABLE_DOCS=false`. Every other route needs a capture token, an operator token, a retrieval token, or a valid webhook signature. Keep PostgreSQL off the public network.
- Each entry in `SEDIMENT_ALLOWED_CLONE_HOSTS` is a host that Sediment trusts to fetch from. An explicit entry can permit a private address.
- GitHub webhook Facts use `SEDIMENT_GITHUB_HOST`. The default is `github.com`. The API reads the variable when the process starts. For a self-hosted GitHub forge, set it to each checkout's `sediment.repositoryHost`. Restart the API before it accepts webhooks. The procedure is [Configure push and CI capture](../capture/managed-capture.md#configure-push-and-ci-capture).
- Sediment sends no analytics, crash reports, or update checks. Your model endpoint, not Sediment, decides where inference content goes. To keep all content inside your network, run the gateway, model endpoint, and Git remotes there too.

### Inbound Traefik TLS
Use the same `tls.options` in `docker/proxy/routes.yml` and [EC2](deploy-ec2.md#enable-and-verify-https).

| Option | Behavior |
| --- | --- |
| `default` | TLS 1.3. No `curvePreferences`, so Go prefers hybrid `X25519MLKEM768` and still accepts classical curves for older peers. |
| `hybrid` | TLS 1.3 and `curvePreferences: [X25519MLKEM768]` only. Classical-only clients fail the handshake. |
| `compat` | Same floor as `default`. Use it as a break-glass router override if you made hybrid the active option. |

Never force classical-only `curvePreferences`. Recorded connections risk later decryption.

Before requiring `hybrid`, test every client and inspection appliance. Use OpenSSL 3.5 or later.
```bash
openssl s_client -connect sediment.example.com:443 \
  -servername sediment.example.com -groups X25519MLKEM768 </dev/null 2>&1 |
  grep -E 'Negotiated TLS1.3 group|Peer Temp Key|alert'
```

### ACME leaf certificates
- Set `TRAEFIK_CERTIFICATESRESOLVERS_LETSENCRYPT_ACME_KEYTYPE=EC384` for NIST P-384 leaves instead of Traefik's default `RSA4096`. Traefik has no `RSA3072` option.
- Public certificate authorities don't generally issue ML-DSA leaves yet. Don't hand-roll leaf generation; when trusted issuers support ML-DSA, update both deployments together.
- Traefik reuses `acme.json` until renewal. For early replacement, stop the proxy before removing certificate state (`sediment-certificates` or EC2 `certificates/acme.json`). Restart to request a certificate.
### SSH key exchange
[Configure both peers](deploy-ec2.md#configure-ssh-hybrid-key-exchange). OpenSSH 9.9 and later advertises `mlkem768x25519-sha256`; 10.0 and later prefers it by default. Unknown `KexAlgorithms` prevent startup or connection. Keep classical fallback until every peer supports hybrid exchange.

Check the negotiated key exchange with `ssh -v -T git@github.com 2>&1 | grep 'kex: algorithm:'`.

### SSH identity keys
- For host, user, and deploy keys, prefer ML-DSA where all peers support it. Otherwise use RSA-3072 (`ssh-keygen -t rsa -b 3072`). Never generate long-lived Ed25519-only keys.
- OpenSSH 10.4 and later offers experimental `mldsa44-ed25519` (wire name `ssh-mldsa44-ed25519@openssh.com`). Enable it explicitly on compatible peers.
- [Rotate host and client keys](deploy-ec2.md#configure-ssh-identity-keys) and [configure Mirror access](../capture/managed-capture.md#configure-repository-mirrors). Existing Ed25519 keys can remain until rotation.
## Bound API work
Run one API process. Bounded thread pools share two 30-second slots across reports and evidence. A third read returns 503. Two Mirror workers accept 16 waiting jobs with a 120-second deadline.

## Verify a release
1. Download the [release assets](https://github.com/sediment-ai/sediment/releases) into a private directory. Include all four image SBOMs, support metadata, distributions, installer, checksums and signature bundle.
2. Verify `SHA256SUMS` with cosign and the matching `SHA256SUMS.sigstore.json` bundle. Cosign must report that the signing certificate names this repository's `release.yaml` workflow and the GitHub Actions OIDC issuer:
   ```bash
   cosign verify-blob SHA256SUMS \
     --bundle SHA256SUMS.sigstore.json \
     --certificate-identity-regexp \
       '^https://github.com/sediment-ai/sediment/\.github/workflows/release\.yaml@refs/tags/' \
     --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```
3. Verify the other assets against `SHA256SUMS` (`sha256sum -c SHA256SUMS`).
4. Check that `security-support.json` names the expected Git revision and a support period that hasn't ended.
5. Match the wheel hashes to the files you install. Record the installed version (`sediment --version`) and upgrade before support ends.

The release includes a CycloneDX software bill of materials (SBOM) for each API and PostgreSQL image on amd64 and arm64. Choose the file for your architecture. To check for newer advisories, run `trivy sbom api-amd64.cdx.json` on the verified file. Rebuilt images and local dependency resolutions can differ from the release. Scan those separately.

The image check blocks high and critical vulnerabilities with available fixes after applying [OpenVEX statements](../../security/vex.json). Review unfixed findings against your deployment. Daily scans cover the main branch. Keep your host, external PostgreSQL, reverse proxy and gateway patched independently.

Maintainers follow [Security verification and release policy](../../CONTRIBUTING.md#security-verification-and-release-policy).
