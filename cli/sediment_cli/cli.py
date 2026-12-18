# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator commands. Only live store operations load deployment settings."""

from __future__ import annotations

import os
import pkgutil
import sys
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

import click
from pydantic import BaseModel, Field

from . import __version__, ui
from . import delivery as buffer
from ._commands import OperatorGroup, flag
from .client import (
    ClientError,
    Identity,
    current_url,
    get_json,
    is_loopback_host,
    maybe_warn_version_skew,
    norm_url,
    post_json,
    probe_me,
    read_config,
    saved_servers,
    validate_response,
    validate_server_url,
    write_config,
)


if TYPE_CHECKING:
    from sediment_core.postgres_roles import RoleNames


_SECTIONS = {
    "Commands": ["server", "login", "demo", "facts", "guide", "logout"],
    "Capture": ["install", "doctor", "uninstall", "stamp", "transcript", "delivery"],
    "Investigate": ["commit", "evidence", "report"],
    "Train": ["derive", "export"],
    "Maintain": [
        "db",
        "mirror-gc",
        "quarantine",
        "quarantine-inference-calls",
        "quarantine-log",
        "release",
    ],
}


class Deferred(click.Command):
    """Click can list and suggest this command without importing its dependencies."""

    def __init__(self, target: str, summary: str, name: str | None = None) -> None:
        self.target = f"sediment_cli.{target}"
        super().__init__(
            name or target.split(":")[-1].replace("_", "-"), short_help=summary
        )


