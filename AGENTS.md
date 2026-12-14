# Sediment

Start with [onboarding](docs/onboarding.md), [contributor checks](CONTRIBUTING.md),
and the [glossary](CONTEXT.md). See the [data flow](docs/architecture.md). Claim an issue before starting. Include
`Closes #<n>` in the pull request. Merging requires maintainer approval.

## Architecture

1. Append immutable Facts. Only Facts persist as domain state. Keep the sender
   buffer and indexed call identifiers within ADRs 0017 and 0023.
2. Derivations depend only on Facts and Policy. Exclude wall time and ingest order.
3. Sessions own developer Facts. Require a real `session_id`.
4. Database UNIQUE indexes own deduplication.
5. Define Facts in `packages/core/sediment_core/models.py`. Use frozen
   dataclasses for derived shapes and validated types for join keys.
6. Capture once. Each training objective interprets its own evidence (ADR 0011).

## Package map

Read [domain rules](docs/agents/domain.md) and the relevant [decisions](docs/adr/)
before structural changes.

| Path | Responsibility |
|---|---|
| `packages/core` | Fact schema, PostgreSQL, and Quarantine |
| `packages/capture` | Translators and delivery |
| `packages/derive` | Attribution, Attributed completions, and Rollouts |
| `packages/export` | Training rows, reports, and cloud adapters |
| `apps/api` | Authentication, ingest, and bounded reads |
| `cli` | Operator commands and hooks |
| `shims` | [Capture clients](docs/agents/capture-clients.md) under MIT |

## Workflow

Keep validation at trust boundaries. Count skips without guessing values.
When tuning a versioned Policy, bump `policy_version`. Describe changes to
`DPOPolicy`, `SFTPolicy`, or `MirrorPolicy` in the pull request.

Use [documentation rules](CONTRIBUTING.md#documentation) and
[Conventional Commits](CONTRIBUTING.md#commits). For release or verification,
follow [sediment-release](.skills/sediment-release/SKILL.md) or
[verify-sediment](.skills/verify-sediment/SKILL.md).
