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
`sediment <command> --help` for options and examples. For optional shell
completion, run `sediment completion --help` and choose the example for
your shell. Close the shell to remove completion. If you saved the line
in a profile, remove it before opening a new shell.

## 2. Start a local server

Use two terminals without `SEDIMENT_*` overrides. Start the server in the first.

```bash
sediment --version
sediment server
```

On first use, Sediment downloads PostgreSQL and creates the database.
Wait for `Uvicorn running on` and leave this terminal open.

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
Loopback login saves the operator and `ingest:client` credentials separately.
The demo reads a separate gateway key from the server’s private
`server.env`. If an older server has no `SEDIMENT_INGEST_TOKENS` setting,
restart it to generate scoped keys, then log in again. A blank or repeated
setting stops startup. Use `{}` to disable named credentials, including
the demo gateway key. Team enrollment grants only `ingest:client`.

With a custom `sediment server --root`, pipe that server's operator token
to the `sediment login --with-token --server` command printed at startup.
If you used `--port 0`, replace `PORT` with the assigned port in the server
log. Before the demo, pipe the same root's `SEDIMENT_API_BEARER_TOKEN`
to `sediment login --capture --with-token --server <url>`. Set
`SEDIMENT_GATEWAY_INGEST_TOKEN` for the demo process to the `gateway`
entry's `token` in that root's `SEDIMENT_INGEST_TOKENS`. Keep these values
out of command arguments and shell history.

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

Run `sediment demo` again. Both receipts indicate duplicates, so the counts
stay the same. The demo leaves agent settings unchanged.

If `sediment facts` shows a different inventory, check `SEDIMENT_DATABASE_URL`.
That variable and `--database-url` select direct PostgreSQL access for
`SEDIMENT_ORG_ID`. Remove the option and unset the variable to use the API.

## Stop or start capturing

Leave the server running to [connect your agent](capture/local.md) on
this machine. For a shared installation, [deploy Sediment](operate/deploy.md)
and [enroll your team](capture/team.md) instead — do not treat this local
operator login as team capture access.

To stop the API and PostgreSQL, press Ctrl+C in the first terminal.
Restart with `sediment server` to reuse the database, credentials and Git
Mirror under `~/.sediment/server`.
