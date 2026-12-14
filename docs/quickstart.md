# Quickstart

Run a local server and verify synthetic capture in a scratch repository.
For a shared deployment, follow [Deploy Sediment on EC2](operate/deploy-ec2.md).

## 0. Check the prerequisites

Use a supported macOS release with Homebrew, or a supported Debian or Ubuntu
release. Run the installer as your normal user. Debian and Ubuntu require
`sudo` access to install host packages. Git and `curl` must be on PATH.

## 1. Install the CLI

```bash
curl -fsSL https://sediment.so/install.sh | sh
```

The installer installs `sediment-cli` from PyPI in an isolated tool environment
with Python 3.12. It installs `uv` if needed, plus the maintained host libraries
that the local PostgreSQL server needs.

To install from PyPI yourself, first install the host libraries:
`libpq` and `openssl@3` with Homebrew, or `git ca-certificates libpq5 libxml2 libzstd1 liblz4-1 zlib1g` with `apt-get`. Then, with
Python 3.12, run `pipx install sediment-cli` or `uv tool install sediment-cli`.
Inside a virtual environment, `pip install sediment-cli` also works.

If a coding agent helps you run Sediment or install capture, give it the output
of `sediment guide` for guidance that matches the installed release.

If the installer prints an `export PATH=...` instruction, run it in this
terminal before continuing. Repeat the same instruction in each terminal where
you run `sediment`.

Verify:

```bash
sediment --help >/dev/null && echo "sediment ok"
```

```text
sediment ok
```

## 2. Start a local server

In the terminal that you used for installation, run:

```bash
sediment server
```

The command downloads PostgreSQL on first use, creates the database, and starts
the API. It keeps the database, credentials, and mirror under
`~/.sediment/server`.

Keep this terminal open. When the server reports `Application startup complete.`,
open a second terminal. If installation printed a PATH instruction, repeat it
in this terminal. Then verify the server:

```bash
curl -sf http://127.0.0.1:8000/health
```

```text
{"status":"ok","version":"0.8.0"}
```

If the health check fails, read the error in the server terminal. PostgreSQL
startup logs live in `~/.sediment/server/postgres.log`.

When you finish the tutorial, press Ctrl+C in the server terminal to stop both
the API and its database. Running `sediment server` again reuses the stored data
and credentials.

Continue in the second terminal.

## 3. Log in

```bash
sediment login http://127.0.0.1:8000
```

```text
using the token from ~/.sediment/server/server.env
✓ logged in to http://127.0.0.1:8000 (org default)
```

The loopback login verifies and stores both generated credentials: the operator
credential for reading Facts and the ingest credential for capture. `install`
puts only the ingest credential in agent configuration. For remote deployments
and named ingest identities, follow [Configure local capture](capture/local-capture.md).

`error: is the server running?` means step 2's verification never passed.

## 4. Install capture in a scratch repository

Use an unused directory for the scratch repository:

```bash
mkdir "$HOME/sediment-quickstart" &&
  cd "$HOME/sediment-quickstart" &&
  git init -q &&
  sediment install .
```

`install` adds repository git hooks, user-level hooks for detected agents, and
an environment file. For pi, first meet the requirements in
[Capture pi work](capture/agents/pi.md#before-you-begin).

Verify:

```bash
sediment doctor . && echo "doctor exit 0"
```

After the configuration checks, a successful run ends with:

```text
doctor exit 0
```

Rows depend on the installed agents. Resolve any `FAIL` result before continuing.

## 5. Verify the Git hook

Use this synthetic identity only for the isolated local demo. For real
repositories, [configure the forge identity](capture/local-capture.md#identify-the-repository).
Create a Session marker and verify the `post-commit` hook.

```bash
git config sediment.repo acme/quickstart
git config sediment.repositoryProvider github
git config sediment.repositoryHost github.example.com
git config sediment.repositoryId 1
printf '{"session_id":"quickstart","cwd":"%s"}\n' "$PWD" | sediment mark --tool claude-code
git -c user.name=sediment -c user.email=quickstart@example.com \
  commit -q --allow-empty -m "sediment quickstart"
tail -n 5 ~/.sediment/attribution.log
```

Require an `observation-delivered` entry with `delivery_status=acknowledged`
(or `delivery_status=queued` when `SEDIMENT_DELIVERY_DIR` is enabled). A queued event still needs [replay](capture/local-capture.md#preserve-prepared-payloads-through-outages) to reach `POST /v1/events`.

## 6. Verify server capture

`demo` posts one synthetic inference call and one Developer decision through
the same ingest routes that clients use. It then prints the Fact counts:

```bash
sediment demo
```

Require `inference_calls` and `developer_decisions` to each have at least one
row. A successful run ends with:

```text
These are synthetic facts, not your agent's. They prove the ingest path works end to end.
```

Repeating the demo retains the same Facts through database deduplication.

## Clean up the demo

```bash
cd "$HOME"
sediment uninstall "$HOME/sediment-quickstart" && rm -rf "$HOME/sediment-quickstart"
```

That leaves the local server's data. To remove it, press Ctrl+C in the server
terminal. Then run this command, which deletes the local database, credentials,
logs, downloaded PostgreSQL binaries, and mirror:

```bash
rm -rf ~/.sediment/server
```

## Next steps

- [Configure your agent](capture/agent-integrations.md) to capture real work.
  Follow its install, environment, restart, and Session verification steps.
- [Deploy Sediment on EC2](operate/deploy-ec2.md) to run it for a team. If you
  already run PostgreSQL and HTTPS, [deploy on your own host](operate/deploy.md)
  instead. Then [enroll your team](operate/run-pilot.md).
