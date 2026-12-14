# Configure local capture

Connect one macOS or Linux machine to a shared deployment. For fleets, use [managed capture](managed-capture.md).

## Before you begin

- A macOS or Linux machine with Git and `curl` on `PATH`. The installer refuses native Windows.
- The deployment's HTTPS URL, its Sediment version, and your capture token from the operator. For a local trial, use the [Quickstart](../quickstart.md) instead.
- A git repository
- Claude Code, Codex, Cursor, or pi. Start each agent once so that its configuration directory exists; the installer skips an agent without one.

## Install the CLI

Install the version that the deployment runs:

```bash
curl -fsSL https://sediment.so/install.sh | \
  sh -s -- --capture-only --version '<deployment version>'
```

Follow any `PATH` instructions. Compare `sediment --version` with the server version.

## Connect the CLI

Sign in with your capture token:

```bash
sediment login https://sediment-api.example.com --capture
```

Login verifies ingest access and stores the token in `~/.sediment/config.json` with mode `0600`. For noninteractive login, pipe the token on standard input.

```bash
printf '%s\n' "$SEDIMENT_INGEST_TOKEN" | \
  env -u SEDIMENT_INGEST_TOKEN sediment login \
    https://sediment-api.example.com --capture --with-token
```

Use the deployment's root URL, with no credentials, query, or fragment. Plain HTTP works only for `localhost`, `127.0.0.0/8`, and `[::1]`.

## Identify the repository

Before the first commit, get the numeric repository ID from the GitHub repository API. Never derive it from the name or commit history. In each checkout, substitute the verified ID and forge hostname.

```bash
git config --local sediment.repositoryProvider github
git config --local sediment.repositoryHost github.com
git config --local sediment.repositoryId '<numeric repository ID>'
git config --get-regexp '^sediment\.repository'
```

Check all three values. If Git configuration omits a value, `sediment stamp` reads `SEDIMENT_REPOSITORY_PROVIDER`, `SEDIMENT_REPOSITORY_HOST`, or `SEDIMENT_REPOSITORY_ID`. Missing or invalid identity prevents submission.

If you set `sediment.repositoryHost` to a hostname other than `github.com`, the operator must set `SEDIMENT_GITHUB_HOST` to that same DNS hostname, with no scheme or port. The operator restarts the server before it accepts webhooks. Unset, `SEDIMENT_GITHUB_HOST` defaults to `github.com`. GitHub webhook routes stamp Facts with that setting. They don't read the host from the payload URL. If the hostnames differ, those Facts can't join this checkout's Session-to-commit observations.

## Install capture

Run the installer for each participating repository.

```bash
sediment install --user-id '<developer>' /path/to/repo
. "$HOME/.sediment/env.sh"
```

Installation adds repository and detected agent hooks. It writes endpoint, token, and identity to `~/.sediment/env.sh` and its fish equivalent. Shell profiles load these files.

Repeat `--user-id` on every install. Omitting the flag clears it. Rerun after adding agents.

If either generated environment file is a symbolic link, installation stops without changing the link or its target. Use a regular file, or manage capture variables yourself with `--no-env`.

Quit desktop agents before restarting them from the configured shell. Cursor reads `env.sh` directly.

After moving or replacing the CLI, rerun `sediment install` to refresh absolute paths.

For externally managed environments, pass `--no-env`. Set `SEDIMENT_INGEST_TOKEN` and `SEDIMENT_OTLP_ENDPOINT` in each process, including Cursor. Hooks normalize an origin, `/v1/logs`, or `/v1/events` to `POST /v1/events`.

## Opt in to transcript capture

Transcript capture sends the text that the agent applied and the file's content at Session end, which produces Edit observations. Claude Code also records external line counts, Rejected edits, and Retry linkages. Review [Privacy boundaries and ceilings](../explanation/how-capture-works.md#privacy-boundaries-and-ceilings) before you opt in.

Rerun the installer with your usual flags plus `--transcripts`:

```bash
sediment install --user-id '<developer>' --transcripts /path/to/repo
. "$HOME/.sediment/env.sh"
```

