# ADR 0009 — Attribution is the canonical derived contract

Status: accepted

## Context

A canonical artifact can contain Attribution without a Developer decision or
CI label. Its name must distinguish observed content from derived evidence.
Policies also need explicit owners and stable structure so a dataset can name
which resolved settings produced it.

## Decision

Attribution is the canonical term for the derived inference-call-to-change
join. `Attribution`, `AttributionPolicy`, `AttributionResult`, and
`derive_attributions` own the Python API. Attribution v4 records the candidate source
(`session_commit_observation` or `token_similarity`), similarity score,
`inference_method` (scorer version) and sorted supporting
`session_commit_observation_ids`. An observation narrows the candidate
Sessions. Both paths infer each call-to-file association under
[ADR 0014](0014-factual-outcomes-and-training-evidence.md).

Attribution Policy v4 reads raw NUL-delimited Git paths and statuses with
the patch from the same first-parent diff. The shared hunk reader consumes
one marker per changed line. Score tokens from additions and deletions
together. Use the destination path for a rename and the original path for
a deletion. Count unsupported binary, nonregular and metadata-only changes,
malformed sections and excluded files separately from similarity misses.

Derivation policy TOML requires `schema_version = 2`. The
`attribution.session_commit_observation` and `attribution.token_similarity`
tables each contain `min_similarity` and `lookback_window_minutes`.
The attribution table sets `post_push_grace_period_minutes`,
`max_commits_per_push`, `extensions` and `exclude_patterns`. Suffixes
and excluded substrings are case-sensitive. The split table contains
`eval_fraction`. Include the resolved selectors and `scorer_version` in
the digest. Reject unsupported versions and unknown fields.

Attribution share Policy v3 restricts activity to Sessions with a visible
observation on a selected commit in the same tenant and repository lifetime.
A short-window call can qualify a different commit there. Only an observation
on the exact commit admits the longer window. Apply explicit half-open
cohort bounds before loading calls or charging budgets. Compare a contiguous
preceding baseline. A repository with no qualifying Session has no rate.

An `AttributedCompletion` can exist without a Developer decision or CI label. Canonical derived artifacts and
training rows carry a structured `Provenance` object with `policy_version`,
integer `quarantine_revision`, and nullable full `policy_digest`.

Rollouts carry repository-qualified `commits` entries. Recovery samples name
both sides symmetrically with `failed_inference_call_ids` and
`fixed_inference_call_ids`. [ADR 0032](0032-fact-clocks-attestation-and-native-json.md)
defines lossless container encoding. [ADR 0016](0016-bundle-derivation-consistency.md)
and [ADR 0019](0019-repository-identity-and-renames.md) define validation and
repository identity for the supported version-12 bundle.

## Consequences

- DPO, SFT, diff-SFT, recovery, and RLVR consume one set of canonical artifact
  names and provenance fields.
- Identical commit SHAs in different repositories remain distinct through
  rollout derivation and bundle round-trip.
- Unsupported policy and bundle versions require regeneration from Facts.
- Sediment doesn't expose compatibility aliases, legacy policy loaders, or
  older bundle readers for the removed contract.
- A future schema change requires an explicit version decision. Compatibility
  code exists only when deployed consumers or retained data require it.
