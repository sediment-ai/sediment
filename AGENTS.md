# AGENTS.md — Sediment

A self-hosted evidence store for coding agents: immutable Facts in, pure
Derivations and two canonical artifacts (Attributed completions, Rollouts)
out. Full picture: `docs/explanation/how-sediment-works.md`. Before structural
changes, read the binding ADRs for your area in `docs/adr/`.

## Non-negotiable judgment

1. **Facts are the only persisted domain state.** Append only. Matcher or
   policy output belongs in a Derivation. Sanctioned exceptions: ADR 0017
   (sender transport buffer) and ADR 0023 (indexed call-identifier copies).
2. **Derivations are pure** over (Facts, policy). No wall-clock or webhook
   ingest-order dependence. Coverage:
   `packages/derive/tests/test_determinism_coverage.py`.
3. **Sessions are the aggregate root.** Developer-side Facts carry a real
   `session_id`; never invent placeholders.
4. **Dedup lives in the database.** UNIQUE indexes own idempotency —
   `packages/core/tests/test_unique_index_inventory.py` freezes the set.
5. **Schema is the source of truth.** Fact shapes:
   `packages/core/sediment_core/models.py` (enforced in `test_models.py`).
   Derived shapes are frozen dataclasses; join keys use validated types.
6. **Training objectives own evidence interpretation.** Capture once; each
   exporter reads only what its objective needs (ADR 0011). Do not extend
   legacy mixed DPO/SFT.

## House rules (judgment)

