# ADR 0028 — Opt-in request transforms in the model request path

Status: withdrawn on 2026-10-03

Amended the capture documentation's statement that Sediment stays out of the
model request path. Applied [ADR 0006](0006-open-core-boundary.md).

## Withdrawal

Sediment removed the erode package, the LiteLLM pre-call hook, and
`SEDIMENT_CONTEXT_PRUNE`. Sediment stays out of the model request path again,
and the capture documentation says so.

The evaluation this decision depended on failed its gates. On five recorded
Claude Code Sessions, erode removed a median 0.16% of input bytes against a 20%
target. The agent rarely re-read a file or repeated a command, so little tool
output was ever superseded. Where erode did apply stubs, each stub forced the
provider to rewrite the cached prompt after it at 25 times the cache-read
price, which cost more than the cache reads it saved. The archived
[gateway pruning design](https://github.com/sediment-ai/sediment/blob/6baedda720ad7ae8f328a1f26c50a5ff64b7dcde/docs/superpowers/archive/2026-09-28-gateway-context-pruning-design.md#e1-result-fails-its-gate)
records the measurements.

## What still changes captured content

The withdrawal covers the request that a model receives. Capture can change its own
copy afterward. The server redacts before storage
([ADR 0032](0032-fact-clocks-attestation-and-native-json.md)), and a sender can
redact before it buffers
([ADR 0017](0017-sender-transport-replay.md#redaction-before-storage)). Neither one
reaches the provider, and both leave a record that training reads.

The accepted Decision body described removed packages (`contrib/erode`, the
LiteLLM hook, and `SEDIMENT_CONTEXT_PRUNE`). That body is not binding doctrine.
See git history before this stub, or the archived design linked above.
