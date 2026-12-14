# Release qualification

## Maintainer container acceptance

With Docker running and the Python workspace installed, rehearse installation
from the repository root.

```bash
SEDIMENT_TEST_DOCKER_PILOT=1 uv run pytest -q docker/tests/test_docker_pilot.py
```

The check builds a separate Compose project with fresh credentials, volumes, and
an allocated loopback port. It verifies readiness, migrations, operator commands,
capture-only enrollment, credential permissions, synthetic ingestion and signed
webhooks, duplicate delivery, Git notes, restart persistence, and uninstall. It
removes only its test containers, volumes, and image tags. It doesn't configure
your agent settings or verify HTTPS ingress, private Git access, paid gateways,
or live harness delivery.

## Qualify optional consumer environments

Run these commands in a separate Sediment checkout with Python 3.12. The
consumer packages don't belong in the API deployment's base environment.
`uv sync` can remove optional packages; after installing them, use the
interpreter and CLI in `.venv` directly.

```bash
uv sync --locked
uv pip install --python .venv/bin/python --torch-backend cpu -r requirements/compatibility/hf.txt
```

For SWE-bench, replace the optional installation with:

```bash
uv pip install --python .venv/bin/python --torch-backend cpu -r requirements/compatibility/swe.txt
uv pip install --python .venv/bin/python --no-deps \
  'swebench @ git+https://github.com/SWE-bench/SWE-bench.git@87ab1f6ced28f75ba73ca899dc759b019310944a'
```

For NeMo Gym, use:

```bash
uv pip install --python .venv/bin/python --torch-backend cpu -r requirements/compatibility/nemo.txt
uv pip install --python .venv/bin/python --no-deps \
  'nemo-gym @ git+https://github.com/NVIDIA-NeMo/Gym.git@27e921137042dcdb8a39c7169128619b9108074b'
```

Those two installations qualify the loader/parser imports. They don't install
or qualify every upstream server, telemetry integration, or training runtime.
Fireworks format profiles require no optional package. They validate the
published format; they don't run a hosted upload or training job.