class Menu(OperatorGroup):
    group_class = OperatorGroup

    # Private hook entry points are callable but never offered as corrections.
    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(self.commands.keys() | self.hidden_commands.keys())

    hidden_commands: dict[str, Deferred] = {}

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        command = self.commands.get(cmd_name) or self.hidden_commands.get(cmd_name)
        if isinstance(command, Deferred):
            return pkgutil.resolve_name(command.target)
        return command

    def get_help(self, ctx: click.Context) -> str:
        return ui.style_help(super().get_help(ctx))

    def format_commands(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        sections = _SECTIONS if self is cli else {"Commands": sorted(self.commands)}
        for title, names in sections.items():
            with formatter.section(title):
                rows = [
                    (name, self.commands[name].get_short_help_str(80)) for name in names
                ]
                formatter.write_dl(rows)


def _version(ctx: click.Context, param: click.Parameter, value: bool) -> None:
    if value and not ctx.resilient_parsing:
        print(ui.version_banner(__version__) or f"  sediment {__version__}\n", end="")
        raise SystemExit(0)


@click.group(
    name="sediment",
    cls=Menu,
    commands=[
        Deferred("commit:commit", "Inspect a commit and its CI outcomes"),
        Deferred("evidence:evidence", "Inspect or fetch Session evidence"),
        Deferred("store:derive", "Build a training bundle from live Facts"),
        Deferred("store:export", "Write training data from live Facts or a bundle"),
        Deferred("store:quarantine", "Hide one Fact from derivations"),
        Deferred(
            "store:quarantine_inference_calls", "Preview or apply a bulk Quarantine"
        ),
        Deferred("store:quarantine_log", "Show Quarantine history"),
        Deferred("store:release", "Restore one quarantined Fact"),
        Deferred(
            "mirror_gc:command",
            "Preview expired Mirrors. Use --apply to delete",
            "mirror-gc",
        ),
        Deferred("capture:install", "Set up capture for a Git repository"),
        Deferred("capture:uninstall", "Remove capture hooks from a repository"),
        Deferred("capture:doctor", "Check capture settings or verify one Session"),
        Deferred("capture:stamp", "Resend pending Session markers for HEAD"),
    ],
    context_settings={"help_option_names": ["-h", "--help"]},
    help="""A self-hosted evidence store for coding agents.

    \b
    # Start a local server
    sediment server

    \b
    # In another terminal
    sediment login http://127.0.0.1:8000
    sediment demo
    sediment facts""",
    epilog="Run sediment COMMAND --help for options and examples.",
)
@flag(
    "--version",
    is_eager=True,
    expose_value=False,
    callback=_version,
    help="Show the installed version.",
)
def cli() -> None:
    pass


cli.hidden_commands = {
    "mark": Deferred("capture:mark", ""),
    "cursor-hook": Deferred("capture:cursor_hook", ""),
}


@cli.group(help="Manage database roles and schema")
def db() -> None:
    pass


def _database_url(database_url: str | None) -> str:
    database_url = database_url or os.environ.get("SEDIMENT_DATABASE_URL")
    if not database_url:
        raise ValueError("set SEDIMENT_DATABASE_URL or pass --database-url")
    return database_url


@db.command(
    "upgrade",
    help="upgrade the schema under an advisory lock; as the migrator, also grant and validate the roles",
)
@click.option("--database-url", help="PostgreSQL URL (default: SEDIMENT_DATABASE_URL)")
def cmd_db_upgrade(database_url: str | None) -> None:
    from sediment_core.postgres_migrations import HEAD_REVISION
    from sediment_core.postgres_roles import RoleNames, migrate_database

    roles = RoleNames.from_environment(os.environ)
    if not database_url and os.environ.get("SEDIMENT_MIGRATOR_DATABASE_URL"):
        database_url = _role_url("SEDIMENT_MIGRATOR_DATABASE_URL", roles.migrator)
    if migrate_database(_database_url(database_url), roles):
        print(
            f"database schema upgraded to {HEAD_REVISION}; "
            "grants applied and roles validated"
        )
    else:
        print(f"database schema upgraded to {HEAD_REVISION}")


def _provision(bootstrap: str | None, roles: RoleNames, env: Mapping[str, str]) -> None:
    from sediment_core.postgres_roles import provision_database

    if not bootstrap:
        raise ValueError(
            "set SEDIMENT_BOOTSTRAP_DATABASE_URL for database provisioning"
        )
    for key in _ROLE_PASSWORDS:
        if not env.get(key):
            raise ValueError(f"set {key} for database provisioning")
    provision_database(
        bootstrap,
        roles=roles,
        migrator_password=env["SEDIMENT_MIGRATOR_PASSWORD"],
        runtime_password=env["SEDIMENT_RUNTIME_PASSWORD"],
        operator_password=env["SEDIMENT_OPERATOR_PASSWORD"],
    )


def _role_url(variable: str, role: str) -> str:
    """A configured PostgreSQL URL whose user must be the named role."""
    from sediment_core.postgres_roles import URL_OPTIONS
    from sqlalchemy.engine import make_url

    value = os.environ.get(variable)
    if not value:
        raise ValueError(f"set {variable}")
    try:
        url = make_url(value)
        if url.get_backend_name() != "postgresql" or not url.host or not url.database:
            raise ValueError
    except Exception:
        raise ValueError(
            f"{variable} must name an explicit PostgreSQL host and database"
        ) from None
    if set(url.query) - URL_OPTIONS:
        raise ValueError(f"{variable} may carry only TLS options")
    if url.username != role:
        raise ValueError(f"{variable} must connect as the configured role {role}")
    return value


@db.command(
    "provision",
    help="Read SEDIMENT_BOOTSTRAP_DATABASE_URL, SEDIMENT_MIGRATOR_PASSWORD, SEDIMENT_RUNTIME_PASSWORD, and SEDIMENT_OPERATOR_PASSWORD from the environment. SEDIMENT_MIGRATOR_ROLE, SEDIMENT_RUNTIME_ROLE, and SEDIMENT_OPERATOR_ROLE name the roles. Stop services before provisioning.",
    short_help="provision roles and migrate using isolated bootstrap credentials",
)
@flag("--print-sql", help="Print provisioning SQL without connecting.")
@click.option(
    "--database",
    help="Database for --print-sql. Defaults to the migrator or runtime database.",
)
def cmd_db_provision(database: str | None, print_sql: bool) -> None:
    from sediment_core.postgres_roles import (
        RoleNames,
        administrator_sql,
    )
    from sqlalchemy.engine import make_url

    roles = RoleNames.from_environment(os.environ)
    if print_sql:
        for variable in ("SEDIMENT_MIGRATOR_DATABASE_URL", "SEDIMENT_DATABASE_URL"):
            if not database and os.environ.get(variable):
                try:
                    database = make_url(os.environ[variable]).database
                except Exception:
                    raise ValueError(f"{variable} is not a valid URL") from None
        if not database:
            raise ValueError(
                "pass --database, or set SEDIMENT_MIGRATOR_DATABASE_URL or "
                "SEDIMENT_DATABASE_URL"
            )
        print(administrator_sql(database, roles), end="")
        return
    _provision(os.getenv("SEDIMENT_BOOTSTRAP_DATABASE_URL"), roles, os.environ)
    print("database roles provisioned and schema upgraded")


_database_option = click.option(
    "--database-url",
    help="PostgreSQL URL (default: SEDIMENT_DATABASE_URL)",
    envvar="SEDIMENT_DATABASE_URL",
)


@db.command("status", help="inspect the schema revision without changing it")
@_database_option
def cmd_db_status(database_url: str | None) -> None:
    from sediment_core.postgres_migrations import RevisionState, inspect_revision

    inspection = inspect_revision(_database_url(database_url))
    if inspection.state is RevisionState.AT_HEAD:
        print(f"database schema: at_head ({inspection.head_revision})")
    else:
        print(
            f"database schema: {inspection.state.value} "
            f"(supported head {inspection.head_revision})"
        )


@db.command(
    "check", help="report every failed role and grant check without changing anything"
)
@_database_option
def cmd_db_check(database_url: str | None) -> None:
    from sediment_core.postgres_roles import RoleNames, check_database

    result = check_database(
        _database_url(database_url), RoleNames.from_environment(os.environ)
    )
    heading = f'database check as "{result.identity}"'
    schema = (
        f"schema {result.revision.value}"
        if result.revision is not None
        else "schema unreadable as this identity; check as the migrator for "
        "table grants"
    )
    if not result.failures:
        print(f"{heading}: passed ({schema})")
        return
    print(f"{heading}: {schema}")
    for failure in result.failures:
        print(f"  {failure}")
    count = len(result.failures)
    raise ValueError(f"{count} database check{'s' if count != 1 else ''} failed")


def _print_facts(raw: object) -> None:
    data = validate_response(_Inventory, raw)
    from sediment_core import FactTable

    print(ui.style(f"{'table':<20} {'total':>7} {'visible':>8}", "dim"))
    print(f"{'sessions':<20} {data.sessions:>7} {'-':>8}")
    for table in FactTable:
        if (counts := data.tables.get(table.value)) is None:
            print(f"{table.value:<20} {'unavailable':>7} {'unavailable':>8}")
            continue
        head = f"{table.value:<20} {counts.total:>7}"
        visible = f"{counts.visible:>8}"
        if counts.total == 0:
            print(ui.style(f"{head} {visible}", "dim"))
        elif counts.visible < counts.total:
            # Facts hidden from derivations — the number an operator scans for.
            print(f"{head} {ui.style(visible, 'sandstone')}")
        else:
            print(f"{head} {visible}")
    print(f"quarantine_revision: {ui.styled_revision(data.quarantine_revision)}")


class _Count(BaseModel):
    total: int = Field(ge=0)
    visible: int = Field(ge=0)


class _Inventory(BaseModel):
    tables: dict[str, _Count]
    sessions: int = Field(ge=0)
    quarantine_revision: int = Field(ge=0)


class _SessionCounts(BaseModel):
    session_id: str
    tables: dict[str, _Count]


class _Receipt(BaseModel):
    skipped: bool = False
    reason: str | None = None


@cli.command(
    "facts",
    help="Show stored and visible Fact counts",
    epilog="Uses the logged-in server unless a database URL is set.",
)
@click.option(
    "--database-url",
    help="Read PostgreSQL directly instead of the API",
    show_envvar=True,
    envvar="SEDIMENT_DATABASE_URL",
)
def cmd_facts(database_url: str | None) -> None:
    if not database_url:
        maybe_warn_version_skew()
        _print_facts(get_json("/v1/facts"))
        return
    from sediment_core import normalize_org_id, one_shot_fact_store

    if not (org := os.getenv("SEDIMENT_ORG_ID")):
        raise ValueError("set SEDIMENT_ORG_ID for direct fact counts")
    with one_shot_fact_store(database_url, operation="count facts") as store:
        _print_facts(
            store.count_fact_inventory(
                normalize_org_id(org), tables=store.available_fact_tables()
            )
        )


DEMO_SESSION_ID = "sediment-demo"
DEMO_CALL_ID = "sediment-demo-call-1"
# Decision deduplication includes occurred_at. Replaying the demo must be idempotent.
DEMO_EVENT_TIME = "2026-01-01T00:00:00+00:00"


def _demo_completion() -> dict[str, object]:
    answer = {
        "role": "assistant",
        "content": 'def greet(name):\n    """Return a greeting for name."""\n    return f\'hello {name}\'\n',
    }
    return {
        "provider": "litellm",
        "session_id": DEMO_SESSION_ID,
        "user_id": DEMO_SESSION_ID,
        "payload": {
            "model": "sediment-demo-model",
            "litellm_call_id": DEMO_CALL_ID,
            "messages": [{"role": "user", "content": "Add a docstring to greet()."}],
            "response": {"choices": [{"message": answer}]},
            "usage": {"prompt_tokens": 12, "completion_tokens": 24},
            "response_time_ms": 350,
        },
    }


def _demo_decision() -> dict[str, object]:
    decision = {
        "kind": "developer_decision",
        "session_id": DEMO_SESSION_ID,
        "user_id": DEMO_SESSION_ID,
        "agent_harness": "claude-code",
        "file_path": "/sediment-demo/greet.py",
        "accepted": True,
        "explicit": True,
        "interaction_mode": "agent",
        "call_id": DEMO_CALL_ID,
        "tool_name": "Edit",
        "occurred_at": DEMO_EVENT_TIME,
    }
    return {"schema_version": 1, "events": [decision]}


def _is_loopback(url: str) -> bool:
    # urlsplit() strips brackets from an IPv6 authority before the helper.
    host = urlsplit(url).hostname
    return host is not None and is_loopback_host(host)


@cli.command("demo", help="Send a synthetic Session and check its Facts")
@flag("--force", help="Allow synthetic Facts on a remote server.")
def cmd_demo(force: bool) -> None:
    url = current_url()
    if not _is_loopback(url) and not force:
        raise ValueError(
            f"{url} is not a local server. Pass --force to write synthetic Facts there."
        )

    maybe_warn_version_skew()
    print(f"posting demo session (synthetic) to {url}")
    receipt = validate_response(
        _Receipt, post_json("/ingest/gateway", _demo_completion())
    )
    if receipt.skipped:
        raise ClientError(
            f"the server skipped the demo inference call: {ui.printable_text(receipt.reason)}"
        )
    # A duplicate is a valid redelivery. Verify both Facts on the demo Session.
    post_json("/v1/events", _demo_decision())
    print(f"  posted 1 inference call and 1 decision as session {DEMO_SESSION_ID}")
    print()

    _print_facts(get_json("/v1/facts"))
    print()

    session = validate_response(
        _SessionCounts, get_json(f"/v1/facts/session/{DEMO_SESSION_ID}")
    )
    if session.session_id != DEMO_SESSION_ID:
        raise ClientError("the server returned counts for a different Session")
    missing = [
        t
        for t in ("inference_calls", "developer_decisions")
        if t not in session.tables or not session.tables[t].total
    ]
    if missing:
        raise ValueError(
            f"posted, but {' and '.join(missing)} stayed empty — the server took the payload and stored nothing. Check the api logs."
        )

    print(
        ui.style("Verified both synthetic Facts. Agent settings are unchanged.", "dim")
    )


def _load_server_env(env_file: Path) -> dict[str, str]:
    """KEY=VALUE lines from a previous run's server.env; {} when absent."""
    try:
        return _env_pairs(env_file.read_text(encoding="utf-8"))
    except OSError:
        return {}


def _env_pairs(content: str) -> dict[str, str]:
    return {
        key: value
        for key, sep, value in (line.partition("=") for line in content.splitlines())
        if sep and key and not key.startswith("#")
    }


@cli.command(
    "server",
    help="Start a local server with managed PostgreSQL",
    epilog="In another terminal, run sediment login http://127.0.0.1:8000 if you use the default address.",
)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True)
@click.option(
    "--root",
    default=str(Path.home() / ".sediment" / "server"),
    help="server data, PostgreSQL binaries, credentials, and logs (default: ~/.sediment/server)",
)
def cmd_server(host: str, port: int, root: str) -> int:
    """Run the API and its optional managed PostgreSQL until interrupted."""
    try:
        with ExitStack() as stack:
            return _run_server(host, port, Path(root), stack)
    except KeyboardInterrupt:
        return 0