- **Absent, never guessed.** Skip ineligible inputs and count them under a
  closed skip-reason vocabulary; fail-soft rather than fabricate
  ([Fail-soft](CONTEXT.md#fail-soft)).
- **Bump `policy_version`** when tuning a versioned policy knob.
  `DPOPolicy`, `SFTPolicy`, and `MirrorPolicy` have no version field — name
  those tunings in the PR description.
- **Climb before you build** (need → repo → stdlib → platform → dependency →
  minimum). **Root cause, not symptom.** Grep every caller.
- **Prefer no comments; solve the problem.** Restating code, deferring work
  (`TODO`/`FIXME`/`for now`), or excusing a skip fails CI (ruff FIX/ERA/PGH,
  `scripts/check_comments.py`). Keep only what code cannot express.
- **No dead module-level symbols.** Unreferenced UPPER_CASE names and
  `_private` functions fail CI (`scripts/check_dead_symbols.py`); delete
  them or use them. Docs `path::symbol` citations count as references.
- **Import a helper; do not copy its body.**
  `scripts/check_duplicate_functions.py` fails CI on a duplicated body.
- **`ponytail:`** marks a deliberate simplification; name the ceiling and
  upgrade path in the comment — never a deferral.
- **Never simplified away:** trust-boundary validation, fail-soft Fact paths,
  SPDX headers, and anything the builder named.


## Communication

Google developer documentation style. Before prose under `docs/`, a PR
description, or an issue comment: `docs/agents/writing-style.md` and
`.skills/google-style/SKILL.md`.

1. Use CONTEXT.md names exactly; spell out other abbreviations on first use.
2. Cut *currently*, *now*, *new*, *simply*, *just*, *easy*, *please note*.
3. Conditions before instructions. The reader is *you*; Sediment is never *we*.
4. Active voice, named actor, present tense, one idea per sentence.
5. Answer first; mark choices with "Decision:"; state uncertainty plainly.
6. Commit subjects / PR titles: Conventional Commits via
   `scripts/check_commit_msg.py` (CI). Dialect: CONTRIBUTING.md §Commits.

## Licensing

AGPL-3.0-or-later. First-party `.py` files carry
`# SPDX-License-Identifier: AGPL-3.0-or-later` (`scripts/add_spdx.py --check`).
`shims/` is MIT (harness-process carve-out). Open-core boundary: ADR 0006.

## Package map

| Package | Read first |
|---|---|
| `packages/core` | `docs/agents/fact-store.md` + `docs/agents/postgresql.md` |
| `packages/capture` | `docs/agents/capture-translators.md` |
| `packages/derive` | `docs/agents/derivations.md` |
| `packages/export` | `docs/agents/exports-and-stats.md` + `docs/agents/statistics.md` |
| `apps/api` | `docs/agents/api-and-operations.md` |
| `cli` | `docs/agents/api-and-operations.md` |
| `shims` | `docs/agents/capture-clients.md` |

Do not create a new package without a tracked issue.

### Topical docs

Every page under `docs/` has one route here; `scripts/check_docs.py` fails on
an orphan. Generated references (`docs/reference/*`) — edit the source, never
the page.

| Topic | Read |
|---|---|
| Reading order | `docs/onboarding.md` |
| Local try | `docs/quickstart.md` |
| Operator / developer guide | `docs/operate/agent-guide.md` |
| Generated references | `docs/reference/cli.md`; `docs/reference/api.md`; `docs/reference/schema.md`; `docs/reference/compatibility.md` |
| Concepts | `docs/explanation/how-sediment-works.md`; `docs/explanation/architecture.md`; `docs/explanation/operational-value.md`; `docs/explanation/how-capture-works.md`; `docs/explanation/how-derivation-works.md`; `docs/explanation/attribution.md` |
| Deploy / enroll | `docs/operate/deploy-ec2.md`; `docs/operate/deploy.md`; `docs/operate/run-pilot.md` |
| Maintain / security | `docs/operate/maintain.md`; `docs/operate/security.md` |
| Derivations / measure | `docs/operate/run-derivations.md`; [Profile reports and Derivations](CONTRIBUTING.md#profile-reports-and-derivations); `docs/adr/0020-bounded-derivation-execution.md`; `docs/operate/measure-agent-work.md` |
| Compose rehearsal | `docs/operate/rehearse-compose.md` |
| Managed PostgreSQL | [Qualify a managed PostgreSQL service](CONTRIBUTING.md#qualify-a-managed-postgresql-service); `docs/adr/0027-postgresql-without-superuser.md` |
| Evidence reads | `docs/operate/resume-with-evidence.md`; ADRs 0021, 0022, 0025, 0026 |
| Synthetic scenarios | `sim/README.md` |
| Local capture | `docs/capture/local-capture.md` |
| Agent integrations | `docs/capture/agent-integrations.md`; `docs/capture/agents/claude-code.md`; `docs/capture/agents/codex.md`; `docs/capture/agents/cursor.md`; `docs/capture/agents/pi.md` |
| Managed capture | `docs/capture/managed-capture.md` |
| Training exports | `docs/exports/training-exports.md`; `docs/exports/consumer-compatibility.md` |
| DPO / SFT / Recovery / RLVR | `docs/exports/dpo.md`; `docs/exports/sft.md`; `docs/exports/recovery.md`; `docs/exports/rlvr-export.md` |

Withdrawn request-path pruning (do not load as doctrine): ADR 0028 stub;
archived design under `docs/superpowers/archive/`.

## API and tooling (enforced elsewhere)

Ingest and auth HTTP contracts:
`apps/api/tests/test_ingest_envelopes.py`,
`apps/api/tests/test_ingest_contracts.py`, and OpenAPI
(`scripts/dump_openapi.py --check`). Tenancy is `SEDIMENT_ORG_ID`, never the
request.

Tooling pins CI already owns: Python 3.12 + `uv sync --locked`, ruff, SPDX,
unique pytest basenames / no `tests/__init__.py`, shim TypeScript only under
`shims/`. Prefer real Pydantic instances and real git repos in tests. Library
and service code use structured logging (operator CLIs and `scripts/` may
print). Cloud SDK imports stay in `packages/export`.

## Agent skills

| Task | Skill | Procedure |
|---|---|---|
| Release | [.skills/sediment-release/SKILL.md](.skills/sediment-release/SKILL.md) | `CONTRIBUTING.md` |
| Doc sync before PR | [.skills/doc-sync/SKILL.md](.skills/doc-sync/SKILL.md) | `docs/agents/doc-sync.md` |
| Review closeout | [.skills/review-closeout/SKILL.md](.skills/review-closeout/SKILL.md) | `docs/agents/review.md` |
| Prose | [.skills/google-style/SKILL.md](.skills/google-style/SKILL.md) | `docs/agents/writing-style.md`; `docs/agents/doc-style.md` |
| Mermaid | [.skills/beautiful-mermaid/SKILL.md](.skills/beautiful-mermaid/SKILL.md) | `docs/agents/mermaid-diagrams.md` |
| Prove user-facing behavior | [.skills/verify-sediment/SKILL.md](.skills/verify-sediment/SKILL.md) | `.skills/verify-sediment/features/` |

Start with `docs/onboarding.md` and `CONTRIBUTING.md`. Claim an issue before
starting; PRs say `Closes #<n>`. Issues: `sediment-ai/sediment`
(`docs/agents/issue-tracker.md`). Merging needs a maintainer's approval.
Domain terms: `CONTEXT.md`. Decisions: `docs/adr/` (`docs/agents/domain.md`).
