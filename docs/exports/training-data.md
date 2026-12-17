# Build and export training data

Choose the target you want to train. A Developer decision, an Edit observation
and a CI outcome can describe the same change. Each Evidence recipe decides
which of them count toward its objective.

| Goal | Objective | Evidence to check first |
| --- | --- | --- |
| Imitate a response | [SFT](#sft-and-diff-sft) | Explicit approval, retained edits or a clean CI pass |
| Produce a patch | [Diff-SFT](#sft-and-diff-sft) | SFT eligibility plus attributed file diffs |
| Prefer one response over another | [DPO](#dpo) | Contrasting labels for identical inputs and model |
| Learn a fix | [Recovery](#recovery) | Failure followed by a pass on a descendant commit |
| Evaluate tasks or trajectories | [RLVR](#rlvr) | Rollout Segments, recorded Verifier results and optional Reference patches |

For command options use the [CLI reference](../reference/cli.md#sediment-export).
For wire contracts use the [schema reference](../reference/schema.md).
For a supported downstream loader use [consumer profiles](consumers.md).

## Prepare the export

[Verify capture](../capture/team.md#verify-capture) and open the
[operator shell](../operate/deploy.md#set-up-an-operator-shell).
Check that the organization, database and Mirror root refer to the same deployment.
An API login alone can't provide that access.

Use a private, persistent directory with room for staging and the saved files.
Budget for both at once. Sediment compresses large private records independently.
The 8 GiB scratch limit covers their stored lengths. Before publishing a v5
bundle, Sediment checks that a fresh offline snapshot fits that allowance.
The destination needs room for the complete uncompressed bundle, which can
be larger. Publication renames the completed sibling directory in place.

If Sediment cannot roll back a partial write, it stops using the entire
private stage. Resolve the storage error and rerun the command to start
with fresh staging.

A disk error can leave a private directory after a forced stop. Check the
destination before retrying and remove abandoned siblings only when you
know the writer has stopped.

The 512 MiB record, 256 MiB Session input/output and 128 MiB training
group checks still use uncompressed sizes. DPO, SFT and diff-SFT charge
live bundle stages, projected rows and their JSONL output together.
If a complete group exceeds a limit, the command fails. No partial group
qualifies. See the [staging measurements](../../sim/export-staging.md).
For Compose, run the following commands in the operator container. On a bare
host, substitute a private writable directory for `/data/export`.

```bash
umask 077
ROOT=/data/export
BUNDLE="$ROOT/derived/review"
OUT="$ROOT/training"
mkdir -p "$ROOT/derived" "$OUT"
```

Keep temporary storage on disk. Compose sets `TMPDIR` for you.
Use fresh destinations for each run. Bundles can include prompts, code,
responses and tool results. Keep them out of shared logs and source control.

## Build a bundle

For SFT, diff-SFT, DPO and RLVR, freeze the evidence once and reuse the
reviewed bundle. [Recovery](#recovery) reads live Facts directly.

```bash
sediment derive --out "$BUNDLE"
```

The default includes the organization's full history. For a narrower cohort,
choose [Derivation options](../reference/cli.md#sediment-derive) before building.
Time windows include the start and exclude the end. Use timezone-aware times.
One matching call retains the complete Rollout, but all its users must qualify.
Sediment expands matching Sessions and checks earlier aliases, competing
calls, repository history and complete CI runs. Session ids use the same
50,000-call budget. Alias lookups still stop at 30,000 keys. A narrow cohort
can still exceed a limit if its dependencies are large. Exclusions and skips
cover the evaluated Sessions and their dependencies.

Use bundle v5 with this reader. Rebuild older bundles from Facts and review
the new cutoff and Quarantine revision. V4 declared all organization call and
repository identities. V5 carries the identities needed for the selected evidence.

Every v5 `manifest.json` must include `unique_alias_owners`. It contains
sorted, distinct SHA-256 digests binding each historically unique Decision
alias to its Inference call. Use `[]` only when no lookup found a unique
owner. A missing field invalidates the bundle. Rebuild preliminary v5
bundles that lack it. The [offline evidence contract](../adr/0030-scoped-training-evidence.md)
defines the encoding and witness rules. The reader
checks the cohort, the producer's unique alias declarations and agreement
on CI attempts across artifacts. It cannot authenticate a producer or
recover evidence omitted from all views.

### Set Derivation policy

For a custom split, save a private `derivation-policy.toml` and add
`--policy ./derivation-policy.toml` to the build command.

```toml
schema_version = 1

[split]
eval_fraction = 0.1
```

This reserves about a tenth of Sessions for evaluation. Zero disables the split.
To compare policies, run both against the same isolated restore with Mirror
updates paused. Use matching cohorts and separate destinations. Compare
resolved Policy digests and exclusions before comparing rows.

### Inspect the bundle

1. Check the organization, cohort and source cutoff in `manifest.json`.
   The cutoff is the latest visible source timestamp.
2. Record the Policy digest, implementation versions, Quarantine revision
   and Mirror revisions. Keep the manifest and all six JSONL files together.
3. Review skips separately from cohort exclusions. Missing Mirrors can reduce
   Attribution. Unmatched decisions may indicate missing gateway calls.
4. Inspect representative Attributed completions and Rollouts privately.
   If continuity broke, check each Segment before treating it as a trajectory.

Exports validate the bundle and never fall back to live Facts when supplied
with `--from`. Bundles omit patches. Preserve the original Mirrors for diff-SFT
and the Sediment and SWE-bench RLVR targets, including parent commits.

## SFT and diff-SFT

Use supervised fine-tuning for one eligible response per Inference call.

```bash
sediment export sft --from "$BUNDLE" --recipe sft_curated --out "$OUT/sft"
```

`sft_curated` admits a human-explicit accept or an accepted edit with at
least 80% retention. For verified imitation, select `sft_verified`, which
requires a clean resolved CI pass. Both require Confidence of at least 0.6
by default. Explicit rejection, abandonment or any resolved workflow
failure vetoes both recipes.

For the same eligibility rules with a patch target, run the following command.

```bash
sediment export diff-sft --from "$BUNDLE" --recipe sft_curated --out "$OUT/diff"
```

Diff-SFT selects complete sections in commit order. If any attributed file
lacks a patch section, the exporter skips the sample. Check the Mirror before
changing eligibility criteria.

## DPO

For direct preference optimization, start with independent human decisions.

```bash
sediment export dpo --from "$BUNDLE" --recipe dpo_human --out "$OUT/dpo"
```

The chosen and rejected responses must differ after mapping. They must share
a model and structurally identical input messages. An explicit accept and
reject can qualify even if the developer never saw the responses side by side.
Implicit accepts, corrective prompts and Retry linkages alone can't label a pair.

For CI labels, select `dpo_outcome`. Pair a clean pass with a clean failure.
Ambiguous verdicts and suspected flakes supply neither label. A pair never
mixes CI and human labels. A populated SFT dataset can yield zero DPO pairs.

When investigating low yield, check Prompt buckets and the candidate cap.
The default evaluates up to three pairs per bucket, including declined pairs.

### Migrate retained DPO exports

For recipe v1 or schema v3 rows, re-export from the canonical evidence.
The v2 consumer profiles require recipe v2 and canonical DPO schema v4.
Keep original exports intact for audit.

## Recovery

Run this in the database-connected operator shell. The reviewed bundle and
its cohort don't constrain Recovery. Ensure both commits and their ancestry
are available in the Mirror.

```bash
sediment export recovery --out "$OUT/recovery"
```

The exporter pairs the last failure with the next pass on a descendant
commit within the same provider and workflow. When both workflow IDs are
absent, paths can establish lineage. Names alone can't. Check derivation
skips separately from row skips. Same-commit reruns, ambiguous outcomes,
suspected flakes and oversized diffs can reduce yield.

## RLVR

For reinforcement learning from verifiable rewards, start with the native
target to review both tasks and trajectories.

```bash
sediment export rlvr --target sediment --from "$BUNDLE" --out "$OUT/rlvr"
```

- `sediment` exports tasks with recorded pass or failure evidence and
  Rollout Segments with captured Turns. Review their counts independently.
- `swe-bench` requires a terminal pass and a resolvable Reference patch.
  A historical patch doesn't prove the repair is correct.
- `nemo-gym` exports Segments without needing a Mirror for bundle reads.
  A resolved pass maps to Reward 1 and a failure to 0. Missing verdicts
  leave Reward absent. The consumer profile requires numeric Reward.

For reruns, set `SEDIMENT_VERIFIER_COMMANDS_FILE` to a TOML file like this
one after confirming the command for each repository.

```toml
[repos."owner/repo"]
verification_command = "pytest -q"
```

Sediment preserves recorded results independently. It never infers a command
from workflow YAML or runs the supplied command.

## Audit the split before training

1. Inspect the paths printed by this run. Empty partitions can produce no file.
   After an interruption use a fresh destination. Some writers replace each
   file independently.
2. Review exclusions for unsupported Unicode and non-finite numbers. A pair
   can fail because of either member. Keep input, bucket and row counts separate.
3. Check task and repository overlap against your benchmark manifest. The
   Eval split isolates Sessions. A DPO or Recovery pair goes to evaluation
   if either resolvable member does. Recovery defaults to training when no
   Session resolves.
4. Check label contrast, model balance and the size of the labeled evaluation
   population. Keep audit evidence out of trainer inputs.
5. Retain the bundle, command, recipe, diagnostics, benchmark manifest,
   Mirror revisions and published files together. For live exports keep
   a matching database backup.