_ROLE_PASSWORDS = (
    "SEDIMENT_MIGRATOR_PASSWORD",
    "SEDIMENT_RUNTIME_PASSWORD",
    "SEDIMENT_OPERATOR_PASSWORD",
)
_PASSWORDS = (*_ROLE_PASSWORDS, "SEDIMENT_BOOTSTRAP_PASSWORD")
_TOKENS = (
    "SEDIMENT_OPERATOR_TOKEN",
    "SEDIMENT_GITHUB_WEBHOOK_SECRET",
    "SEDIMENT_API_BEARER_TOKEN",
    "SEDIMENT_INGEST_TOKENS",
)


def _server_credentials(path: Path, *, external: bool) -> tuple[dict[str, str], bool]:
    """Generate missing secrets only. Never persist environment overrides."""
    import secrets

    from .local_postgres import private_file

    with (
        private_file(path, os.O_RDWR | os.O_APPEND | os.O_CREAT) as fd,
        os.fdopen(fd, "r+", encoding="utf-8", closefd=False) as stream,
    ):
        content = stream.read()
        saved = _env_pairs(content)
        required = ["SEDIMENT_OPERATOR_TOKEN", "SEDIMENT_GITHUB_WEBHOOK_SECRET"]
        keys = (*_TOKENS, *_PASSWORDS)
        values = {key: os.getenv(key) or saved.get(key, "") for key in keys}
        if not values["SEDIMENT_INGEST_TOKENS"]:
            required.append("SEDIMENT_API_BEARER_TOKEN")
        if not external:
            required.extend(_PASSWORDS)
        additions = {key: secrets.token_hex(32) for key in required if not values[key]}
        if additions:
            if content and not content.endswith("\n"):
                stream.write("\n")
            stream.writelines(f"{key}={value}\n" for key, value in additions.items())
        return {
            "SEDIMENT_ORG_ID": saved.get("SEDIMENT_ORG_ID", "default"),
            **values,
            **additions,
        }, bool(additions)


