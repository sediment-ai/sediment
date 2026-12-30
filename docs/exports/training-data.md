# Build and export training data

Each objective uses its own Evidence recipe. One accepted response may
qualify for imitation. Preference training needs a contrasting response.

| Goal | Export | Required evidence |
| --- | --- | --- |
| Imitate a response | [SFT](#sft-and-diff-sft) | Explicit acceptance, retained edits or a clean CI pass, depending on recipe |
| Produce a patch | [Diff-SFT](#sft-and-diff-sft) | SFT eligibility plus attributed file diffs |
| Prefer one response | [DPO](#dpo) | Contrasting labels for identical inputs and model |
| Learn a fix | [Recovery](#recovery) | Failure followed by a pass on a descendant commit |
| Evaluate tasks or trajectories | [RLVR](#rlvr) | Verifier results or Rollout Segments, depending on target |

See [export options](../reference/cli.md#sediment-export), [row schemas](../reference/schema.md)
and [consumer profiles](consumers.md).

## Prepare the export

[Verify capture](../capture/team.md#verify-capture). In the [operator shell](../operate/deploy.md#set-up-an-operator-shell),
check that the organization, database and Mirrors belong to one deployment.
You need direct database access.

Use fresh private paths. If the CLI says `nothing written`, an empty
projection left existing files untouched. Check the skip counts before
using any previous output. Bundles can contain prompts, code and tool results.
Keep them out of logs and source control. On bare hosts, replace `/data/export`
with persistent storage and use a disk-backed `TMPDIR`. Compose configures both.

```bash
umask 077
ROOT=/data/export
BUNDLE="$ROOT/derived/review"
OUT="$ROOT/training"
mkdir -p "$ROOT/derived" "$OUT"
```

Budget space for [staging](#storage-limits) and the uncompressed output
at the same time. For [Recovery](#recovery), skip the bundle.

## Build a bundle

`sediment derive` freezes the organization's visible history by default.
To narrow it, add [`--since`, `--until` or `--users`](../reference/cli.md#sediment-derive)
to the command below. Use timezone-aware completion times. The window
includes the start and excludes the end. For a custom split, [set the Policy](#set-derivation-policy) first.

```bash
sediment derive --out "$BUNDLE"
```

One matching Turn retains the whole Rollout if all users qualify.
Sediment checks complete Sessions, earlier identifiers, competing calls,
repository history and CI retries. Even a narrow selection can exceed
the 50,000-call budget shared with Session IDs or the 30,000-key alias limit.
Skips and exclusions cover the evaluated Sessions and their dependencies.

### Set Derivation policy

`sediment derive` already reserves about 10% of Sessions for evaluation.
To select Python and TypeScript files and disable the split, save a private
`derivation-policy.toml` and pass `--policy ./derivation-policy.toml`.

```toml
schema_version = 2

[attribution]
extensions = [".py", ".ts"]
exclude_patterns = ["vendor/", ".min.js"]

[split]
eval_fraction = 0.0
```

Compare policies on one isolated restore with Mirror updates paused.
Use identical cohorts and separate destinations. Compare Policy digests
and exclusions before comparing rows.

### Inspect the bundle

1. Check the organization, cohort and source cutoff (latest visible timestamp)
   in `manifest.json`. Keep it with all six JSONL files. Record the Policy
   digest, implementation versions, Quarantine revision and Mirror revisions.
2. Review skips separately from cohort exclusions. Missing Mirrors can reduce
   Attribution. Unmatched decisions can indicate missing gateway calls.
3. Inspect representative Attributed completions and Rollouts privately.
   Treat separate Segments as breaks in continuity.

Use bundle v12. Rebuild older bundles from Facts. Attributed completions
and Rollouts carry `disputed_ci_outcome_ids`. A surviving receipt listed
there shares a workflow with a disputed run. Keep the marker on replay so
that the commit cannot supply a verified training label.
The [offline contract](../adr/0030-scoped-training-evidence.md) checks
identifier ownership, scope and CI consistency. It can't authenticate the
producer or detect evidence omitted everywhere.

**`--from` never falls back to live Facts.** Later Facts or Quarantine
changes appear only after you rebuild the bundle. [Recovery](#recovery)
is the opposite: it always reads the live visible set. Bundles omit
patches. Preserve the original Mirrors and parent commits for diff-SFT
and the Sediment and SWE-bench RLVR targets.

## SFT and diff-SFT

For supervised fine-tuning, choose one recipe. Both require Confidence
of at least 0.6 by default. Explicit rejection, abandonment or any
resolved workflow failure vetoes either recipe.

| Recipe | Eligibility |
| --- | --- |
| `sft_curated` | Explicit human acceptance or an applied edit with at least 80% [derived retention](../operate/measure-agent-work.md#interpret-edit-retention) |
| `sft_verified` | A clean resolved CI pass |

SFT exports one response per eligible Inference call.

```bash
sediment export sft --from "$BUNDLE" --recipe sft_curated --out "$OUT/sft"
```

Diff-SFT exports a patch under the same rules.

```bash
sediment export diff-sft --from "$BUNDLE" --recipe sft_curated --out "$OUT/diff"
```

Diff-SFT keeps sections in commit order and skips the sample if any
attributed file lacks a section. Check the Mirror first.

## DPO

Direct preference optimization compares responses from the same model
to structurally identical input messages. The responses must still differ
after mapping.

```bash
sediment export dpo --from "$BUNDLE" --recipe dpo_human --out "$OUT/dpo"
```

- `dpo_human` pairs an explicit accept with an explicit reject. Independent
  decisions count. Implicit accepts, corrective prompts and Retry linkages
  alone can't label a pair.
- `dpo_outcome` pairs a clean CI pass with a clean failure. Ambiguous verdicts
  and suspected flakes supply neither label.

Pairs never mix sources. If yield is low, check Prompt buckets. The default
evaluates up to three candidate pairs per bucket, including declines.

### Migrate retained DPO exports

Consumer profiles v2 require recipe v2 and canonical DPO schema v5.
Re-export older rows from source evidence.
Keep originals for audit.

## Recovery

**Recovery reads the live visible Facts and ignores bundle filters.**
Quarantine applies. Use the operator shell. The Mirror must contain both
commits and their ancestry.

```bash
sediment export recovery --out "$OUT/recovery"
```

Sediment pairs the last clean failure with the next clean pass on a
descendant commit in the same repository, branch, CI instance and workflow.
A workflow ID takes precedence over a path. Names alone cannot establish
identity. A cancelled check can intervene. The patch spans the entire
failed-to-fixed range. Delivery delays only affect which Facts are visible.
An abandoned commit loses its own transition, not the rest of the branch.
Check skips for conflicting source times, incomparable histories, flakes
and oversized diffs.

If lint passes while tests fail, a later tests pass can yield a Recovery
pair. By default, `unanimous_only` leaves the mixed commit without a
verdict. Python callers can import `CIResolutionPolicy` and `CommitVerdictPolicy` from
`sediment_derive.ci_resolution` and pass
`CIResolutionPolicy(commit_verdict=CommitVerdictPolicy("any_failed_fails"))`
to label that commit failed. Both modes produce the same Recovery transition.
Inspect `provenance.commit_verdict` for the selected mode and version.

## RLVR

For reinforcement learning from verifiable rewards, inspect native tasks
and trajectories first.

```bash
sediment export rlvr --target sediment --from "$BUNDLE" --out "$OUT/rlvr"
```

| Target | What to check |
| --- | --- |
| `sediment` | Count tasks with recorded verdicts separately from Rollout Segments with captured Turns. |
| `swe-bench` | Requires a terminal pass and a resolvable Reference patch. A historical patch doesn't establish correctness. |
| `nemo-gym` | Bundle reads need no Mirror. Pass maps to Reward 1 and failure to 0. Missing verdicts leave Reward absent. The consumer profile requires numeric Reward. |

For reruns, verify each repository's command and set
`SEDIMENT_VERIFIER_COMMANDS_FILE` to a TOML file like this one.

```toml
[repos."owner/repo"]
verification_command = "pytest -q"
```

Sediment keeps recorded results separate. It neither infers commands from
workflow YAML nor runs them.

## Audit the split before training

With the default split, canonical diff-SFT writes `diff_sft.train.jsonl`
and `diff_sft.eval.jsonl` for nonempty partitions. Disabling the split
produces `diff_sft.jsonl` when rows qualify.

1. Check the paths printed by this run. Empty partitions may produce no file.
   After interruptions, use fresh paths. Some writers replace files independently.
2. Inspect exclusions for unsupported Unicode and non-finite numbers.
   Either member can disqualify a pair. Separate input, bucket and row counts.
3. Check task and repository overlap against your benchmark manifest.
   The split isolates Sessions. DPO and Recovery pairs enter evaluation
   if either resolved member does. Recovery defaults to training if neither resolves.
4. Check label contrast, model balance and labeled evaluation size.
   Keep audit evidence out of trainer inputs.
5. Save the command, recipe, diagnostics, benchmark manifest, bundle, Mirror
   revisions and published files together. For live exports, save a matching
   database backup.

## Storage limits

[Private staging](../../sim/export-staging.md) allows 8 GiB of stored data,
including compressed records. SFT, diff-SFT and DPO count live bundle stages,
projected rows and JSONL output together. Uncompressed limits are 512 MiB per
record, 256 MiB per Session input/output and 128 MiB per training group.
Oversized groups fail as a whole.

Before publishing a v6 bundle, Sediment checks that a fresh offline snapshot
fits, then renames the completed sibling directory. If storage fails, fix
the error and rerun with fresh staging. Remove abandoned directories only
after the writer stops.
