# Capture work on one machine

Review [what leaves your machine](../architecture.md#privacy-boundaries-and-ceilings)
before installing hooks. Agent settings apply across repositories. Even with
transcripts off, tool arguments can include code.

## Compare integrations

| Agent | Decisions | Commit markers | Gateway calls | Optional Edit observations |
| --- | --- | --- | --- | --- |
| [Claude Code](#claude-code) | Accept and reject | Yes | Yes | Yes |
| [Codex](#codex) | Accept and reject | Yes | Yes | Per authored file |
| [Cursor](#cursor) | Implicit accepts | Yes | No | No |
| [pi](#pi) | Implicit accepts | Yes | Yes | Yes |
| [Copilot Chat](#github-copilot-chat) | Accept, reject and retention | No | No | No |

Agents count different actions. Compare decisions within one agent. For
Copilot Chat, go to [telemetry setup](#github-copilot-chat). For a fleet,
see [team enrollment](team.md).

## Install the CLI

**After the [quickstart](../quickstart.md)**, keep the server running and
[skip to repository setup](#identify-the-repository).

For a **team server**, get the HTTPS origin, version and machine token from
your operator. On macOS or Linux with Git and curl:

```bash
curl -fsSL https://sediment.so/install.sh | \
  sh -s -- --capture-only --version '<deployment version>'
```

Follow any `PATH` instructions. Clear stale `SEDIMENT_URL` and
`SEDIMENT_INGEST_TOKEN` overrides. Check the version, then log in with the
server origin and enter the token at the prompt.

```bash
sediment --version
sediment login https://sediment-api.example.com --capture
```

After `capture credential enrolled for`, confirm the server and organization.
Login saves the token in `~/.sediment/config.json` (mode `0600`) and
preserves any operator login. If `SEDIMENT_URL` selects another server,
login warns on stderr. Unset the variable before continuing. If your script
closes stderr, login still saves the token but you won't see the warning.

For unattended setup, supply the URL and
pipe one token from your secret manager to
`sediment login --capture --with-token --server HTTPS_URL`.
Keep tokens out of command arguments.

## Identify the repository

Use the numeric `id` from the GitHub repository API, for example
`gh api repos/owner/repo --jq .id`. In each checkout, substitute the ID
and forge host. Never infer IDs from names or history.

```bash
git config --local sediment.repositoryProvider github
git config --local sediment.repositoryHost github.com
git config --local sediment.repositoryId '<numeric repository ID>'
git config --get-regexp '^sediment\.repository'
```

Check all three settings. Match `sediment.repositoryHost` to the operator's
`SEDIMENT_GITHUB_HOST`. Without a recognizable origin, also set
`git config sediment.repo owner/repo`.

## Install capture

Start and close each agent once so Sediment can detect it. Replace `alice`
with your developer ID. For Codex, add `--codex-profile sediment`, or
`--codex-profile gateway` for managed routing. Add
[`--transcripts`](#opt-in-to-transcript-capture) only with consent.

```bash
sediment install --user-id alice .
. "$HOME/.sediment/env.sh"
sediment doctor .
```

Fix every `FAIL`. Check the `repository` line for missing identity settings
and the `delivery` line for blocked requests. Start your agent from this
shell. A setup check alone cannot verify [stored evidence](#verify-capture).

After moving the CLI, reinstall with the
[same options](../reference/cli.md#sediment-install).
Omitting `--user-id` clears the ID.

## What the installer changes

Sediment updates shell profiles, private environment files, agent settings
and `post-commit`. Non-shell hooks need the printed command added manually.
The hook preserves the prior exit status. Even read-only tools can mark
Sessions. The next commit submits pending markers regardless of who commits.
[Attribution](../architecture.md#attribution) estimates which calls
contributed code.

### Claude Code

Start `claude` in the checkout. Restart existing Sessions to load telemetry
that supplies file paths. `PostToolUse` in `~/.claude/settings.json` marks
edits, writes, notebook edits and Bash. With transcripts, pre-edit snapshots
help count external changes, including formatter edits. Sediment can also
record Rejected edits and Retry linkages.

### Codex

Use the same profile for install and launch. Choose a fresh name if it
already has unrelated telemetry. Profiles under `CODEX_HOME` (default
`~/.codex`) hold tokens — keep them private and reinstall after rotation.

In Codex CLI 0.153.4+, run `codex --profile sediment -C .`, review and trust
Sediment in `/hooks`, then test `apply_patch`. Every `PostToolUse` can mark
a Session. Interactive rejections can go unreported. Transcript extraction
skips delete-only patches. When Codex runs `apply_patch` through
`exec_command` (Codex CLI 0.179.0+), [`/v1/logs`](../reference/api.md#post-v1logs)
pairs split `codex.tool_decision` and `codex.tool_result` exports in either
order inside a bounded, short-lived in-memory buffer (15 minutes, per API
process, isolated by credential and Session) while ignoring non-edit commands.

### Cursor

Quit Cursor, then run `cursor .`. Hooks in `~/.cursor/hooks.json` read
`env.sh`. With `--no-env`, supply the endpoint and token to Cursor. A
successful Agent `Write` records an implicit accept. Failed writes and
accepted Tab edits only mark the Session. Use the conversation ID to verify it.

When the hook needs workspace roots to locate an edit, it checks distinct
paths in the order Cursor supplies them. An invalid root stops the search.
If the roots point to different repositories, the hook skips the Session mark.

### pi

Use pi 0.84.1+ with Node 24.5–24.x or 22.20–22.x. Check the extension in
`~/.pi/agent/settings.json`. Run `pi` or, for a managed gateway,
`pi --provider sediment --model '<model ID>'`. Successful and failed `edit`
and `write` calls mark Sessions.
[Transcript extraction](../../shims/pi/README.md#opt-in-to-edit-observations)
runs at shutdown. Keep fork parents beside transcripts. The first
observation wins.

### GitHub Copilot Chat

Configure [VS Code telemetry](https://code.visualstudio.com/docs/agents/guides/monitoring-agents)
or a collector manually. Send authenticated OTLP HTTP/JSON logs to
[`/v1/logs`](../reference/api.md#post-v1logs) with edit feedback, inline
completion and edit survival events. Traces alone lack decisions. Copilot
CLI is unsupported. [Verify decision counts](#verify-capture).

## Opt in to transcript capture

`--transcripts` sends applied text and observed file contents at Session end.
Reinstall with the flag, reload `env.sh` and restart the agent. With `--no-env`,
supply `SEDIMENT_OTLP_ENDPOINT` and `SEDIMENT_INGEST_TOKEN`, plus
`SEDIMENT_PI_TRANSCRIPTS=1` for pi. Full model exchanges require
[gateway routing](team.md#distribute-gateway-routing).

## Verify capture

On a scratch branch, ask the agent to create a small file. End the Session.
For agents with commit markers, commit the file and check
`tail -n 20 ~/.sediment/attribution.log`.

- **Commit** — Match the Session ID from `mark` and the commit SHA to
  `observation-delivered` with `"delivery_status": "acknowledged"`.
  Queued entries need [replay](#preserve-prepared-payloads-through-outages).
- **Decision** — Wait for telemetry to flush. A capture token can't read
  Facts. Give the operator the Session ID and SHA to check the
  [Session timeline](../reference/api.md#get-querysessionsession_id).

With a local operator login, verify Codex, Cursor or pi while the test
commit is still `HEAD`:

```bash
sediment doctor . --agent codex --session-id '<session_id>'
```

Expect a decision and an observation for `HEAD`. For Codex or pi, add
`--transcripts` or `--inference-calls` if enabled. For Claude Code or
Copilot Chat, send the operator the Session ID after an isolated edit. With
a local operator login and database access, you can also compare
`developer_decisions` in `sediment facts` before and after. Counts alone
can't identify a Session.

## Repair or recover capture

If a stamp fails, pause commits. Check connectivity and repository identity.
Missing Git settings fall back to `SEDIMENT_REPOSITORY_PROVIDER`,
`SEDIMENT_REPOSITORY_HOST` and `SEDIMENT_REPOSITORY_ID`. Invalid or
incomplete identity blocks delivery.

Run `sediment stamp` only if `git rev-parse HEAD` matches the logged SHA.
Recover pending stamps before upgrading all worktrees together. Older
clients can erase newer markers.

### Recover transcript pairs

If extraction missed Session end, set `SID` and `FILE` to the Session ID
and transcript path. Use `claude-code` or `pi`.

```bash
printf '{"session_id":"%s","transcript_path":"%s"}' "$SID" "$FILE" \
  | sediment transcript --agent claude-code
```

Reruns deduplicate Facts. The extractor reads current files, so later edits
can lower retention.

### Preserve prepared payloads through outages

With consent, set `SEDIMENT_DELIVERY_DIR` to the same absolute path for
sender and worker. Let the sender create the private directory on persistent
encrypted storage. Queued payloads can contain credentials and code. This
buffer covers commit observations, pi decisions, transcripts and LiteLLM
callbacks across local restarts and bounded API outages. Native vendor OTLP
telemetry (Codex, Claude Code and Copilot Chat), Cursor hooks and webhooks do
not use `SEDIMENT_DELIVERY_DIR`; verify them separately. Because cross-batch
Codex `exec_command` `apply_patch` pairing stays in process-local memory on the
receiving API worker, an API restart, a gap past its 15-minute window, or
routing split exports to different API workers drops the split pair; once
paired and stored, PostgreSQL deduplicates redeliveries.

- Run `sediment delivery replay --watch` as the sender under a supervisor.
  In a foreground test, press Ctrl+C to stop after the current request.
  LiteLLM runs its own worker. Refresh worker credentials after rotation.
- Replay retries brief conflicts with status checks for up to two seconds.
  If it reports `worker_busy`, another worker owns the buffer. If it reports
  `storage_busy`, retry after the competing operation finishes.
- Check `pending`, `blocked` and `worker_running` in the JSON from
  `sediment delivery status`. If `sediment doctor` shows `best_effort`,
  buffering is disabled. If the buffer reports a storage error, repair
  directory access. For blocked entries, fix credentials or API errors,
  stop the worker and run `sediment delivery replay --retry-blocked` until
  none remain. Restart the worker.
- Before upgrading, drain with the old CLI and stop replay. Use a new
  directory when moving from buffer version 1 to 2.

Full buffers reject new payloads at 2,048 entries or 256 MiB. Each entry
holds up to 8 MiB and expires after 24 hours. Retries back off up to 60
seconds. Content-free receipts last up to seven days.

## Uninstall capture

Run `sediment uninstall /path/to/repo` in each clone. Add `--agents` to
remove user hooks, environment files and managed Codex telemetry **across
all repositories**. Use the CLI that registered pi. Remove only Sediment's
blocks from skipped profiles, clear manual settings and restart agents.
`logout` alone leaves hooks and their tokens active.