def _run_server(host: str, port: int, root: Path, stack: ExitStack) -> int:
    """Migrate or provision, then serve with runtime credentials only."""
    from sediment_core.postgres_roles import (
        RoleNames,
        migrate_database,
    )
    from sqlalchemy.engine import make_url

    from .local_postgres import managed_postgres, server_root

    if os.environ.get("SEDIMENT_BOOTSTRAP_DATABASE_URL"):
        # The administrator credential never reaches the server (ADR 0027).
        raise ValueError(
            "sediment server doesn't provision an external database; run "
            "`sediment db provision` once, then start with "
            "SEDIMENT_MIGRATOR_DATABASE_URL and SEDIMENT_DATABASE_URL instead of "
            "SEDIMENT_BOOTSTRAP_DATABASE_URL"
        )
    roles = RoleNames.from_environment(os.environ)
    external = bool(os.environ.get("SEDIMENT_MIGRATOR_DATABASE_URL"))
    if external:
        migrator_url = _role_url("SEDIMENT_MIGRATOR_DATABASE_URL", roles.migrator)
        runtime_url = _role_url("SEDIMENT_DATABASE_URL", roles.runtime)
        targets = {
            (url.host, url.port or 5432, url.database)
            for url in map(make_url, (migrator_url, runtime_url))
        }
        if len(targets) != 1:
            raise ValueError(
                "SEDIMENT_MIGRATOR_DATABASE_URL and SEDIMENT_DATABASE_URL must "
                "name the same host, port, and database"
            )

    root = root.expanduser().absolute()
    stack.enter_context(server_root(root))
    (root / "mirror").mkdir(exist_ok=True, mode=0o700)
    env_file = root / "server.env"
    effective, generated = _server_credentials(env_file, external=external)
    if external:
        if not migrate_database(migrator_url, roles):
            raise ValueError(
                "SEDIMENT_MIGRATOR_DATABASE_URL must connect as the configured "
                f"role {roles.migrator}"
            )
        del migrator_url, runtime_url
    else:
        bootstrap = stack.enter_context(
            managed_postgres(root, effective["SEDIMENT_BOOTSTRAP_PASSWORD"])
        )
        _provision(bootstrap, roles, effective)
        os.environ["SEDIMENT_DATABASE_URL"] = (
            make_url(bootstrap)
            .set(
                drivername="postgresql+psycopg",
                username=roles.runtime,
                password=effective["SEDIMENT_RUNTIME_PASSWORD"],
            )
            .render_as_string(hide_password=False)
        )
        del bootstrap
    # Only runtime connection authority reaches the API and its worker children.
    for key in (
        *_PASSWORDS,
        "SEDIMENT_BOOTSTRAP_DATABASE_URL",
        "SEDIMENT_MIGRATOR_DATABASE_URL",
        "SEDIMENT_OPERATOR_DATABASE_URL",
    ):
        os.environ.pop(key, None)
    os.environ.setdefault("SEDIMENT_ORG_ID", effective["SEDIMENT_ORG_ID"])
    os.environ.setdefault("SEDIMENT_MIRROR_PATH", str(root / "mirror"))
    os.environ.update({k: effective[k] for k in _TOKENS if effective[k]})
    del effective

    url = f"http://{host}:{port}"
    ui.banner("sediment", f"v{__version__}")
    if generated:
        print(f"Generated server credentials in {env_file}")
    else:
        print(f"Using credentials from {env_file} and explicit environment overrides")
    print(f"Serving on {ui.style(url, 'sandstone', 'bold')}")
    print(f"Next:  {ui.style(f'sediment login {url}', 'sandstone')}")
    print("Agents: sediment guide")

    import uvicorn

    uvicorn.run("sediment_api.main:app", host=host, port=port, workers=1)
    return 0


