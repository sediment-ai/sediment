# Help operators and developers use Sediment
For a shared deployment, install the CLI with `--capture-only` on developer machines.

`sediment guide` reads no configuration and makes no requests. Links target the installed release or `main` for a checkout. Use the [CLI](../reference/cli.md), [API](../reference/api.md) and [schema](../reference/schema.md) references for options, responses and field definitions.

## Read the state before changing it
- Run `sediment --version`. For a shared deployment, compare it with the server's `/health` version. Use the guide from the version you operate.
- Establish the task, server URL, deployment method, server account, and repository. A developer's machine might only send capture to a remote server.
- Use `/health` to check server readiness and `sediment doctor <repo>` to inspect capture. Neither proves that the server received agent evidence.
- Stay within the requested task. Don't start another server, reinstall hooks, upgrade, rotate credentials, quarantine Facts, or remove data as a repair unless that change is authorized. Follow the linked procedure for changes.

## Help an operator
Use the deployment account and its operator shell. API login doesn’t configure database access. Give developers capture credentials only.

| Task | First command | Procedure |
| --- | --- | --- |
| Try a local server | `sediment server` | [Quickstart](../quickstart.md) |
| Deploy a shared server | `docker compose version` | [Deploy Sediment](deploy.md) |
| Enroll a team and connect repository webhooks | `sediment facts` | [Enroll your team](../capture/team.md) |
| Check schema and Fact counts | `sediment db status` | [Monitor the deployment](maintain.md#monitor-the-deployment) |
| Upgrade | `sediment --version` | [Upgrade Sediment](maintain.md#upgrade-sediment) |
| Back up or restore | `sediment db status` | [Back up and restore](maintain.md#back-up-and-restore) |
| Rotate credentials | `sediment --version` | [Rotate credentials](maintain.md#rotate-credentials) |
| Build a Derivation bundle | `sediment derive --help` | [Run derivations](../exports/training-data.md#build-a-bundle) |
| Export training data | `sediment export --help` | [Choose a training export](../exports/training-data.md) |
| Quarantine captured data | `sediment quarantine-log` | [Quarantine captured data](maintain.md#quarantine-captured-data) |
| Tear down a deployment | `sediment --version` | [Tear down the deployment](maintain.md#tear-down-the-deployment) |

For a local server, preserve `~/.sediment/server` across restarts and upgrades.
For a shared deployment, use the existing supervisor. Back up before migrations.

## Help a developer
Only on request, sign in with the supplied capture token. Installation changes repository hooks, agent settings, and shell profiles.

| Task | First command | Procedure |
| --- | --- | --- |
| Enroll with a shared server | `sediment login <url> --capture` | [Configure local capture](../capture/local.md) |
| Install repository and agent capture | `sediment install <repo>` | [Install capture](../capture/local.md#install-capture) |
| Select agent setup and verify delivery | `sediment doctor <repo>` | [Choose an agent integration](../capture/local.md) |
| Check buffered delivery | `sediment delivery status` | [Preserve prepared payloads through outages](../capture/local.md#preserve-prepared-payloads-through-outages) |
| Inspect evidence for a pushed commit | `sediment commit <full commit SHA>` | [Measure agent work](measure-agent-work.md) |
| Remove capture | `sediment uninstall <repo>` | [Uninstall capture](../capture/local.md#uninstall-capture) |

Default `doctor` checks configuration and contacts the server. It changes nothing on disk. Only `FAIL` lines make it exit 1. A sandbox network restriction or an unloaded capture environment can explain a failure. Use the agent procedure's Session checks to verify delivery. `commit` requires an operator credential; `no attributions` before the push and observations reach the server isn't a failure.

## Preserve capture while doing repository work
- Leave the marked `sediment-attribution` `post-commit` Git hook block in place. Don't bypass hooks or change `core.hooksPath`. If hook files are tracked, leave Sediment's uncommitted block for the developer; don't commit, stash, or revert it incidentally.
- Keep the `sediment` executable at its installed path. Hooks use that absolute path; source installs also depend on their checkout and virtual environment.
- Preserve the `sediment env` blocks in shell profiles and Sediment's entries in Claude Code settings, Codex hooks and profiles, Cursor hooks, and pi settings. User-level agent hooks apply across repositories.
- Read hook output. Sediment commands end in `|| true`, so they never fail a commit. The marked block keeps the hook's previous exit status. Commands after the block still run. A zero status alone doesn't prove that capture succeeded.

[What the installer changes](../capture/local.md#what-the-installer-changes) describes the hooks. [Roll out managed capture](../capture/team.md) covers system settings, gateways, and fleet installation.

## Remove capture within its installation scope
- `uninstall <repo>` removes that repository's Sediment hook blocks (including any legacy `prepare-commit-msg` or `pre-push` blocks). Require `removed git hooks from` in its output; a silent exit can mean that the path isn't a Git repository.
- `uninstall <repo> --agents` also removes user-level agent hooks, including pi, environment files, shell blocks, and verified Codex telemetry blocks. These user-level removals affect capture across repositories. The command doesn't remove Claude Code managed settings, fleet Git templates, or externally distributed environment settings. Follow [Remove managed capture](../capture/team.md#remove-managed-capture) for those installations. Report skipped files; don't claim complete removal.
- `logout` removes stored CLI credentials, but environment files retain their ingest token and hooks keep running. It doesn't stop capture.
- Neither uninstall form removes `~/.sediment/` or already-submitted Facts. Restart running agents so they stop using the earlier environment.

## Keep credentials and captured content private
Don't print credentials, paste them into chat, or commit them. Credential locations include `~/.sediment/config.json`, `~/.sediment/env.sh`, the Fish `sediment.fish` file, Codex telemetry profiles, and server environment files. Custom server roots, shell profiles, and service settings can hold them too. Don't dump the process environment: it can contain `SEDIMENT_INGEST_TOKEN`, `OTEL_EXPORTER_OTLP_HEADERS`, database passwords, and gateway credentials. Follow [Secure a deployment](security.md) when handling secrets.

Review [capture privacy boundaries](../architecture.md#privacy-boundaries-and-ceilings) before enabling telemetry, transcripts or gateway capture. Even decision telemetry can contain code.
