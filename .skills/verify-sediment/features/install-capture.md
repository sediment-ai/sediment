# Install capture

Install wires a git repository and this machine for capture: repository git
hooks, detected agent hooks, and an environment file. Doctor checks that
configuration.

## Sub-features

- `install-repo` adds Sediment git hooks to a repository.
- `install-env` writes capture environment configuration for the logged-in server.
- `doctor-machine` checks attribution and server health on this machine.
- `doctor-repo` checks per-repository hooks when given a repo path.
- `stamp` sends pending Session markers as Session-to-commit observations.
- `uninstall-repo` removes per-repo hooks.

## How to get to it (user POV)

- Run `sediment install .` inside a git repository after `sediment login`.
- Run `sediment doctor` for machine checks, or `sediment doctor <repo>` for repo checks.
- Run `sediment uninstall <repo>` to remove per-repo hooks.

## Driving it with verify-sediment

Preconditions:

- Launch, Doctor, and Login have passed for this run.
- A disposable directory is available under `$SEDIMENT_VERIFY_HOME`.

- **Isolate the shell.** From the checkout root, start a clean shell for
  all remaining steps. This excludes inherited Codex and Git overrides.

  ```bash
  env -i PATH="$PATH" HOME="${SEDIMENT_VERIFY_HOME:?}" \
    SEDIMENT_VERIFY_RUN_DIR="${SEDIMENT_VERIFY_RUN_DIR:?}" \
    SEDIMENT_VERIFY_LOG="${SEDIMENT_VERIFY_LOG:?}" \
    SEDIMENT_VERIFY_EVIDENCE="${SEDIMENT_VERIFY_EVIDENCE:?}" \
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null bash --noprofile --norc
  ```

- **Scratch repo.** Use a synthetic Repository identity and no remote.
  Stop before installation unless Git resolves hooks inside the scratch repo.

  ```bash
  set -eu
  cli=.skills/verify-sediment/bin/cli
  repo="$HOME/scratch"
  mkdir "$repo"
  git init -q --template= "$repo"
  hooks=$(git -C "$repo" rev-parse --path-format=absolute --git-path hooks)
  test "$hooks" = "$(cd "$repo" && pwd -P)/.git/hooks"
  git -C "$repo" config sediment.repo acme/billing
  git -C "$repo" config sediment.repositoryProvider github
  git -C "$repo" config sediment.repositoryHost github.com
  git -C "$repo" config sediment.repositoryId 101
  ```

- **Install and check.** Require exit 0, a current post-commit hook and a
  reachable server. Keep the generated environment private.

  ```bash
  "$cli" -- install "$repo"
  test -x "$hooks/post-commit"
  test -s "$HOME/.sediment/env.sh"
  "$cli" -- doctor "$repo"
  ```

- **Mark and commit.** Confirm the pending Session before committing.

  ```bash
  marker="$repo/.git/sediment-sessions"
  printf '{"session_id":"verify-stamp","cwd":"%s"}\n' "$repo" | "$cli" -- mark --tool codex
  grep -F verify-stamp "$marker"
  git -C "$repo" -c user.name=Verify -c user.email=verify@example.invalid \
    commit --allow-empty -m verify
  sha=$(git -C "$repo" rev-parse HEAD)
  test ! -e "$marker"
  ```

- **Verify delivery.** Require HTTP 200 for `POST /v1/events` and one stored
  `session_commit_observations` Fact in the corresponding batch log.
  The commit read must show the full HEAD SHA, `acme/billing` (GitHub ID
  `101`) and `observed Session: verify-stamp`.

  ```bash
  grep -E 'POST /v1/events|events_received' "$SEDIMENT_VERIFY_LOG"
  "$cli" -- commit "$sha" --repository-provider github --repository-host github.com --repository-id 101
  ```

- **Proof and cleanup.** Save the transcripts and matching log lines under
  `$SEDIMENT_VERIFY_EVIDENCE/install-capture/`. Run `"$cli" -- uninstall "$repo"`
  and exit that shell before server cleanup.

## Gotchas

- `stamp` can exit 0 on failure. A buffered enqueue can clear markers before
  HTTP delivery. Require the server read even when the marker disappears.
- Doctor rows depend on which agents are installed on the machine. Absent agents are skips, not failures; a `FAIL` must be fixed.
- Install needs a prior login so the env file points at the verify server URL.
- Do not install into the Sediment checkout under test; use the scratch path under the verify `HOME`.
- Pi has extra prerequisites (`docs/capture/local.md#pi`); skip pi-specific proof when those are unmet and record the skip.