def _prompt_token() -> str:
    import getpass

    return getpass.getpass("Bearer token: ")


def _authenticate(
    url: str, generated: str | None, with_token: bool
) -> tuple[str, Identity, bool]:
    """Try a local credential once. Only interactive login can retry a rejected token."""
    while True:
        try:
            token = (
                sys.stdin.readline().strip()
                if with_token
                else generated or _prompt_token()
            )
            if not token:
                raise ClientError(
                    "no token on stdin" if with_token else "no token provided"
                )
            return token, probe_me(url, token), bool(generated)
        except EOFError:
            raise ClientError("no token provided") from None
        except ClientError as exc:
            if with_token or exc.status != 401:
                raise
            if not generated:
                print(ui.error_line(str(exc)), file=sys.stderr)
            generated = None


@cli.command(
    "login",
    help="Save an operator token or use --capture to enroll an ingest token. Use HTTPS for remote servers. On localhost or a loopback IP, login can use HTTP and enroll both tokens from ~/.sediment/server/server.env.",
    short_help="Connect to a server",
    epilog="Example  sediment login http://127.0.0.1:8000",
)
@click.argument("url")
@flag("--capture", help="Save an ingest token and keep your operator login.")
@flag("--with-token", help="Read one token from stdin for unattended login.")
def cmd_login(url: str, capture: bool, with_token: bool) -> None:
    if capture:
        override, key = "SEDIMENT_INGEST_TOKEN", "SEDIMENT_API_BEARER_TOKEN"
        expected, prefix = "ingest", "capture_"
        action, next_step = "capture credential enrolled for", "install --help"
    else:
        override, key = "SEDIMENT_SESSION_TOKEN", "SEDIMENT_OPERATOR_TOKEN"
        expected, prefix = "operator", ""
        action, next_step = "logged in to", "facts"
    if os.getenv(override):
        raise ValueError(
            f"{override} is set; unset it first — it would silently override the stored token"
        )
    url = validate_server_url(url)
    # Never offer server.env credentials to a remote host or override stdin.
    local = (
        _load_server_env(Path.home() / ".sediment/server/server.env")
        if not with_token and _is_loopback(url)
        else {}
    )
    token, me, from_file = _authenticate(url, local.get(key), with_token)
    if me["authority"] != expected:
        hint = {
            "operator": "omit --capture to save an operator token",
            "ingest": "use --capture to save an ingest token",
            "retrieval": "retrieval tokens cannot be used for login",
        }
        raise ValueError(
            f"{expected} authority required for this login; {hint[me['authority']]}"
        )
    cfg = read_config(for_update=True)
    servers = saved_servers(cfg)
    entry = servers.setdefault(url, {})
    entry["org_id"] = me["org_id"]
    entry[prefix + "token"] = token
    entry[prefix + "authority"] = expected
    entry[prefix + "client_id"] = me["client_id"]
    if from_file:
        print(ui.style("using the token from ~/.sediment/server/server.env", "dim"))
        if not capture and (ingest := local.get("SEDIMENT_API_BEARER_TOKEN")):
            try:
                identity = probe_me(url, ingest)
            except ClientError as exc:
                raise ValueError(f"capture enrollment failed: {exc}") from exc
            if identity["authority"] != "ingest" or identity["org_id"] != me["org_id"]:
                raise ValueError(
                    "ingest authority for the same org is required for capture enrollment"
                )
            entry.update(
                capture_token=ingest,
                capture_authority="ingest",
                capture_client_id=identity["client_id"],
            )
    cfg.update(current=url, servers=servers)
    write_config(cfg)
    print(
        f"{ui.glyph('✓', 'phosphor')}{action} {url} (org {ui.printable_text(me['org_id'])})"
    )
    if ui.on():
        print(ui.style(f"Next  sediment {next_step}", "dim"))


