# Quickstart

Store a synthetic model call and decision in about five minutes without
changing agent or Git hooks. If you have a team server,
[connect your agent](capture/local.md) instead.

## 1. Install the CLI

Install Git and curl first. On macOS, you'll need Homebrew. On Debian or
Ubuntu, you'll need sudo access. Run the installer as your normal user.

```bash
curl -fsSL https://sediment.so/install.sh | sh
```

The installer sets up `uv`, Python 3.12, the CLI and PostgreSQL libraries.
Follow any `PATH` instructions in both terminals.

Run `sediment --help` for a list of commands by task. Use
`sediment <command> --help` for options and examples.

## 2. Start a local server

Use two terminals without `SEDIMENT_*` overrides. Start the server in the first.

```bash
sediment --version
sediment server
```

On first use, Sediment downloads PostgreSQL and creates the database.
Wait for `Application startup complete.` and leave this terminal open.

Run the remaining commands in the second terminal. Check the API first.

```bash
curl -fsS http://127.0.0.1:8000/health
```

Expect `"status":"ok"` and your version. If the check fails, read the
first terminal's error and `~/.sediment/server/postgres.log`.

## 3. Log in

```bash
sediment login http://127.0.0.1:8000
```

Login reads the operator and capture tokens from
`~/.sediment/server/server.env` and reports
`logged in to http://127.0.0.1:8000 (org default)`.
This local demo grants both. Team enrollment gives capture only.

## 4. Verify ingest

```bash
sediment demo
sediment facts
```

The demo stores and checks Session `sediment-demo`. On a fresh server,
`facts` shows these totals.

```text
table                  total  visible
sessions                   1        -
inference_calls            1        1
developer_decisions        1        1
```

Run `sediment demo` again. Counts stay the same because Sediment recognizes duplicates.

## Stop or start capturing

Leave the server running to [connect your agent](capture/local.md) on
this machine. For a shared installation, [deploy Sediment](operate/deploy.md)
and [enroll your team](capture/team.md) instead — do not treat this local
operator login as team capture access.

To stop the API and PostgreSQL, press Ctrl+C in the first terminal.
Restart with `sediment server` to reuse the database, credentials and Git
Mirror under `~/.sediment/server`.