Use a fresh environment for each group in the
[consumer workflow](../../../.github/workflows/consumer-compatibility.yml).
Set `group` to `hf`, `swe`, `nemo`, or `fireworks`. For SWE-bench, set
both database URLs from [local setup](../../../CONTRIBUTING.md#local-setup).

```bash
.venv/bin/python scripts/gen_compatibility_docs.py --check
SEDIMENT_COMPAT_TESTS=1 .venv/bin/python -m pytest packages/export/tests/test_consumer_loaders.py -k "$group" -q
```

## Validate a training-data pilot

Use this procedure to audit a permitted, human-labeled corpus before publishing
training-export claims. A small Pandas case study can establish what happens on
its selected tasks. It doesn't establish Attribution precision across developer
workflows. Synthetic simulation fixtures remain illustrative examples.

### Freeze the population and evidence

1. Before inspecting export results, record the task-selection rule, repositories,
   revisions, capture period, participants, agents, models, and Evidence recipes.
   For a small selected corpus, audit every attempted task, including failures.
   Inventory its Sessions, Inference calls, candidate commit/file linkages, and
   expected training outputs. Include unmatched calls and missing outputs;
   inspecting emitted rows alone cannot measure recall.
2. Define strata before labeling: Attribution source, agent/model, single-file
   and multi-file edits, source and test/scaffold files, and successful and failed
   tasks. Record empty strata. If a larger study samples cases, retain its sampling
   frame, selection probabilities, and random seed. Don't pool deliberately
   selected challenge cases into a population estimate.
3. Obtain each owner's permission for evaluation and publication. Record which
   source, prompts, responses, and derived rows that permission covers. Access to
   a public repository doesn't authorize publication of private transcripts.
4. [Restore a backup](../../../docs/operate/maintain.md#back-up-and-restore) into an isolated
   PostgreSQL instance and copy its mirrors. Stop ingest and mirror updates in
   that environment. Record the Sediment revision, schema revision, Fact counts,
   quarantine revision, repository identities, mirror revisions, and policy.
   Preserve the original evidence privately; don't edit Facts to sanitize a
   publication.
5. [Build and inspect a bundle](../../../docs/exports/training-data.md#build-a-bundle) from those inputs,
   then [export the chosen objectives](../../../docs/exports/training-data.md). Retain
   the bundle, commands, manifests, file hashes, and diagnostic output. Use fresh
   output directories. Repeated byte-identical exports demonstrate reproducibility,
   not label accuracy.

### Record independent human judgments

Have two human reviewers label each candidate call-to-commit-file relationship
independently, before seeing matcher predictions. Reviewers use original evidence
to decide whether the call contributed the file's added code. They record their
evidence and uncertainty. A captured Session note establishes a Session-to-commit
relationship; it doesn't establish individual call/file authorship. Passing CI
doesn't establish authorship either.

Keep both initial labels. Record disagreements and a separate human adjudication;
don't overwrite the initial records. An author's explanation supplies evidence,
not an independent second review. Model judgments cannot supply ground truth.
Unresolved labels remain unknown, with a reason and an exclusion count.

Copy this empty record for each task and linkage. Fill every field before
publishing a measured result; an empty field isn't an approval or a negative label.
For an inapplicable field, record that status and its reason. Keep identity and
permission evidence private where required.

```text
Task / stratum / snapshot reference:
Owner / evaluation permission / publication permission / evidence reference:
Repository identity / Session / Inference call / commit / file:
Reviewer 1 / initial label (contributed, did not contribute, unknown) / evidence:
Reviewer 2 / initial label (contributed, did not contribute, unknown) / evidence:
Agreement or disagreement / adjudicator / final label / rationale:
Exclusion reason / affected tasks and calls:
Export file hash / row number / recipe / schema and policy versions:
Source IDs / label, eligibility, and Reward evidence / exact target review:
Split review / row verdict (correct, incorrect, unresolved) / reviewer:
Publication reviewer / approved material hashes / sanitization or exclusion:
```

Retain the [reported pi false positive](https://github.com/sediment-ai/sediment/issues/49#issuecomment-5759921350)
as a separate historical challenge: a real Session writes one file, humans add
test scaffolding, and verified diff-SFT includes both patches. Preserve its
Sediment 0.1.0 policy boundary and reported outcome. Reproducing it requires the
owners' permitted original evidence. A synthetic reconstruction or a later
release's result doesn't replace that historical record. Include legitimate
multi-file edits and missing Edit observations when evaluating a future fix.

### Audit every emitted row

Keep the manual row audit bound to the actual saved bundle and exported training
files. Report selected, labeled, unresolved, and excluded tasks and calls
separately. Also report candidate linkages, emitted rows, incorrect rows,
unresolved rows, and export skips in their own units. Report observed fractions
for the chosen corpus, and don't convert missing evidence into a negative label.
Neither a confidence interval nor a twelve-task census establishes precision for
unmeasured populations.

Independently review every emitted training row against its source evidence:

- Verify repository and source IDs, recipe, and each label, eligibility decision,
  or Reward. Review both members of a pair. CI eligibility doesn't certify the
  target's authorship.
- Compare the captured response or exact patch with the exported target under
  its recipe. Flag manually added scaffolding attributed to the model,
  unintended omissions, and unsupported labels. Keep incorrect and unresolved rows visible in audit totals;
  exclude them from any dataset presented as reviewed training data.
- Check task and prompt overlap across train and eval. Reconcile absent outputs
  with diagnostic counts. Zero eligible DPO pairs can be correct; don't invent
  rejection labels to populate an objective.
- Before publication, have a human inspect the actual files for credentials,
  personal data, and private source content. Record approved file hashes and each
  sanitization or exclusion. A code license or Basic redaction alone doesn't
  satisfy this review.

Publish measured results with their population, exclusions, unresolved cases,
and source evidence. Keep synthetic regression results separate. A protocol alone
doesn't establish empirical validation; retain the illustrative-data caveat until
the permitted corpus, independent labels, publication review, and measurements
exist.
If later evidence motivates a threshold change, bump `policy_version` and add
determinism tests before publishing results for the changed policy.