@cli.command("logout", help="Remove saved credentials")
@click.option("--server", help="server URL to log out of (default: current)")
def cmd_logout(server: str | None) -> None:
    cfg = read_config(for_update=True)
    servers = saved_servers(cfg)
    url = norm_url(server) if server else cfg.get("current")
    if not isinstance(url, str) or url not in servers:
        raise ValueError(
            f"no stored credentials for {url}" if server else "not logged in"
        )
    removed = servers.pop(url)
    cfg["servers"] = servers
    if cfg.get("current") == url:
        cfg["current"] = None
    write_config(cfg)
    org_id = ui.printable_text(removed.get("org_id"))
    print(f"{ui.glyph('✓', 'phosphor')}logged out of {url} (org {org_id})")


def _guide_ref() -> str:
    # Checkout documentation can be ahead of the most recent release tag.
    checkout = Path(__file__).resolve().parents[2] / "docs" / "operate"
    return "main" if (checkout / "agent-guide.md").is_file() else f"v{__version__}"


@cli.command("guide", help="Read the operator and developer guide")
def cmd_guide() -> None:
    """Print the bundled guide with release-pinned links, without reading settings."""
    import re
    from importlib import resources
    from urllib.parse import urljoin

    text = (
        resources.files("sediment_cli").joinpath("agent_guide.txt").read_text("utf-8")
    )
    base = (
        f"https://raw.githubusercontent.com/sediment-ai/sediment/{_guide_ref()}/"
        "docs/operate/agent-guide.md"
    )
    # The bundled Markdown uses the published page's relative procedure links.
    text = re.sub(r"\]\(([^)\s]+)\)", lambda m: f"]({urljoin(base, m[1])})", text)
    sys.stdout.write(text)


