# Contributing to Sediment

## Reading order

1. Start with the [README](README.md) to see how Sediment uses captured
   evidence. Try the [quickstart](docs/quickstart.md) for a local example.
2. Read [AGENTS.md](AGENTS.md) for architecture rules, packages and workflows.
3. Use the [glossary](CONTEXT.md) for domain terms such as Fact, Session,
   Attributed completion and Rollout.
4. Read the [architecture overview](docs/architecture.md) and the relevant
   [architecture decision records](docs/adr/) before structural changes.
5. Check the [domain rules](docs/agents/domain.md) for package boundaries
   and the [capture client contracts](docs/agents/capture-clients.md) for shims.
6. Read the [issue tracker rules](docs/agents/issue-tracker.md) before
   claiming work or reviewing a contribution.

## Your first pull request

1. Search [open issues](https://github.com/sediment-ai/sediment/issues).
   Claim one with a comment before starting. If you're an agent choosing
   work, filter by `ready-for-agent`. If required details are missing, ask
   on the issue and wait for a maintainer to clarify them.
2. [Set up your checkout](#local-setup). Branch from `main` and keep the
   change focused on the issue's acceptance criteria.
3. Add tests for changed behavior. [Update the documentation](#documentation)
   in the same pull request and [run the checks](#full-pre-review-check).
4. Open a pull request against `main`. Use a [Conventional Commit](#commits)
   title and include `Closes #<n>` in the description for a local issue.
   Complete the [architecture checklist](.github/PULL_REQUEST_TEMPLATE.md).
   Explain anything inapplicable and say which checks you ran.
5. For behavior changes, request an adversarial review. Wait for the
   [required checks and maintainer approval](#review-and-merging).

For a new bug, include a minimal reproduction and sanitized errors. Keep
credentials, prompts, raw transcripts and private repository content out of
issues and pull requests. Report vulnerabilities through the
[security policy](SECURITY.md).

## Where the code lives

| Directory | Responsibility |
| --- | --- |
| `packages/capture` | Translators and delivery |
| `packages/core` | Fact schema, PostgreSQL storage and Quarantine |
| `packages/derive` | Attribution, Attributed completions and Rollouts |
| `packages/export` | Training rows, reports and cloud adapters |
| `apps/api` | Authentication, ingest and bounded reads |
| `cli` | Operator commands and hooks |
| `shims` | Capture clients, including the TypeScript pi extension |
| `sim` | [Synthetic scenarios](sim/README.md), [capacity benchmark](sim/capacity.md), [Inference call storage](sim/inference-storage.md), [baseline](sim/baseline.md), [reliability qualification](sim/reliability.md) |
| `scripts` | Repository checks, generators and release tools |

## Ground rules

- Append immutable Facts. Define new Fact shapes in
  `packages/core/sediment_core/models.py`. Use a real `session_id` for
  developer Facts and database UNIQUE indexes for deduplication.
- Derive results from Facts and Policy alone. Keep wall time and ingest
  order out of Derivations. Use frozen dataclasses for derived shapes.
- Validate inputs at trust boundaries. Count skipped inputs and leave
  missing values absent. Use validated types for join keys.
- Capture once. Each training objective interprets its own evidence.
  When tuning a versioned Policy, bump `policy_version`. Describe changes
  to `DPOPolicy`, `SFTPolicy` or `MirrorPolicy` in the pull request.
- Reuse helpers and remove unused code. Reserve comments for constraints
  the code can't express. Avoid TODOs, commented-out code and blanket ignores.
- Use real Git repositories and PostgreSQL for integration tests.

## Local setup

Use Python 3.12 with [uv](https://docs.astral.sh/uv/) and Node 24 for pi.
Clone the repository and install the locked dependencies.

```bash
git clone https://github.com/sediment-ai/sediment.git
cd sediment
uv sync --locked
```

For database tests, start a disposable PostgreSQL 17 instance with password
authentication and the server time zone set to UTC. Use an administrative
role that can create and drop databases and manage roles. Put compatible
`pg_dump` and `pg_restore` clients on `PATH`.

Replace the example URL with your disposable instance's administrative URL.
The fixtures create and remove isolated databases and retain a migrated
template for reuse. Pass the test URL explicitly so an inherited
`SEDIMENT_MIGRATOR_DATABASE_URL` cannot redirect the migration.

```bash
export SEDIMENT_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres
export SEDIMENT_DATABASE_URL="$SEDIMENT_TEST_DATABASE_URL"
uv run sediment db upgrade --database-url "$SEDIMENT_TEST_DATABASE_URL"
```

While you work, run the smallest relevant suite, such as
`uv run pytest packages/core` or `uv run pytest scripts/tests/test_check_docs.py`.

## Ontology replay contracts

After [local setup](#local-setup), run the shared controls with PostgreSQL 17
and local Git. They run in the normal pytest suite and need no forge credentials.

```bash
uv run pytest -q packages/export/tests/test_ontology_contract.py
```

Use `conftest.py::ontology_history` for the three commits and
`conftest.py::ontology_facts` for the two tenants' synthetic inputs. Change inputs
before calling `packages/export/tests/ontology_fixtures.py::deliver`.
The controls compare source identities, Decisions, decline counts and exact
SFT, DPO and diff-SFT bytes across fresh stores. They check receipt times and
Quarantine revisions separately. The negative control changes a Decision ID
while preserving the number of Attributed completions.

The table assigns each remaining [#611](https://github.com/sediment-ai/sediment/issues/611)
case to the PR that implements it. Extend the listed tests as each change lands.

| Owner | Case to cover | Test locations |
| --- | --- | --- |
| #595 | Keep a repository lifetime across renames. Exclude reused names, forks, other tenants and quarantined names. | `packages/derive/tests/test_repository_identity_resolution.py`, `packages/export/tests/test_ontology_contract.py` |
| #596 | Replay receipt cutoffs, user conflicts, full Session exclusion and release in both insertion orders. | `packages/core/tests/test_store.py`, `packages/export/tests/test_ontology_contract.py` |
| #597 | Scope model and tool references by Session and namespace. Decline two owners in one scope. Collapse concurrent retries, keep distinct keyless Facts, and report source conflicts. | `packages/core/tests/test_fact_identity_contract.py`, `packages/derive/tests/test_attachment.py`, `packages/export/tests/test_ontology_contract.py` |
| #599 | Verify keyless events, forged provenance, split exports and Push coverage. | `packages/export/tests/test_ontology_contract.py`, `packages/capture/tests/test_otlp.py` |
| #626 | Replay shuffled tool-call halves, hold either half past the cutoff, quarantine and release each one, and split them across two API processes. | `packages/export/tests/test_ontology_contract.py`, `packages/derive/tests/test_tool_decisions.py`, `apps/api/tests/test_otlp_two_processes.py` |
| #600 | Replay hook and pi deliveries with redelivery, repeated keyless gestures, two reading times, multi-file edits and missing deletion context. Enroll with client-only credentials. | `packages/export/tests/test_ontology_contract.py`, `cli/tests/test_transcript.py`, `cli/tests/test_pilot_enrollment.py`, `shims/pi/test/delivery.test.ts` |
| #603 | Keep earlier snapshots stable after late delivery. Count declines for partial Push lists. | `packages/export/tests/test_repository_identity_assembly.py`, `packages/derive/tests/test_derive_attribution.py` |
| #601 | With lint passing, tests fail, cancel and pass. Only tests yield a Recovery pair, even with delayed receipts. | `packages/derive/tests/test_recovery.py`, `packages/export/tests/test_ontology_contract.py` |
| #602, #604 | Retain file and commit relationships without duplicating call rows. Pair two calls for DPO and exclude policy denials from human labels. | `packages/export/tests/test_ontology_contract.py`, `packages/export/tests/test_objective_evidence_recipes.py` |
| #605 | Remove Mirrors and database access. Compare direct and offline SFT, DPO, diff-SFT, RLVR and Recovery bytes and decline counts. Reject rehashed contradictions. | `packages/export/tests/test_ontology_contract.py`, `packages/export/tests/test_bundle_consistency.py` |

## Full pre-review check

Fetch the base branch so the documentation and schema checks can compare
your commits against it. Run the following from the checkout root.

```bash
git fetch origin main
uv run ruff check .
uv run ruff format --check .
uv run --locked ty check @scripts/ty-files.txt
uv run python scripts/check_dead_symbols.py
uv run python scripts/check_duplicate_functions.py
uv run python scripts/check_ai_lint.py
uv run python scripts/check_test_quality.py
uv run python -m scripts.check_cli --base origin/main
uv run python scripts/add_spdx.py --check
uv run python scripts/check_docs.py --base origin/main
uv run python scripts/dump_openapi.py --check
uv run python scripts/gen_cli_docs.py --check
uv run python scripts/gen_api_docs.py --check
uv run python scripts/gen_schema_docs.py --check --compatibility-base origin/main
uv run python scripts/gen_compatibility_docs.py --check
uv run python scripts/gen_data_flow_figure.py --check
```

To extend Python type checking, append one repository-relative file path
per line to [scripts/ty-files.txt](scripts/ty-files.txt). The `@` tells ty to
read explicit paths, so a missing file fails preflight. Run the ty command
above from the checkout root and fix any diagnostics before adding coverage.

`check_test_quality.py` rejects assertion-light tests, tests that replace
Sediment storage with `unittest.mock`, and tests that only assert a mock was
called. Prefer the real PostgreSQL fixtures. Ruff also enables a pytest-style
(`PT`) subset that already passes on the tree.

Run the role tests on a fresh cluster. Let each command finish before
starting the next so the serial tests have exclusive access. Hosted CI uses
`pytest -n 4 --dist=worksteal` on the parallel shards.

```bash
uv run pytest -q -m cluster_roles
uv run pytest -q -n 4 --dist=worksteal -m "not cluster_roles and not serial"
uv run pytest -q -m serial
```

For pi changes, run the shim checks. The [shims workflow](.github/workflows/shims.yml)
also tests the installed Python helper outside the checkout.

```bash
(cd shims/pi && npm ci --no-audit --no-fund && npm run typecheck && npm test)
```

For packaging changes, run `uv run pytest scripts/tests/test_release_rehearsal.py`
and the [no-publish rehearsal](.skills/sediment-release/references/preparation.md#run-the-no-publish-rehearsal).
To reproduce a security failure, use the commands and tool versions in
[the security workflow](.github/workflows/security.yml). Maintainers follow
[the release skill](.skills/sediment-release/SKILL.md) for qualification
and publication.

### CLI complexity and startup

Run the CLI comparison above after fetching main. Full pull request and
merge queue preflight use the event's base SHA. The script reads that
revision from Git and compares it with your working tree, including new
files. Merging an improvement lowers the next baseline automatically.
There is no snapshot to refresh.

At `adfd339`, `cli/sediment_cli` had 8,391 physical Python lines (including
comments and blanks), 878 branches and 347 functions. The report sums
Ruff PLR0912 function branch counts by file and package and lists each
function's McCabe score (C901). Nested decisions can contribute to the
enclosing score. The scan skips tests, fixtures, migrations (`alembic`),
`generated/` and `*_generated.py`. Line and branch totals are informational.
The regular CLI Ruff branch limit still applies.

Keep C901 at 10 or below. Existing functions above 10 may hold or reduce
their score. The check matches path and qualified name, then follows
unique one-to-one moves by qualified name. Copies, renames and ambiguous
moves get the new-function limit. Read the failing location and delta.
Separate independent decisions where that improves clarity. To retain
necessary validation or safety checks above budget, propose a narrow
exception in `scripts/check_cli.py::regressions` with the exact function,
score, rationale and removal condition. Include a regression test and
obtain maintainer approval. An inline `noqa` cannot waive the comparison.

The same interpreter and locked dependencies run both trees in alternating
fresh processes with a temporary home outside a repository. After one warm-up
run of `--help` per tree, compare three samples per command in milliseconds
and the median change. The Codex `mark` hook reads a synthetic Session
with no repository to update.
Treat timing as informational until repeated runs show normal variance.
Run `uv run pytest cli/tests/test_cli_help.py -k startup` to identify
unexpected database, server or training imports. Defer those imports
until a command needs them.

The failure tests in `cli/tests/` cover the following paths.

- `test_attribution.py` and `test_attribution_concurrency.py` check failed
  private writes, marker replacement, safe diagnostics and concurrent refresh.
- `test_delivery_transport.py` checks exact bytes, credential rotation,
  SQLite contention without a second POST, expiry, bounded DNS waits and
  simultaneous connections. `test_delivery_stateful.py` combines queue
  faults and replay across deadlines.
- `test_transcript.py::test_multirequest_process_replay_preserves_postgres_facts_after_lost_ack`
  drops the response after commit and verifies replay against PostgreSQL.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).
CI checks the pull request title because it becomes the squash commit subject.

```text
feat(core): add constraints for model identity
fix(capture)!: reject padded session identifiers
docs: clarify the capture client contract
```

- Choose `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`,
  `chore`, `style` or `revert`.
- Omit the scope for cross-cutting changes. Otherwise use `core`, `capture`,
  `derive`, `export`, `api`, `cli`, `shims`, `sim`, `scripts` or `deps`.
- Aim for a description under 72 characters. Start lowercase unless the first
  word is an identifier or proper name. Omit the trailing period.
- For breaking changes, put `!` before the colon and explain the migration
  in a `BREAKING CHANGE:` footer.

```bash
uv run python scripts/check_commit_msg.py --title "docs: clarify the capture client contract"
```

### Optional hooks

To check subjects and regenerate staged references locally, install these
stubs. Git shares hooks across worktrees, so each stub resolves the script
in the current checkout. If a hook already exists, integrate it manually.

```bash
for hook in pre-commit commit-msg; do
  dest="$(git rev-parse --git-path hooks)/$hook"
  [ ! -e "$dest" ] && [ ! -L "$dest" ] || continue
  cat > "$dest" <<'SH'
#!/bin/sh
hook="$(git rev-parse --show-toplevel)/scripts/hooks/$(basename "$0")"
[ -x "$hook" ] || exit 0
exec "$hook" "$@"
SH
  chmod +x "$dest"
done
```

## Documentation

For behavior changes, update [CHANGELOG.md](CHANGELOG.md) and the affected
guide in the same pull request. Search Markdown for old names and defaults.
Check commands and expected output against the implementation.

- Use [Google developer style](https://developers.google.com/style) and the
  [glossary](CONTEXT.md). Address the reader as you. Use present tense,
  sentence case, descriptive links and one idea per sentence.
- Put conditions before actions and warnings beside risky commands. Keep
  the quickstart linear. Separate procedures from architectural rationale.
- Check diagrams in both themes and provide alt text. Cite code with
  `path::symbol` in contributor guides.
- Link each maintained guide from this file. Register published guides in
  [the site manifest](docs/published-pages.json).
- Edit the source of generated references. For example, after adding a CLI
  flag, run `uv run python scripts/gen_cli_docs.py` and commit the result.

### CLI help and feedback

Start command help with the task, required access and effects. Put defaults
on the options. Use one shell command per line of the Click `epilog`.
`cli/sediment_cli/_commands.py::_Help` formats examples for the terminal.
`scripts/gen_cli_docs.py::_render` includes them in the CLI reference.

Keep stdout usable for pipelines. Send progress and next steps through
`cli/sediment_cli/ui.py::note`. Describe the step in progress and say how
to interrupt long-running commands. On failure, explain how to recover
without echoing credentials, raw responses or private content.

Review the installed help after running the following commands.

```bash
uv run pytest cli/tests/test_cli_help.py --update-goldens
uv run python scripts/gen_cli_docs.py
```

### Find the affected guide

| Topic | Guides |
| --- | --- |
| Capture | [Local integrations](docs/capture/local.md), [team enrollment](docs/capture/team.md) |
| Operations | [Deployment](docs/operate/deploy.md), [maintenance](docs/operate/maintain.md), [security](docs/operate/security.md) |
| Evidence | [Agent guide](docs/operate/agent-guide.md), [resuming work](docs/operate/resume-with-evidence.md), [measurement](docs/operate/measure-agent-work.md) |
| Exports | [Training data](docs/exports/training-data.md), [consumer compatibility](docs/exports/consumers.md) |
| Reference | [CLI](docs/reference/cli.md), [HTTP API](docs/reference/api.md), [schema](docs/reference/schema.md) |

## Review and merging

Mark your draft ready for review to start the automatic Python and security
jobs. If hosted jobs are unavailable, record local results and leave hosted
checks pending. For behavior changes, review the full diff against the issue,
reproduce findings, record decisions and retest fixes.

A maintainer reviews every pull request. Once required checks pass and a
maintainer approves, the pull request can squash-merge. Maintainers manage
labels, milestones and issue closure under the [tracker rules](docs/agents/issue-tracker.md).

### Native macOS runner recovery

For a failed main push, open **Native CI recovery** in Actions and follow
the original run link in its summary. Recovery requires a passing `test`
gate. For each cancelled native macOS job, `scripts/ci_recovery.py::classify`
requires an empty step list, no assigned runner and GitHub's explicit
hosted acquisition failure. A queue notice alone is insufficient. Any
other failure or gap in the relevant recovery history stops the request.

For the first natural recovery, compare each linked job's annotations and
empty step list with the summary. Verify that main still pointed to the
original commit when recovery ran. For one cancellation, expect a single
job request. For two, expect one failed-jobs request. Check that attempt 2
ran exactly the listed jobs, retained the passing gate and reported the
actual results. Confirm no second request followed. If GitHub rejects the
request or omits a cancelled job, inspect the attempt history before
taking manual action.

## License and Contributor License Agreement

Use AGPL-3.0-or-later SPDX headers for first-party Python and MIT headers for
[shim code](shims/pi/LICENSE). If you contribute for an employer, confirm
you have permission first.

Before your first merge, sign the [Contributor License Agreement](CLA.md)
by following the bot's instructions on your pull request. One signature
covers future contributions. You retain copyright and grant PAULSEN'S LLC
a license that permits relicensing and assignment to a successor company
formed to develop Sediment.
