# Secure a deployment

## Review what Sediment stores

Agree on [capture and privacy boundaries](../architecture.md#privacy-boundaries-and-ceilings)
before enrollment. If a Fact contains a secret, rotate it immediately and
[quarantine the Fact](maintain.md#quarantine-captured-data).

Protect the Compose `.env` and all volumes, including staging, delivery
buffers and certificate state. Bare hosts keep generated API tokens and
Mirrors under `~/.sediment/server`. Protect the service environment separately.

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

- `GET /health` and the API schema pages (`/docs`, `/redoc`, and `/openapi.json`) need no credential and return no captured content. To turn off the schema pages, set `SEDIMENT_ENABLE_DOCS=false`. Check each route’s [authentication requirements](../reference/api.md). Keep PostgreSQL off the public network.
- Each entry in `SEDIMENT_ALLOWED_CLONE_HOSTS` is a host that Sediment trusts to fetch from. An explicit entry can permit a private address.
- GitHub webhook Facts use `SEDIMENT_GITHUB_HOST`. The default is `github.com`. The API reads the variable when the process starts. For a self-hosted GitHub forge, set it to each checkout's `sediment.repositoryHost`. Restart the API before it accepts webhooks. The procedure is [Configure push and CI capture](../capture/team.md#configure-push-and-ci-capture).
- Sediment sends no analytics, crash reports, or update checks. The configured model endpoint determines where inference content goes. To keep all content inside your network, run the gateway, model endpoint, and Git remotes there too.

### Inbound Traefik TLS
Review `docker/proxy/routes.yml` before changing the TLS policy.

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

Traefik uses EC384 for ACME certificates. Keep the certificate volume
private and persistent. For [private Mirrors](../capture/team.md#configure-repository-mirrors),
grant read-only access to the selected repositories.

## Bound API work

Run one API process. Reports and evidence reads share two worker slots.
Check for long-running requests before retrying. See the
[API reference](../reference/api.md) for authentication and response codes.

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