@cli.group(
    cls=Menu,
    commands=[
        Deferred(
            f"reports.{module}:command",
            summary,
            module.removesuffix("_report").replace("_", "-"),
        )
        for module, summary in {
            "model_report": "Compare per-model attribution/CI/acceptance",
            "dataset_diagnostics": "Check training data quality",
            "recovery_yield_report": "Count recovery pairs and explain skips",
            "abandonment_report": "Check commit observations for accepted edits",
            "attribution_share_report": "Check for a decline in Attribution coverage",
            "merge_retention_report": "Measure changes retained at merge",
            "compute_report": "Compare Session times by Compute allocation",
            "lifecycle_report": "Review accepted work and rework as JSON",
        }.items()
    ],
    short_help="Measure outcomes and training data quality",
    epilog="Example  sediment report model --org acme --since-days 7",
)
def report() -> None:
    """Run a read-only report. An empty result exits 0."""


@cli.group()
def delivery() -> None:
    """Inspect or replay buffered requests."""


_directory = click.option(
    "--directory", help="private buffer (default: SEDIMENT_DELIVERY_DIR)"
)


@delivery.command("enqueue", help="durably enqueue a bounded JSON request from stdin")
@_directory
@flag("--fallback-direct", help="Try sending once if the buffer is unavailable.")
def enqueue(directory: str | None, fallback_direct: bool) -> int:
    return buffer.run(directory, ("enqueue", fallback_direct))