Restart the agents. The installer adds Session-end extractors for Claude Code and Codex, a pre-edit snapshot hook for Claude Code, and the pi opt-in. Each agent guide lists what its extractor supports.

With `--no-env`, set `SEDIMENT_OTLP_ENDPOINT` and `SEDIMENT_INGEST_TOKEN` in the agent's environment, and `SEDIMENT_PI_TRANSCRIPTS=1` for pi.

## Route inference calls through a gateway

If your deployment captures Inference calls, your operator routes agents through its gateway and distributes the gateway URL and client credential, as described in [Distribute gateway routing](managed-capture.md#distribute-gateway-routing). `sediment install` doesn't configure gateway routing, and you don't need a gateway credential.

## Verify capture

1. Check the machine and repository configuration:

   ```bash
   sediment doctor /path/to/repo
   ```

   `doctor` prints `ok`, `FAIL`, or `info` for each check and exits `1` on a failure. It checks configuration, not delivery.

2. Have an agent edit a file, commit the change, and check the attribution log:

   ```bash
   tail -n 20 ~/.sediment/attribution.log
   ```

   After a commit, `post-commit` logs `observation-delivered` with `delivery_status=acknowledged` (direct send) or `delivery_status=queued` (when `SEDIMENT_DELIVERY_DIR` is enabled).

3. To check delivery on the server, also sign in with an operator token. A capture token can't read data:

   ```bash
   sediment login https://sediment-api.example.com
   ```

   Then check the Session with the steps in your agent's guide.

## What the installer changes

### Agent hooks

| Agent | Installed integration |
|---|---|
| [Claude Code](agents/claude-code.md) | A `PostToolUse` entry in `~/.claude/settings.json` |
| [Codex](agents/codex.md) | A hook entry in `~/.codex/hooks.json` |
| [Cursor](agents/cursor.md) | `postToolUse`, `postToolUseFailure`, and `afterTabFileEdit` entries in `~/.cursor/hooks.json` |
| [pi](agents/pi.md) | The bundled extension, registered in `~/.pi/agent/settings.json` |

Each agent hook marks the Session in the repository's Git directory. The tool calls that write a marker differ by agent:

| Agent | Tool calls that mark the Session |
|---|---|
| Claude Code | `Edit`, `MultiEdit`, `Write`, `NotebookEdit`, and every `Bash` call, including read-only commands such as `git status` |
| Codex | Every tool call that triggers `PostToolUse`, because the hook entry has no matcher |
| Cursor | Successful and failed Agent `Write` calls, and accepted Tab edits |
| pi | Every `edit` and `write` call, including failed calls |

A marker records that the Session ran a hooked tool call in that working tree. It doesn't record that the Session changed a file. The next commit in that working tree consumes every pending marker, whoever makes the commit and whatever it changes. A `SessionCommitObservation` Fact can therefore name a Session that only read files, on a commit that a person made later. The Attribution Derivation treats the observed Sessions as candidates and selects a call only when one meets the similarity threshold. [Attribution](../explanation/attribution.md#attribution-sources) explains that selection.

### Git hooks

The zipapp `sediment-hooks.pyz` handles `post-commit` without writing Git notes.

`sediment stamp` sends pending Session markers for `HEAD` as `session_commit_observation` events to `POST /v1/events`. The display name comes from `git config sediment.repo` or `origin`.

Installation appends to shell hooks, including Husky and `core.hooksPath` setups. For non-shell hooks, add the printed command manually. Reinstallation removes obsolete `prepare-commit-msg` and `pre-push` blocks.

The hook preserves the preceding exit status. A successful commit doesn’t prove capture. Check `~/.sediment/attribution.log` for content-free diagnostics.

## Repair or recover capture

### Recover a pending stamp

If `~/.sediment/attribution.log` reports `stamp_busy`, `stamp_delivery_failed`, `stamp_repo_unresolved`, a read or write failure, or interrupted cleanup, compare the recorded commit with the current one:

```bash
tail -n 20 ~/.sediment/attribution.log
git rev-parse HEAD
```

If `HEAD` is still the recorded commit, fix the underlying issue (such as setting `git config sediment.repo owner/repo` or restoring network reachability) and run `sediment stamp`. If `HEAD` moved, don't stamp the pending markers onto the newer commit. [Concurrent marker capture](../explanation/attribution.md#concurrent-marker-capture) explains the recovery boundary.

Before you upgrade the CLI, pause commits in every worktree of the clone and recover any pending stamps. Then upgrade every installed copy together, and restart the agents. An older CLI can erase a newer one's markers.

### Install hooks in an existing clone

A clone that the installer never saw has no `post-commit` hook. Run `sediment install` with your usual flags for that clone, or run `git init` in place on a fleet-provisioned machine to copy the template hook.

### Recover transcript pairs

If a Claude Code or pi Session ended without running its extractor, run the extractor on the saved transcript. Set `--agent` to `claude-code` or `pi`:

```bash
printf '{"session_id":"%s","transcript_path":"%s"}' "$SID" "$FILE" \
  | sediment transcript --agent claude-code
```

The extractor reads the files in their current state, so later edits can lower the retention score. Rerunning is safe; the database keeps one copy of each Fact.

### Preserve prepared payloads through outages

Outages can lose direct sends. With participant approval, set `SEDIMENT_DELIVERY_DIR` to the same absolute persistent path for sender and worker. Let the sender create a private `0700` directory. The SQLite buffer (`delivery.sqlite3`) uses write-ahead logging (WAL). Protect the whole directory on encrypted storage. Prepared bodies can contain unredacted prompts, code, and credentials.

The buffer covers `post-commit` Session-to-commit observations, pi decisions, transcript extraction, and the LiteLLM gateway callback. It doesn't cover Cursor hooks, native Codex telemetry, or forge webhooks.

Before upgrading, drain pending deliveries with the old CLI and stop `sediment delivery replay --watch`. The CLI accepts version 2 buffers only. It leaves version 1 files untouched. After draining a version 1 buffer, set `SEDIMENT_DELIVERY_DIR` to a fresh private directory for both sender and worker. The worker replays gateway and events requests. Native OTLP telemetry goes directly to `/v1/logs`.

1. Run the replay worker under your process supervisor, as the same user and with the same environment as the sender. Skip this step for the LiteLLM callback, which runs its own worker:

   ```bash
   sediment delivery replay --watch
   ```

2. Check the buffer:

   ```bash
   sediment delivery status
   ```

   `sediment doctor` also checks the directory and the worker.

If the directory is unsafe, unavailable, or busy, the sender tries one direct send and logs `best_effort`. Repair the directory, even if that send succeeds.

The worker retries transport errors, HTTP 408, HTTP 429, and server errors, with backoff up to 60 seconds. Other client errors block an entry. To retry blocked entries after you fix the token or upgrade the server, stop the worker, and run:

```bash
sediment delivery replay --retry-blocked
sediment delivery status
```

Each run handles up to 32 entries, so repeat it until `status` shows none blocked. Then restart the worker.

| Limit | Value |
| --- | --- |
| Pending entries | 2,048 |
| Pending payload bytes | 256 MiB |
| One entry | 8 MiB |
| Replay window | 24 hours from enqueue |
| Content-free receipts | 7 days, up to 2,048 |

Full buffers reject incoming payloads without evicting pending entries. Replay performs expiration. Endpoint changes block older entries. Never reuse a buffer across deployments.

## Uninstall capture

To remove capture from one repository, run:

```bash
sediment uninstall /path/to/repo
```

To also remove the user-level agent hooks, the environment files, and the managed Codex telemetry blocks, add `--agents`:

```bash
sediment uninstall /path/to/repo --agents
```

The command removes only Sediment's own entries, and user-level removal affects every repository. Run it with the CLI installation that registered pi, or remove the stale entry from `~/.pi/agent/settings.json`. If you set capture variables yourself, remove them from your shell profiles, and restart the agents.

Uninstall leaves unrelated Codex profile symbolic links alone. If a linked profile contains Sediment's telemetry block, uninstall reports it for manual cleanup without changing the link or its target.

If the command reports a skipped Codex profile, remove only Sediment's telemetry block from that file by hand. Until you do, the profile keeps its token and keeps sending telemetry. If you use several Codex homes, run `uninstall --agents` for each one.
