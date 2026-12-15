# ADR 0030 — Scope training evidence by dependency

Status: proposed

Amends [ADR 0016](0016-bundle-derivation-consistency.md),
[ADR 0019](0019-repository-identity-and-renames.md),
[ADR 0020](0020-bounded-derivation-execution.md) and
[ADR 0023](0023-indexed-call-identifiers.md).

## Context

A scoped export used to declare every visible call identity. Unrelated old
Sessions could exhaust its 50,000-row budget. Filtering every table by the
cohort would change labels, commit ownership and Turn coverage.

## Decision

Use one repeatable-read snapshot. Take the maximum visible timestamp across
the same source tables before selecting calls. Keep the Quarantine revision,
Policy digest and stable Mirror view. Apply the half-open interval and user
allowlist together, then expand matching Sessions without either filter.
Reapply scope to derived rows. Exclusions, skips and fragmentation describe
the evaluated population. They no longer count unrelated Sessions.

| Evidence | Dependency and read |
| --- | --- |
| SFT, diff-SFT and DPO | Select complete Session summaries, Decisions and Edit observations. This preserves retention, subsumption and abandonment. Stage all eligible Attributed completions together so comparison groups can span Sessions. Hydrate only referenced calls. |
| Rollout and RLVR | Read every Turn in selected Sessions in Fact order. Keep a whole Rollout if any Turn matches time and all qualify by user. Bind every selected Session observation even outside the scoring window. Use shared Attribution for fallback commits. |
| Attribution | Invert the widest Policy window around Session calls to find eligible Pushes. Include earlier Pushes for those repository identities because they can own shared commits. Only eligible Pushes score diffs. All Sessions can compete in the Jaccard window. Outside it, only Sessions with visible commit observations can compete in the Git-notes window. Resolve the exact repository and commit binding before choosing winners. |
| CI | Start from qualified attributed and observed commits. Expand by organization, provider, repository provider, host and run ID. A retry can contradict an earlier attempt across commits or repository identities. |
| Repository resolution | Use the existing distinct state witnesses across all source roles and rename edges. Carry exact Push, observation, anchor and CI source projections for resolution and replay. |
| Recovery | Continues to read live Facts independently. |

## Offline contract

Bundle v5 declares `session-and-alias-witnesses-v1`. For every non-null
Decision identifier in the expanded Sessions, look up owners across visible
organization history through the inclusive cutoff. Zero owners cannot attach.
One owner may attach after the Session check. Two distinct owners prove
ambiguity regardless of further matches. Fetch **all** aliases for the union
of those owner IDs and every expanded Session call, including alias-free
calls. Partial lookup rows never enter the bundle.

The manifest also carries `unique_alias_owners`, a sorted set of SHA-256
digests. Hash the canonical JSON array of alias and Inference call ID for
each positive unique lookup. Compute this set from the indexed lookup
before expanding to all aliases. Otherwise an incidental alias on a
witness could look unique without a historical check. The existing
30,000-key lookup limit bounds this declaration. An Attributed completion
Decision must pass both the historical declaration and the replayed join.
Deleting a collision witness cannot turn a dropped attachment into a
positive one. Rollouts retain their Session-local attachment rule.

The reader checks user and time scope, rejects Decisions captured after
the cutoff and requires identical CI attempt membership for every view
of a qualified commit. It checks full calls against identities, each Rollout's
exact Session coverage and both attachment rules by replaying the evidence. It
resolves repository claims against `repository-witnesses-v1`. As in ADR 0016,
the producer attests completeness. Offline checks detect inconsistent claims
but cannot detect a producer hiding both a Fact and its witness. The six
members retain their encodings. Rebuild older bundles from Facts for this
reader. Historical schemas remain published.

## Consequences

Existing row, key, content and staging budgets still refuse oversized
dependencies. The database can scan historical repository states, earlier
Pushes in eligible repositories and timestamp indexes. This design bounds
transferred evidence. It does not bound the cost of every database or Git
operation. See the [measurements](../../sim/scoped-selection.md).
