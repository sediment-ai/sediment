# Capture work on one machine

Agree on the [privacy boundaries](../architecture.md#privacy-boundaries-and-ceilings)
before you install hooks. Even with transcripts off, tool arguments can contain code.
For managed machines, follow [team enrollment](team.md).

## Compare integrations

| Agent | Developer decisions | Commit markers | Gateway calls | Optional Edit observations |
| --- | --- | --- | --- | --- |
| [Claude Code](#claude-code) | Accept and reject | Yes | Yes | Yes |
| [Codex](#codex) | Accept and reject | Yes | Yes | Per authored file |
| [Cursor](#cursor) | Implicit accepts | Yes | No | No |
| [pi](#pi) | Implicit accepts | Yes | Yes | Yes |
| [Copilot Chat](#github-copilot-chat) | Accept, reject and retention | No | No | No |

Agents count different actions. Compare decisions within one Agent harness.
For a new integration, see the [capture client contract](../agents/capture-clients.md).

## Install the CLI

On macOS or Linux, install Git and curl. Start and close each agent once so its
configuration directory exists. If you completed the [quickstart](../quickstart.md),
skip to repository setup. Otherwise use the deployment version, HTTPS origin
and machine capture token supplied by your operator.

```bash
curl -fsSL https://sediment.so/install.sh | \
  sh -s -- --capture-only --version '<deployment version>'
```

Follow the `PATH` instructions, check `sediment --version` against the server and sign in with your capture token.

```bash
sediment login https://sediment-api.example.com --capture
```

Login verifies ingest access and stores the token in `~/.sediment/config.json` with mode `0600`.

## Identify the repository

Before the first commit, get the numeric repository ID from the GitHub repository API. Never derive it from the name or commit history. In each checkout, substitute the verified ID and forge hostname.

```bash
git config --local sediment.repositoryProvider github
git config --local sediment.repositoryHost github.com
git config --local sediment.repositoryId '<numeric repository ID>'
git config --get-regexp '^sediment\.repository'
```

Check all three values. If Git configuration omits a value, `sediment stamp` reads `SEDIMENT_REPOSITORY_PROVIDER`, `SEDIMENT_REPOSITORY_HOST`, or `SEDIMENT_REPOSITORY_ID`. Missing or invalid identity prevents submission.

For GitHub Enterprise, match the operator's `SEDIMENT_GITHUB_HOST`.
Set `git config sediment.repo owner/repo` if Git has no recognizable origin.

## Install capture

In each checkout, replace `alice` with your developer ID. For Codex, include
`--codex-profile sediment`. For approved transcript capture, add `--transcripts`.

```bash
sediment install --user-id alice .
. "$HOME/.sediment/env.sh"
sediment doctor .
```

Resolve every `FAIL` before restarting agents from this shell. Repeat the same
options on reinstall, including after moving the CLI. Omitting the user ID clears it.
See [install options](../reference/cli.md#sediment-install) for managed environments.

## What the installer changes

The installer updates shell profiles, private environment files, user-level agent
settings and the checkout's `post-commit` hook. For non-shell hooks, add the
printed command manually. The hook runs the Attribution stamper and preserves
the prior exit status. It writes no Git notes.

A hooked tool marks a Session in the working tree. The next commit consumes
pending markers even if someone else commits. A marker can reflect a read-only
command. See [Attribution](../architecture.md#attribution).

### Claude Code

Start `claude` in the checkout. The `PostToolUse` entry in `~/.claude/settings.json`
marks edits, writes, notebook edits and all Bash commands. The shell environment
enables OpenTelemetry tool details for path recovery. Restart existing Sessions
to load the variables.

With transcripts enabled, Claude Code also uses pre-edit snapshots to measure
external line changes and can record Rejected edits and Retry linkages.
External changes can come from formatters or other agents.

### Codex

Use `codex --profile sediment -C .` and review the hooks in `/hooks`.
For a managed gateway, use `gateway` for both install and launch.
The profile under `CODEX_HOME` (default `~/.codex`) stores a literal token.
Keep it private and reinstall after rotation. Choose another profile if it
already has unrelated OpenTelemetry settings.

Every `PostToolUse` can mark a Session. Test decisions with `apply_patch`.
An interactive rejection can go unreported. Transcript extraction skips
delete-only patches. This procedure covers Codex CLI 0.153.4.

### Cursor

Quit the desktop app completely, then open the checkout with `cursor .`.
Hooks in `~/.cursor/hooks.json` read `env.sh` directly. If you manage the
environment yourself, supply the endpoint and capture token to Cursor.

Ask Agent to write a file. A successful `Write` records an implicit accept.
A failed write or accepted Tab edit marks only the Session. Use the conversation
ID to check delivery.

### pi

Use pi 0.84.1 or later with Node 24.5+ or 22.20+ on the corresponding release line.
Check the extension path in `~/.pi/agent/settings.json`. Start `pi` or select
the managed provider with `pi --provider sediment --model '<model ID>'`.
Both failed and successful `edit` and `write` calls mark Sessions.

With `SEDIMENT_PI_TRANSCRIPTS=1`, extraction runs at shutdown. Keep fork
parents alongside transcripts. On a persistent one-task host, you can set
`SEDIMENT_EXTRACT_ON_SETTLE=1`. The first observed file state wins.

### GitHub Copilot Chat

Configure [Copilot telemetry](https://code.visualstudio.com/docs/agents/guides/monitoring-agents)
or a collector to send authenticated OTLP HTTP/JSON logs to
[the logs endpoint](../reference/api.md#post-v1logs). Include edit feedback,
inline completion and edit survival events. Traces alone lack those decisions.
The installer doesn't configure Copilot Chat. Copilot CLI is outside this integration.

## Opt in to transcript capture

Add `--transcripts` to your install command, reload the environment and restart
the agent. This sends applied text and observed file contents at Session end.
With `--no-env`, supply `SEDIMENT_OTLP_ENDPOINT` and `SEDIMENT_INGEST_TOKEN`
yourself, plus the pi opt-in when applicable. To capture full model exchanges,
ask your operator to [route the agent through a gateway](team.md#distribute-gateway-routing).

## Verify capture

Ask the agent to create a small file on a scratch branch. End the Session,
commit that file and inspect `tail -n 20 ~/.sediment/attribution.log`.
Look for `observation-delivered` and `delivery_status=acknowledged`.
Queued deliveries still need replay.

An operator can check the Session ID from the `mark` entry after telemetry
flushes. A capture login can't read Facts. For Codex, Cursor or pi, substitute
the agent and Session ID in this example.

```bash
sediment doctor . --agent codex --session-id '<session_id>'
```

Include the transcript or inference checks if enabled. For Claude Code and
Copilot Chat, compare `sediment facts` before and after an isolated test.
Look for more Developer decisions. Counts alone can't identify a Session.

## Repair or recover capture

If a stamp failed, compare the logged commit with `git rev-parse HEAD`.
Fix connectivity or repository identity and run `sediment stamp` only if
HEAD still matches. Pause commits and recover pending stamps before upgrades.
Upgrade all worktrees together. Older clients can erase newer markers.

### Recover transcript pairs

If a Claude Code or pi Session ended without running its extractor, run the extractor on the saved transcript. Set `--agent` to `claude-code` or `pi`:

```bash
printf '{"session_id":"%s","transcript_path":"%s"}' "$SID" "$FILE" \
  | sediment transcript --agent claude-code
```

The extractor reads the files in their current state, so later edits can lower the retention score. Rerunning is safe; the database keeps one copy of each Fact.

### Preserve prepared payloads through outages

With participant approval, set `SEDIMENT_DELIVERY_DIR` to the same absolute
persistent path for sender and worker. Let the sender create the private
directory on encrypted storage. Queued bodies can contain credentials and code.

The buffer covers commit observations, pi decisions, transcripts and LiteLLM
callbacks. Native telemetry, Cursor hooks and webhooks need separate checks.
Run `sediment delivery replay --watch` as the sender under a supervisor.
LiteLLM runs its own worker.

Inspect `sediment delivery status`. On `best_effort`, repair directory access.
If entries block, fix the credentials or API, stop the worker and run
`sediment delivery replay --retry-blocked` until the blocked count clears.
Restart the worker. Full buffers reject new payloads. Entries expire after
24 hours. Allow up to 2,048 entries or 256 MiB, with 8 MiB per entry.
The worker backs off up to 60 seconds between retries. Content-free receipts
last up to seven days. Refresh the worker's credentials after rotation.
Before upgrading, drain with the old CLI and stop replay.
Use a fresh directory when moving from a version 1 buffer to version 2.

## Uninstall capture

Run `sediment uninstall /path/to/repo` in each enrolled clone. To remove
user-level hooks, environment files and managed Codex telemetry across all
repositories, include `--agents`. Use the CLI installation that registered pi.
Review skipped profiles for remaining tokens. Remove only Sediment's blocks
from those files. Clear any manually configured environment and restart agents.
Logout alone leaves hooks and their credentials in place.
