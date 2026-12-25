# Secure a deployment

## Review what Sediment stores

Agree on [what to capture](../architecture.md#privacy-boundaries-and-ceilings)
before enrollment. If a secret reaches storage, [rotate it](maintain.md#rotate-credentials)
immediately and [quarantine the Fact](maintain.md#quarantine-captured-data).

Before storing a Push, Sediment replaces the username and password in its
clone URL with a percent-encoded marker. This covers HTTP, HTTPS, SSH and
Git URLs, including passwords containing `@` and credentials in embedded
URLs. Keep secrets out of paths and query parameters. Basic redaction can
miss them.

Use the [private Mirror configuration](deploy.md#configure-private-mirrors)
to supply fetch credentials. On each approved refresh, Sediment clears
previous local `remote.origin.url` entries and passes the original URL to
the Git fetch process through its environment. The fetch skips writing
`FETCH_HEAD`. Older Mirrors and backups can still contain credentials.
Rotate any exposed credentials, including those in inactive Mirrors.

Facts and Mirrors never expire automatically. Protect the Compose `.env` and
all volumes, including staging, delivery and certificates. On bare hosts,
protect `~/.sediment/server` and the service environment.
[Encrypt backups](maintain.md#back-up-and-restore) and keep keys off-host.

## Separate the credentials

| Credential | Holder | Access |
| --- | --- | --- |
| `ingest:client` | Developer machine | Write native events and OTLP logs |
| `ingest:gateway` | Gateway callback | Write Inference calls |
| `ingest:ci` | CI integration | Write CI outcomes |
| `ingest:compute` | Execution platform | Write Compute allocations, including randomized assignments |
| Operator token | Operator | Read Facts, content and reports |
| Retrieval token | One agent environment | [Read evidence from granted Sessions](resume-with-evidence.md) |
| Webhook secret | GitHub and API | Sign and verify forge deliveries |
| Database administrator | Provisioning shell | Create and manage roles |
| Migrator password | Startup and `sediment db upgrade` | Change schema and grants |
| Runtime password | API | Read and append Facts. Can't change or delete a Fact. |
| Operator password | Operator shell | Read Facts and append Quarantine actions. Can't change or delete a Fact. |

Check a bearer credential at `/v1/me`. Its `authority` is the exact scope,
`operator` or `retrieval`. Missing or revoked credentials return 401.
The wrong scope returns 403. Ingest credentials grant no reads beyond this
probe. See [ADR 0018](../adr/0018-static-credential-authorities.md).

A capture token identifies the sending client. The client supplies developer
and Session IDs. Enroll only trusted senders. The deployment fixes the
organization.

Keep operator tokens, `server.env` and database credentials out of agent
accounts. Processes under the same account can read each other's files.
Never give the API administrator credentials. `sediment server` removes
migration credentials before starting API workers.

## Limit network exposure

- Accept HTTPS through the proxy. Forward to `127.0.0.1:8000` and keep
  PostgreSQL private. A gateway sends requests with its own capture token.
- `/health`, `/docs`, `/redoc` and `/openapi.json` are public and contain no
  captured data. `SEDIMENT_ENABLE_DOCS=false` disables the last three.
  Check [route permissions](../reference/api.md#endpoints).
- Set `SEDIMENT_ALLOWED_CLONE_HOSTS` to trusted Git hosts. An empty list
  allows any public host. Explicit entries can permit private addresses. Configure the [webhook host](../capture/team.md#configure-push-and-ci-capture)
  separately.
- Sediment sends no analytics, crash reports or update checks. To keep content
  on your network, host the gateway, model endpoint and Git remotes there too.

### Inbound Traefik TLS

[Traefik routes](../../docker/proxy/routes.yml) require TLS 1.3.

| Option | Key exchange |
| --- | --- |
| `default` | Go prefers hybrid `X25519MLKEM768` and accepts classical curves. |
| `hybrid` | Requires `X25519MLKEM768`. Classical-only clients fail. |
| `compat` | Restores the default as an emergency router override. |

Avoid forcing classical-only curves. Recorded traffic risks later decryption.
Before requiring `hybrid`, test every client and inspection appliance with
OpenSSL 3.5+.

```bash
openssl s_client -connect sediment.example.com:443 \
  -servername sediment.example.com -groups X25519MLKEM768 </dev/null 2>&1 |
  grep -E 'Negotiated TLS1.3 group|Peer Temp Key|alert'
```

Keep the ACME certificate volume private and persistent. Traefik uses EC384.
Limit [private Mirror access](deploy.md#configure-private-mirrors) to read-only
on selected repositories.

## Bound API work

Use one API process in production. Reports and evidence reads share two
slots. Check for long-running requests before retrying.

## Verify a release

1. Download all [release assets](https://github.com/sediment-ai/sediment/releases)
   to a private directory, including the four image SBOMs, support metadata,
   distributions, installer, checksums and signature bundle.
2. In that directory, verify the checksum signature against the release
   workflow and GitHub Actions issuer.

   ```bash
   cosign verify-blob SHA256SUMS \
     --bundle SHA256SUMS.sigstore.json \
     --certificate-identity-regexp \
       '^https://github.com/sediment-ai/sediment/\.github/workflows/release\.yaml@refs/tags/' \
     --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```

3. After cosign succeeds, run `sha256sum -c SHA256SUMS`. Match the wheels
   you install to their verified hashes.
4. Confirm `security-support.json` names the expected revision and support hasn't expired.
   Record `sediment --version` and upgrade before support ends.

Scan the verified CycloneDX bill of materials for your API and PostgreSQL
images (amd64 or arm64), for example `trivy sbom api-amd64.cdx.json`.
Scan rebuilds and local dependencies separately.

[Release checks](../../.skills/sediment-release/references/preparation.md#security-checks)
block fixable high and critical findings after [OpenVEX](../../security/vex.json).
Review unfixed findings yourself. Daily scans cover `main`. Patch the host,
external PostgreSQL, proxy and gateway separately.
