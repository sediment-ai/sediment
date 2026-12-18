# Help operators and developers use Sediment

`sediment guide` prints this guide offline. Links follow the installed release
or `main` for a checkout. See the [CLI](../reference/cli.md),
[API](../reference/api.md) and [schema](../reference/schema.md) references.

## Read the state before changing it

1. Confirm the requested task, repository, server URL, deployment method
   and account. A developer may only send data to a remote server.
2. Compare `sediment --version` with `/health`. Run `sediment doctor <repo>`
   to check hooks and connectivity. Neither proves delivery.
3. Change only what the user authorized. Don't start another server,
   reinstall hooks, upgrade, rotate credentials, quarantine Facts or
   remove data as an incidental repair.

## Help an operator

Use the deployment account and existing supervisor. Preserve
`~/.sediment/server` across restarts. Back up before migrations.

| Task | Procedure |
| --- | --- |
| Start a server | [Local demo](../quickstart.md) or [shared deployment](deploy.md) |
| Connect machines, webhooks and gateways | [Team enrollment](../capture/team.md) |
| Check schema and counts | [Monitor](maintain.md#monitor-the-deployment) with `sediment db status` and `sediment facts` |
| Investigate evidence | [Inspect a commit or compare outcomes](measure-agent-work.md) |
| Prepare training data | [Build a bundle](../exports/training-data.md#build-a-bundle) and [export rows](../exports/training-data.md) |
| Maintain a deployment | [Back up and restore](maintain.md#back-up-and-restore), [upgrade](maintain.md#upgrade-sediment) or [rotate credentials](maintain.md#rotate-credentials) |
| Exclude data or remove a server | [Quarantine](maintain.md#quarantine-captured-data) or [tear down](maintain.md#tear-down-the-deployment) |

`sediment login` supplies API access. Database work requires the
[operator shell](deploy.md#set-up-an-operator-shell). `sediment facts` uses
PostgreSQL directly with `--database-url` or `SEDIMENT_DATABASE_URL`.
For `sediment commit <full SHA>`, check Push and observation delivery
before interpreting `no attributions`.

## Help a developer

- On request, [install the CLI](../capture/local.md#install-the-cli) with
  `--capture-only` for a shared server. Use `sediment login <url> --capture`.
  Give each machine only its own token.
- [Installing capture](../capture/local.md#install-capture) changes repository
  hooks, agent settings and shell profiles. Check [privacy boundaries](../architecture.md#privacy-boundaries-and-ceilings)
  first. Decision telemetry can contain code.
- Default `doctor` checks are read-only. Only `FAIL` causes exit 1. Check
  sandbox network access and the loaded environment before changing settings.
- [Verify delivery](../capture/local.md#verify-capture). Capture credentials
  can't read Facts. For queued data, check [`sediment delivery status`](../capture/local.md#preserve-prepared-payloads-through-outages).

## Preserve capture while doing repository work

- Leave `core.hooksPath` and the `sediment-attribution` block in `post-commit`
  intact. Never bypass hooks. If tracked, leave uncommitted hook edits out
  of commits, stashes and reverts.
- Keep the installed executable at its absolute path. Source installs also
  depend on the checkout and virtual environment.
- Preserve `sediment env` blocks and [agent settings](../capture/local.md#what-the-installer-changes)
  across repositories.
- Read hook output. `|| true` lets a commit succeed even when capture fails.
  The block preserves the prior status and later commands still run.

## Remove capture within its installation scope

- [`sediment uninstall <repo>`](../capture/local.md#uninstall-capture) removes
  Sediment's Git blocks, including legacy `prepare-commit-msg` and `pre-push`.
  Confirm `removed git hooks from`. A silent exit can mean an invalid repository.
- `--agents` also removes user hooks, pi registration, environment files,
  shell blocks and verified Codex telemetry across repositories. Report
  skipped files. Remove [managed settings and templates](../capture/team.md#remove-managed-capture)
  separately.
- Restart agents. Uninstall keeps `~/.sediment/` and submitted Facts.
  `logout` clears CLI credentials but leaves capture running.

## Keep credentials and captured content private

Never print, paste or commit secrets. Don't dump the process environment.
[Protect credentials](security.md) in `~/.sediment/config.json`, `env.sh`, `sediment.fish`, shell profiles,
Codex profiles, server roots and service settings. They can contain tokens,
authorization headers, database passwords and gateway keys.
