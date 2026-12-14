# Onboarding — humans and agents

This page tells you what to read in what order, how to run the checks
locally, and how to contribute your first pull request.

## Reading order

| Read | Why |
|---|---|
| 1. [`README.md`](../README.md) | The evidence store and its uses: evaluate agent work, reuse context, and build training datasets |
| 2. [`AGENTS.md`](../AGENTS.md) | Architecture rules, packages, and skills. Read it before repository work. |
| 3. [`CONTEXT.md`](../CONTEXT.md) | The domain vocabulary: Facts, Derivations, Attributed completions, and Rollouts. Use its terms exactly. |
| 4. [`docs/adr/`](adr/) | The binding decisions: 0001–0005 core, 0006 open-core boundary, 0007 client-side transcript parsing, 0008 structured inference calls, 0009 canonical Attribution, [0010 canonical continuous integration outcomes](adr/0010-canonical-ci-outcome-facts.md), [0011 training-objective evidence](adr/0011-training-objectives-own-evidence-interpretation.md), [0012 PostgreSQL-only storage](adr/0012-postgresql-fact-store.md), [0013 Git-note observation Facts](adr/0013-git-note-observation-facts.md), [0014 factual outcomes and training evidence](adr/0014-factual-outcomes-and-training-evidence.md), [0015 lossless representation and bundle v2](adr/0015-lossless-values-and-bundle-v2.md), [0016 bundle derivation consistency](adr/0016-bundle-derivation-consistency.md), [0017 bounded sender transport storage](adr/0017-sender-transport-replay.md), [0018 credential authorities](adr/0018-static-credential-authorities.md), [0019 repository identity](adr/0019-repository-identity-and-renames.md), and [0023 indexed call identifiers](adr/0023-indexed-call-identifiers.md) |
| 5. [Domain rules](agents/domain.md) and [capture clients](agents/capture-clients.md) | Package boundaries and client contracts |
| 6. [Issue tracker](agents/issue-tracker.md) | Claim work and check review permissions |

## Guides

| Topic | Read |
|---|---|
| Local try | [Quickstart](quickstart.md) |
| Operator / developer guide | [Help operators and developers use Sediment](operate/agent-guide.md) |
| Generated references | [CLI reference](reference/cli.md), [HTTP API reference](reference/api.md), [Schema reference](reference/schema.md), [Consumer compatibility reference](exports/consumers.md#profiles) |
| Concepts | [How Sediment works](architecture.md), [Architecture](architecture.md), [Why Sediment?](../README.md#why-sediment), [How capture works](architecture.md#capture), [How Derivation works](architecture.md#derivation), [Attribution](architecture.md#attribution) |
| Deploy / enroll | [Deploy Sediment on EC2](operate/deploy.md#bare-hosts-and-ec2), [Deploy Sediment on your own host](operate/deploy.md), [Enroll your team](capture/team.md) |
| Maintain / security | [Maintain a deployment](operate/maintain.md), [Secure a deployment](operate/security.md) |
| Derivations / measure | [Run derivations](exports/training-data.md#build-a-bundle), [Profile reports and Derivations](../CONTRIBUTING.md#profile-reports-and-derivations), [Bounded Derivation execution](adr/0020-bounded-derivation-execution.md), [Measure agent work](operate/measure-agent-work.md) |
| Compose rehearsal | [Rehearse the single-host Compose deployment](operate/deploy.md) |
| Managed PostgreSQL | [Qualify a managed PostgreSQL service](../CONTRIBUTING.md#qualify-a-managed-postgresql-service), [PostgreSQL without superuser](adr/0027-postgresql-without-superuser.md) |
| Evidence reads | [Continue a task with captured evidence](operate/resume-with-evidence.md); ADRs 0021, 0022, 0025, 0026 |
| Synthetic scenarios | [Scenarios](../sim/README.md) |
| Local capture | [Configure local capture](capture/local.md) |
| Agent integrations | [Agent integrations](capture/local.md#compare-integrations), [Capture Claude Code work](capture/local.md#claude-code), [Capture Codex work](capture/local.md#codex), [Capture Cursor work](capture/local.md#cursor), [Capture pi work](capture/local.md#pi) |
| Managed capture | [Roll out managed capture](capture/team.md) |
| Training exports | [Choose a training export](exports/training-data.md), [Export for a consumer](exports/consumers.md) |
| DPO / SFT / Recovery / RLVR | [Export DPO pairs](exports/training-data.md#dpo), [Export SFT and diff-SFT rows](exports/training-data.md#sft-and-diff-sft), [Export Recovery rows](exports/training-data.md#recovery), [Export RLVR tasks and trajectories](exports/training-data.md#rlvr) |

## Local setup

Use the [contributor environment and checks](../CONTRIBUTING.md#contributor-environment-and-checks)
for Python 3.12, Node 24, and local validation. To install Sediment as an operator,
follow the [Quickstart](quickstart.md).

## Full pre-review check

Run the [contributor checks](../CONTRIBUTING.md#full-pre-review-check) before
opening a pull request. TruffleHog remains a CI-only check.

## Your first pull request

Automatic Python and security jobs skip draft pull requests. Marking a pull
request ready for review starts those checks. Manual workflow runs validate
drafts with full coverage. If GitHub-hosted jobs are unavailable, continue with
the local checks and retain their results; hosted validation remains pending.

CI runs lint, formatting, and documentation checks before database setup. On the
full path, two runners alternate tests in pytest collection order, each with
four workers. A third runner runs `cluster_roles` on a fresh cluster, then
`serial` without concurrent tests. The `suite` check requires preflight and
all selected runners. The required `test` check combines `suite` with the
independent Compose and release rehearsal job. An added or modified
ordinary Markdown file — under `docs/` or `.skills/`, a top-level file such as
`README.md` or `CONTRIBUTING.md`, or other plain prose Markdown — qualifies for
the prose path only when every changed file qualifies. Generated reference
pages under `docs/reference/` and the packaged agent guide at
`docs/operate/agent-guide.md` stay on the full path. That path keeps secret
scans, generated-reference freshness checks, documentation checks, and the
`CONTRIBUTING.md` release-rehearsal block checks. It
skips PostgreSQL, the full Python suite, Compose image tests, release
rehearsal, native server checks, and artifact security scans.
Other paths, executable files, symlinks, deletions, renames, and unavailable Git
history select full validation. Manual and reusable release runs always select
full validation. `scripts/ci_preflight.py` owns the selection.

Dependabot checks each ecosystem daily and groups minor and patch updates.
Runtime-line migrations remain separate. Dependabot keeps Node typings on Node 24,
PostgreSQL on 17, and the API image on Python 3.12. Each parallel shard reports its 30 slowest tests
to identify further savings before changing test parallelism.

1. **Claim an issue** with a comment before starting. If you are an agent,
   filter `ready-for-agent`. If the specification lacks required information,
   comment with what is missing and stop. A maintainer changes its label.
2. **Small pull requests against `main`**, `Closes #<n>` in the description, CI
   green.
3. [Update documentation](../CONTRIBUTING.md#documentation) in the same pull request.
4. Complete the architecture checklist. For behavior changes, request an adversarial review.
5. Wait for a maintainer to approve the merge.
