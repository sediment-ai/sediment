# ADR 0018 — Separate capture and operator credentials

Status: accepted; [ADR 0022](0022-agent-requested-session-context.md) adds fixed Session retrieval authority; [ADR 0025](0025-authorized-session-candidate-discovery.md) extends it to an explicit Session set; [ADR 0026](0026-grant-scoped-factual-evidence.md) permits factual enumeration and exact reads within that set; [ADR 0032](0032-fact-clocks-attestation-and-native-json.md) persists the verified source.

## Context

One shared bearer token gives every capture client access to captured evidence
and operational reports. Rotating that token interrupts every client. A single
team needs independent capture revocation and a separate read boundary to protect
its evidence. These controls fall within [ADR 0006's open-core guarantee](0006-open-core-boundary.md#open-core-guarantees-never-gated).

This decision limits authentication changes to deployment controls that
preserve the existing self-hosted operation.

## Decision

Deployment configuration grants fixed authorities. There is no account
service, token database, dynamic policy engine or tenant selection.

`SEDIMENT_OPERATOR_TOKEN` permits operator reads. The optional
`SEDIMENT_RETRIEVAL_TOKEN` permits only the configured Session grant.
Neither can write Facts, including during demonstrations.

Each entry in `SEDIMENT_INGEST_TOKENS` has a unique client identifier, one
`scope` and one `token`. For example, use
`{"build":{"scope":"ingest:ci","token":"<secret>"}}`. Scope comes from
configuration. The identifier carries no authority. Replace unscoped entries
before upgrading. The optional legacy `SEDIMENT_API_BEARER_TOKEN` grants
only `ingest:client`. Reserve `operator`, `retrieval` and `legacy`.

| Verified authority | Allowed writes | Verified source |
| --- | --- | --- |
| `ingest:client` | `/v1/events`, `/v1/logs` | `client_self_asserted` |
| `ingest:gateway` | `/ingest/gateway` | `gateway` |
| `ingest:ci` | `/ingest/ci` | `ci_integration` |
| `ingest:compute` | `/ingest/compute` | `platform` |
| GitHub HMAC for the configured host | `/ingest/github/*` | `forge_hmac` |

The API passes a typed `AttestationSource` to storage. Storage refuses an API
write without one. Only direct offline writers can omit it. A Session commit
observation stays self-asserted even when a known Push contains the commit.
A provider name such as `github_actions` cannot turn a CI integration's
claim into a signed delivery. Only the platform can assert a randomized
Compute allocation. Storage persists the source as `attestation` (ADR 0032).

One deployment pairs `SEDIMENT_GITHUB_WEBHOOK_SECRET` with
`SEDIMENT_GITHUB_HOST` (default `github.com`). Additional hosts use the
`SEDIMENT_GITHUB_WEBHOOK_SECRETS` map. Each secret belongs to exactly one host,
and only one signature match authenticates a webhook. Verify the raw body before
examining the event. Reject conflicting forge hosts or URLs before storage,
including nested repository references. Check only the links that
identify a repository, commit, run or pull request (`url`, `html_url`,
`clone_url` and `ssh_url`). Others, such as `mirror_url`, can name another
host. GitHub.com and GHE.com tenants use `api.<host>` for API links.
Development fixtures may use local clone paths. Never select the trusted
host from a request header, URL or payload.

Reject ambiguous maps and overlapping secrets even in development.
Production also rejects missing or placeholder credentials and secrets
shorter than 24 characters. Bearer tokens use printable ASCII without
whitespace. Keep credentials out of errors and logs.

`/v1/me` returns the exact bearer authority, configured client identifier,
deployment and version. Missing, unknown or revoked credentials and invalid
signatures return 401. Insufficient scope and signed host conflicts return
403. Health checks remain public.

Credential identity never selects the organization or a Fact's developer
identity. The deployment still binds tenancy, and capture evidence still supplies
developer identity under [ADR 0002](0002-session-aggregate-root.md).

The CLI stores operator login separately from verified ingest enrollment.
Capture installers and generated harness configuration consume only the latter.
An old profile containing one unclassified token cannot supply capture credentials
through an operator fallback. Explicit capture enrollment verifies `ingest:client`
authority before writing private configuration.

## Consequences

Removing a client from the configured map and restarting the API revokes that
client while other entries remain valid. Configuration reload is explicit; the
API does not promise hot reload or issue tokens. Operators must not reuse a
retired secret under another client identifier or the legacy setting.

Existing users of the legacy bearer token must obtain operator credentials for
read operations. Re-enroll capture clients with a client-scoped token. Operator
login and capture enrollment are separate steps for a remote deployment; the
local evaluation server can generate and enroll both deliberately.

Role-based access control, single sign-on, per-user authorization policies, and
centralized governance remain outside this fixed single-team boundary. No remote
quarantine, export, or mirror-deletion endpoint is introduced by this decision.

The 24-character floor blocks a hand-edited `.env` from booting with a
guessable secret. It doesn't add authentication throttling: no route in this
boundary applies rate limiting, backoff, or lockout. Guessing an
already-length-valid secret is still bounded only by request throughput.
Operators front the API with a reverse proxy or tunnel that rate-limits
authentication attempts.
