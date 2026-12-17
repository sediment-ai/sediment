# Quickstart

In about five minutes, send a synthetic model exchange and a Developer decision
to your own server. You can do this without changing any agent or Git hooks.

## 1. Install the CLI

Use macOS with Homebrew or Debian or Ubuntu with sudo access. Install Git
and curl first. Run the installer as your normal user.

```bash
curl -fsSL https://sediment.so/install.sh | sh
```

The installer installs `sediment-cli` from PyPI in an isolated tool environment
with Python 3.12. It installs `uv` if needed, plus the maintained host libraries
that the local PostgreSQL server needs.

Follow any PATH instruction in each terminal. Check the installed release
with `sediment --version`.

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
{"status":"ok","version":"1.1.0"}
```

If the health check fails, read the error in the server terminal. PostgreSQL
startup logs live in `~/.sediment/server/postgres.log`.

## 3. Log in

```bash
sediment login http://127.0.0.1:8000
```

The CLI reads both credentials from `~/.sediment/server/server.env`.
Look for `logged in to http://127.0.0.1:8000 (org default)`.

## 4. Verify ingest

```bash
sediment demo
sediment facts
```

The demo prints `posted 1 inference call and 1 decision as session sediment-demo`.
On a fresh server, look for these counts in the second command's output.

```text
table                  total  visible
sessions                   1        -
inference_calls            1        1
developer_decisions        1        1
```

Run `sediment demo` again. The counts stay the same because the database
recognizes the same Facts. This verifies ingest. Your agent still needs setup.

## Stop or start capturing

Press Ctrl+C in the first terminal to stop the API and PostgreSQL. Starting
`sediment server` again reuses the same database and credentials.

To try real work, leave the server running and [configure local capture](capture/local.md).
For a shared installation, [deploy Sediment](operate/deploy.md) and
[enroll your team](capture/team.md).