@delivery.command("status", help="inspect private buffer and worker state")
@_directory
def delivery_status(directory: str | None) -> int:
    return buffer.run(directory, ("status",))


@delivery.command("replay", help="replay a bounded batch of due payloads")
@_directory
@flag("--watch", help="supervise replay until stopped")
@flag("--retry-blocked", help="Retry blocked requests once after stopping the worker.")
def replay(directory: str | None, watch: bool, retry_blocked: bool) -> int:
    return buffer.run(directory, ("replay", watch, retry_blocked))


@cli.command(
    "transcript",
    short_help="Recover observations from a transcript",
    help=(
        "Recover Edit observations from a Session that missed its end hook. "
        "Pass a JSON object with session_id and transcript_path on stdin. "
        "Claude Code also sends Rejected edits and Retry linkages.\n\n"
        "Set SEDIMENT_OTLP_ENDPOINT to enable delivery. The snapshot hook caches "
        "line hashes before an edit. Both hooks report failures on stderr and exit 0."
    ),
)
@click.argument("snapshot", required=False, type=click.Choice(["snapshot"]))
@click.option(
    "--agent",
    required=True,
    type=click.Choice(("claude-code", "codex", "pi")),
    help="Agent that recorded the Session.",
)
def transcript(
    agent: Literal["claude-code", "codex", "pi"], snapshot: Literal["snapshot"] | None
) -> int:
    from .transcript import run

    return run(agent, snapshot)


def main(argv: list[str] | None = None) -> int:
    try:
        return int(
            bool(cli.main(args=argv, prog_name="sediment", standalone_mode=False))
        )
    except click.UsageError as exc:
        ctx = exc.ctx
        if ctx and ctx.command is transcript:
            exc.show()
            return 0
        if ctx and isinstance(ctx.command, click.Group):
            help_text = click.Group.get_help(ctx.command, ctx)
            click.echo(ui.style_help(help_text, stream=sys.stderr), err=True)
            if isinstance(exc, click.exceptions.NoArgsIsHelpError):
                if ctx.command is report:
                    return 2
                raise SystemExit(2) from exc
            if ctx.command is report:
                return ui.fail(exc.format_message())
        elif ctx:
            click.echo(ctx.get_usage(), err=True)
        click.echo(ui.error_line(exc.format_message()), err=True)
        if (
            ctx
            and ctx.command_path == "sediment export rlvr"
            and isinstance(exc, click.MissingParameter)
            and "target" not in ctx.params
        ):
            click.echo(
                "Choose --target (sediment, swe-bench, nemo-gym). See docs/exports/training-data.md#rlvr",
                err=True,
            )
        raise SystemExit(2) from exc
    except (ClientError, OSError, ValueError) as exc:
        return ui.fail(str(exc))
    except RuntimeError as exc:
        # Loading migration errors imports Alembic even for help and hooks.
        from sediment_core.postgres_engine import DatabaseOperationError
        from sediment_core.postgres_migrations import MigrationError

        if not isinstance(exc, (DatabaseOperationError, MigrationError)):
            raise
        return ui.fail(str(exc))


if __name__ == "__main__":
    sys.exit(main())
