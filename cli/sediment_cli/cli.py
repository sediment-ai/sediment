# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator commands. Only live store operations load deployment settings."""

from __future__ import annotations

import json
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
from ._commands import OperatorGroup, flag, named_value
from .client import (
    ClientError,
    Identity,
    current_url,
    current_server,
    resolve_credentials,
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
    from click.shell_completion import CompletionItem
    from sediment_core.postgres_roles import RoleNames


_SECTIONS = {
    "Commands": ["server", "login", "demo", "logout", "guide", "completion"],
    "Capture": ["install", "doctor", "uninstall", "stamp", "transcript", "delivery"],
    "Investigate": ["facts", "commit", "evidence", "report"],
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
        command = self.commands.get(cmd_name)
        if command is None and not ctx.resilient_parsing:
            command = self.hidden_commands.get(cmd_name)
        if isinstance(command, Deferred):
            return pkgutil.resolve_name(command.target)
        return command

    def shell_complete(
        self, ctx: click.Context, incomplete: str
    ) -> list[CompletionItem]:
        # Listing names must not resolve deferred imports or hook commands.
        from click.shell_completion import CompletionItem

        matches = [
            CompletionItem(name, help=command.get_short_help_str())
            for name, command in sorted(self.commands.items())
            if name.startswith(incomplete)
        ]
        return matches + click.Command.shell_complete(self, ctx, incomplete)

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
        Deferred("store:quarantine", "Immediately hide one Fact"),
        Deferred(
            "store:quarantine_inference_calls", "Preview or apply a bulk Quarantine"
        ),
        Deferred("store:quarantine_log", "Show Quarantine history"),
        Deferred("store:release", "Immediately restore one Fact"),
        Deferred(
            "mirror_gc:command",
            "Preview expired Mirrors. Use --apply to delete",
            "mirror-gc",
        ),
        Deferred("capture:install", "Set up capture for a Git repository"),
        Deferred("capture:uninstall", "Remove capture hooks from a repository"),
        Deferred("capture:doctor", "Check setup or verify a Session as an operator"),
        Deferred("capture:stamp", "Resend pending Session markers for HEAD"),
    ],
    context_settings={"help_option_names": ["-h", "--help"]},
    help="""Capture coding agent activity and inspect the evidence.

    \b
    Local demo (use a second terminal after startup)
      sediment server
      sediment login http://127.0.0.1:8000
      sediment demo

    \b
    Team capture (use your team's HTTPS address)
      sediment login --capture https://sediment.example
      sediment install --help

    Run sediment COMMAND --help for options and examples.""",
)
@flag(
    "--version",
    "-V",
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


@cli.command(
    "completion",
    help="Print completion code for one shell. Choose the matching example below. Bash needs 4.4 or later. Zsh needs compinit. Close the shell to remove completion. No profile files change.",
    short_help="Print Bash, Zsh or Fish completion code",
    epilog='eval "$(sediment completion zsh)"\neval "$(sediment completion bash)"\nsediment completion fish | source',
)
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion(shell: str) -> None:
    from click.shell_completion import get_completion_class

    implementation = get_completion_class(shell)
    assert implementation is not None
    click.echo(implementation(cli, {}, "sediment", "_SEDIMENT_COMPLETE").source())


@cli.group(
    short_help="Check or change database roles and schema",
    help="Connect directly to PostgreSQL. Start with status for the schema and check for grants. Both are read-only. Provision and upgrade change the database.",
    epilog="sediment db status\nsediment db check\nsediment db provision --print-sql --database sediment",
)
def db() -> None:
    pass


def _database_url(database_url: str | None) -> str:
    database_url = database_url or os.environ.get("SEDIMENT_DATABASE_URL")
    if not database_url:
        raise ValueError("set SEDIMENT_DATABASE_URL or pass --database-url")
    return database_url


@db.command(
    "upgrade",
    short_help="Migrate the schema and apply migrator grants",
    help="Migrate under an advisory lock. As the migrator, also apply grants and validate roles. An explicit URL takes priority over SEDIMENT_MIGRATOR_DATABASE_URL, then SEDIMENT_DATABASE_URL.",
    epilog="sediment db upgrade\nsediment db check",
)
@click.option("--database-url", help="Override the migration connection.")
def cmd_db_upgrade(database_url: str | None) -> None:
    from sediment_core.postgres_migrations import HEAD_REVISION
    from sediment_core.postgres_roles import RoleNames, migrate_database

    roles = RoleNames.from_environment(os.environ)
    if not database_url and os.environ.get("SEDIMENT_MIGRATOR_DATABASE_URL"):
        database_url = _role_url("SEDIMENT_MIGRATOR_DATABASE_URL", roles.migrator)
    target = _database_url(database_url)
    ui.note("Waiting for the migration lock and upgrading the schema...")
    if migrate_database(target, roles):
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
    help="Stop services before provisioning. Read SEDIMENT_BOOTSTRAP_DATABASE_URL, SEDIMENT_MIGRATOR_PASSWORD, SEDIMENT_RUNTIME_PASSWORD, and SEDIMENT_OPERATOR_PASSWORD from the environment. SEDIMENT_MIGRATOR_ROLE, SEDIMENT_RUNTIME_ROLE, and SEDIMENT_OPERATOR_ROLE name the roles.",
    short_help="Create roles and migrate with bootstrap credentials",
    epilog="sediment db provision --print-sql --database sediment",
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
    ui.note("Provisioning roles and upgrading the schema...")
    _provision(os.getenv("SEDIMENT_BOOTSTRAP_DATABASE_URL"), roles, os.environ)
    print(ui.success("database roles provisioned and schema upgraded"))


_database_option = click.option(
    "--database-url",
    help="PostgreSQL URL (default: SEDIMENT_DATABASE_URL)",
    envvar="SEDIMENT_DATABASE_URL",
)


@db.command(
    "status",
    short_help="Read the schema revision",
    help="Inspect the schema revision without changing it.",
    epilog="sediment db status",
)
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
        ui.note(
            "Check the target database and migration history before upgrading. See sediment db upgrade --help."
        )


@db.command(
    "check",
    short_help="Check roles and grants without changing them",
    help="Check roles and grants without changing them. Use the migrator for a full inspection.",
    epilog="sediment db check",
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
        print(ui.success(f"{heading}: passed ({schema})"))
        return
    print(f"{heading}: {schema}")
    for failure in result.failures:
        print(f"  {failure}")
    count = len(result.failures)
    ui.note(
        "Review the failed grants with your database administrator. See sediment db provision --help for SQL preview options."
    )
    raise ValueError(f"{count} database check{'s' if count != 1 else ''} failed")


def _print_facts(raw: object) -> None:
    data = validate_response(_Inventory, raw)
    from sediment_core import FactTable

    rows = {table.value: data.tables.get(table.value) for table in FactTable}
    revision = ui.styled_revision(data.quarantine_revision)
    if ui.on():
        row = "  {:<28} {:>12} {:>12}".format
        footer = f"\n  Quarantine revision  {revision}"
        if not data.sessions and all(c and not c.total for c in rows.values()):
            print("  No Facts recorded yet.")
            rows.clear()
        else:
            print(ui.heading(row("Facts", "Total", "Visible")))
            print(row("Sessions", ui.number(data.sessions), "-"))
        rows = {
            k.replace("_", " ").capitalize().replace("Ci ", "CI "): v
            for k, v in rows.items()
        }
    else:
        width = max(map(len, rows)) if sys.stdout.isatty() else 20
        row = f"{{:<{width}}} {{:>7}} {{:>8}}".format
        footer = f"quarantine_revision: {revision}"
        print(row("table", "total", "visible"))
        print(row("sessions", data.sessions, "-"))
    for label, counts in rows.items():
        if not counts:
            print(ui.style(row(label, "unavailable", "unavailable"), "dim"))
            continue
        visible = ui.number(counts.visible)
        line = row(label, ui.number(counts.total), visible)
        if counts.visible < counts.total:
            line = line.removesuffix(visible) + ui.style(visible, "sandstone")
        print(line if counts.total else ui.style(line, "dim"))
    print(footer)
    if data.sessions == 0:
        ui.note("No Sessions stored. Check the organization and capture setup.")
    if any(item.visible < item.total for item in data.tables.values()):
        ui.note(
            "Quarantine hides some stored Facts. Ask the database operator to check sediment quarantine-log."
        )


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
    stored: bool | None = None


class _DecisionReceipt(BaseModel):
    stored: int = Field(ge=0)
    duplicates: int = Field(ge=0)
    skipped: dict[str, int]


@cli.command(
    "facts",
    short_help="Count stored and visible Facts",
    help="Count stored and visible Facts with an operator login. A database URL bypasses login and reads PostgreSQL for SEDIMENT_ORG_ID.",
    epilog="sediment facts",
)
@click.option(
    "--database-url",
    help="Read PostgreSQL directly instead of the API",
    show_envvar=True,
    envvar="SEDIMENT_DATABASE_URL",
)
def cmd_facts(database_url: str | None) -> None:
    if not database_url:
        ui.note("Reading Fact counts through the operator API...")
        maybe_warn_version_skew()
        _print_facts(get_json("/v1/facts"))
        return
    from sediment_core import normalize_org_id, one_shot_fact_store

    if not (org := os.getenv("SEDIMENT_ORG_ID")):
        raise ValueError(
            "set SEDIMENT_ORG_ID for direct fact counts or remove --database-url and unset SEDIMENT_DATABASE_URL to use the API"
        )
    org = normalize_org_id(org)
    ui.note(
        f"Reading PostgreSQL directly for org {org}. The database URL bypasses login."
    )
    with one_shot_fact_store(database_url, operation="count facts") as store:
        _print_facts(
            store.count_fact_inventory(org, tables=store.available_fact_tables())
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
        "verdict_kind": "explicit_accept",
        "interaction_mode": "agent",
        "call_ref_kind": "model_call",
        "call_ref_id": DEMO_CALL_ID,
        "tool_name": "Edit",
        "occurred_at": DEMO_EVENT_TIME,
    }
    return {"schema_version": 1, "events": [decision]}


def _is_loopback(url: str) -> bool:
    # urlsplit() strips brackets from an IPv6 authority before the helper.
    host = urlsplit(url).hostname
    return host is not None and is_loopback_host(host)


def _demo_credentials(url: str) -> tuple[str, str]:
    _, operator = resolve_credentials()
    identity = probe_me(url, operator)
    if identity["authority"] != "operator":
        raise ValueError("demo requires operator authority for readback")
    gateway = os.getenv("SEDIMENT_GATEWAY_INGEST_TOKEN")
    if gateway is None and _is_loopback(url):
        local = _load_server_env(Path.home() / ".sediment/server/server.env")
        if local.get("SEDIMENT_OPERATOR_TOKEN") == operator:
            try:
                entry = json.loads(local.get("SEDIMENT_INGEST_TOKENS", "{}"))["gateway"]
                if entry["scope"] == "ingest:gateway":
                    gateway = entry["token"]
            except (ValueError, KeyError, TypeError, RecursionError):
                raise ValueError(
                    "no ingest:gateway token in ~/.sediment/server/server.env. If SEDIMENT_INGEST_TOKENS is unset there, restart sediment server to generate it. Otherwise add a gateway entry."
                ) from None
    client_token = os.getenv("SEDIMENT_INGEST_TOKEN")
    server = current_server()
    if (
        client_token is None
        and server
        and isinstance(server[1], dict)
        and server[1].get("capture_authority") == "ingest:client"
    ):
        client_token = server[1].get("capture_token")
    for scope, token, fix in (
        ("ingest:gateway", gateway, "Set SEDIMENT_GATEWAY_INGEST_TOKEN."),
        ("ingest:client", client_token, "Run sediment login --capture <url>."),
    ):
        if not isinstance(token, str) or not token:
            raise ValueError(f"demo requires {scope}. {fix}")
        proof = probe_me(url, token)
        if proof["authority"] != scope or proof["org_id"] != identity["org_id"]:
            raise ValueError(f"demo requires {scope} for the same organization")
    assert gateway and client_token
    return gateway, client_token


@cli.command(
    "demo",
    short_help="Send and verify a synthetic Session",
    help="Use client and gateway tokens to send two synthetic Facts and an operator login to verify them. Repeats reuse the same IDs. Agent settings stay unchanged.",
    epilog="sediment demo\nsediment facts",
)
@flag("--force", help="Allow synthetic Facts on a remote server.")
def cmd_demo(force: bool) -> None:
    url = current_url()
    if not _is_loopback(url) and not force:
        raise ValueError(
            f"{url} is not a local server. Pass --force to write synthetic Facts there."
        )

    maybe_warn_version_skew()
    print(f"posting demo session (synthetic) to {url}")
    gateway, client_token = _demo_credentials(url)
    receipt = validate_response(
        _Receipt, post_json("/ingest/gateway", _demo_completion(), login=(url, gateway))
    )
    if receipt.skipped or receipt.stored is None:
        raise ClientError(
            "the server skipped or did not confirm the demo Inference call. Check gateway ingest logs."
        )
    decision = validate_response(
        _DecisionReceipt,
        post_json("/v1/events", _demo_decision(), login=(url, client_token)),
    )
    ui.note("Checking both Facts in the demo Session...")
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
    if (
        missing
        or decision.skipped
        or (decision.stored, decision.duplicates) not in {(1, 0), (0, 1)}
    ):
        tables = " and ".join(missing) or "developer_decisions"
        raise ValueError(
            f"could not verify {tables} for {DEMO_SESSION_ID}. Check API logs for requests that stored nothing."
        )

    print(f"  posted 1 inference call and 1 decision as session {DEMO_SESSION_ID}")
    if not receipt.stored and decision.duplicates:
        print("Both Facts were duplicates. Replaying the demo leaves counts unchanged.")
    print()
    _print_facts(get_json("/v1/facts"))
    print(
        "\n"
        + ui.success("Verified both synthetic Facts. Agent settings are unchanged.")
    )
    ui.note(
        "For real agent capture, review sediment install --help in your Git repository."
    )


def _load_server_env(env_file: Path) -> dict[str, str]:
    """KEY=VALUE lines from a previous run's server.env; {} when absent."""
    try:
        return _env_pairs(env_file.read_text(encoding="utf-8"))
    except OSError:
        return {}


def _env_pairs(content: str) -> dict[str, str]:
    pairs = {}
    for line in content.splitlines():
        key, sep, value = line.partition("=")
        if not sep or not key or key.startswith("#"):
            continue
        if key == "SEDIMENT_INGEST_TOKENS" and key in pairs:
            raise ValueError(
                "SEDIMENT_INGEST_TOKENS occurs more than once in server.env"
            )
        pairs[key] = value
    return pairs


@cli.command(
    "server",
    short_help="Start a local server with managed PostgreSQL",
    help="Start the API. The first local run downloads PostgreSQL. Ctrl+C stops the server and keeps data and saved credentials.\n\nFor external PostgreSQL, set SEDIMENT_MIGRATOR_DATABASE_URL and SEDIMENT_DATABASE_URL.",
    epilog="sediment server\nsediment server --port 8080",
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Bind address. Keep loopback for local use.",
)
@click.option(
    "--port",
    "-p",
    default=8000,
    type=click.IntRange(0, 65535),
    show_default=True,
    help="Use 0 to let the OS assign a port.",
)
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
        ui.note(
            "Server stopped. Existing data and credentials remain in the server directory."
        )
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
        ingest = os.getenv(
            "SEDIMENT_INGEST_TOKENS", saved.get("SEDIMENT_INGEST_TOKENS")
        )
        if ingest is not None and not ingest.strip():
            raise ValueError(
                "SEDIMENT_INGEST_TOKENS cannot be blank. Use {} for no named credentials."
            )
        required = ["SEDIMENT_OPERATOR_TOKEN", "SEDIMENT_GITHUB_WEBHOOK_SECRET"]
        keys = (*_TOKENS, *_PASSWORDS)
        values = {key: os.getenv(key) or saved.get(key, "") for key in keys}
        if ingest is None:
            required.append("SEDIMENT_API_BEARER_TOKEN")
        if not external:
            required.extend(_PASSWORDS)
        additions = {key: secrets.token_hex(32) for key in required if not values[key]}
        if ingest is None:
            additions["SEDIMENT_INGEST_TOKENS"] = json.dumps(
                {
                    name: {"scope": f"ingest:{name}", "token": secrets.token_hex(32)}
                    for name in ("gateway", "ci", "compute")
                },
                separators=(",", ":"),
            )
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
    ui.note("Preparing the server directory and credentials. Ctrl+C stops startup.")
    stack.enter_context(server_root(root))
    (root / "mirror").mkdir(exist_ok=True, mode=0o700)
    env_file = root / "server.env"
    effective, generated = _server_credentials(env_file, external=external)
    if external:
        ui.note("Migrating external PostgreSQL and checking roles...")
        if not migrate_database(migrator_url, roles):
            raise ValueError(
                "SEDIMENT_MIGRATOR_DATABASE_URL must connect as the configured "
                f"role {roles.migrator}"
            )
        del migrator_url, runtime_url
    else:
        ui.note("Starting managed PostgreSQL...")
        bootstrap = stack.enter_context(
            managed_postgres(root, effective["SEDIMENT_BOOTSTRAP_PASSWORD"])
        )
        ui.note("Provisioning database roles and upgrading the schema...")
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

    _startup_instructions(host, port, env_file, generated=generated, external=external)

    import uvicorn

    uvicorn.run("sediment_api.main:app", host=host, port=port, workers=1)
    return 0


def _startup_instructions(
    host: str, port: int, env_file: Path, *, generated: bool, external: bool
) -> None:
    import shlex

    address = f"[{host}]" if ":" in host else host
    # Quote IPv6 brackets for shells with glob expansion.
    url = shlex.quote(f"http://{address}:{port or 'PORT'}")
    ui.banner("sediment", f"v{__version__}")
    if generated:
        print(f"Generated server credentials in {ui.path(env_file)}")
    else:
        print(
            f"Using credentials from {ui.path(env_file)} and explicit environment overrides"
        )
    print(
        "Starting the API. Wait for 'Uvicorn running on' before using another terminal."
    )
    if not is_loopback_host(host):
        print("Log in through the HTTPS endpoint for this deployment.")
    elif env_file != Path.home() / ".sediment/server/server.env":
        print("Custom root. Pipe this server's operator token to the login command.")
        if not port:
            print("Replace PORT with the assigned port in the server log.")
        print(f"  sediment login --with-token --server {url}")
    elif not port:
        print("Use the assigned port in the server log for login.")
    else:
        print(
            ui.next_step(f"sediment login {url}")
            if ui.on()
            else f"Next:  sediment login {url}"
        )
        if not external:
            print("       sediment demo")
    print(
        "Ctrl+C stops the server. Data and saved credentials persist across restarts."
    )
    print("Agents: sediment guide", flush=True)


def _interactive() -> bool:
    return ui.is_terminal(sys.stdin) and ui.interactive_stderr()


def _prompt_token() -> str:
    import getpass
    import warnings

    if not _interactive():
        raise ClientError(
            "no token provided. Pipe a token to sediment login with --with-token."
        )
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("Bearer token (hidden, Ctrl+C to cancel): ")
        except getpass.GetPassWarning:
            raise ClientError(
                "cannot hide input. Use --with-token with a private pipe."
            ) from None


def _authenticate(
    url: str, generated: str | None, with_token: bool
) -> tuple[str, Identity, bool]:
    """Try a local credential once. Only interactive login can retry a rejected token."""
    if with_token and (sys.stdin is None or sys.stdin.closed):
        raise ClientError("no token on stdin. Pipe one token with --with-token.")
    while True:
        try:
            token = (
                sys.stdin.readline().strip()
                if with_token
                else generated or _prompt_token()
            )
            if not token:
                raise ClientError(
                    "no token on stdin. Pipe one token with --with-token."
                    if with_token
                    else "no token provided"
                )
            return token, probe_me(url, token), bool(generated)
        except EOFError:
            raise ClientError("no token provided") from None
        except ClientError as exc:
            if with_token or exc.status != 401:
                raise
            if generated:
                ui.note(
                    "The local server token was rejected. Check the server address and server.env."
                )
            else:
                print(ui.error_line(str(exc)), file=sys.stderr)
            generated = None


@cli.command(
    "login",
    context_settings={"allow_extra_args": True},
    help="Save an operator login or enroll a capture token. Supply a URL or --server. Interactive login prompts for missing input.\n\nUse HTTPS for remote servers. Loopback HTTP can enroll both tokens from ~/.sediment/server/server.env.",
    short_help="Sign in as an operator or enroll with --capture",
    epilog="sediment login http://127.0.0.1:8000\nsediment login --capture https://sediment.example",
)
@click.argument("url", required=False)
@click.option("--server", help="Server URL, in place of the URL argument.")
@flag("--capture", help="Save an ingest:client token and keep your operator login.")
@flag("--with-token", help="Read one token from stdin for unattended login.")
def cmd_login(
    url: str | None, server: str | None, capture: bool, with_token: bool
) -> None:
    # Click's default extra-argument error would echo a misplaced token.
    if click.get_current_context().args:
        raise click.UsageError("Supply only the URL. Pipe a token with --with-token.")
    if url is None and server is None and not with_token and _interactive():
        url = click.prompt("Server URL (Ctrl+C to cancel)", err=True)
    url = named_value(url, server, "--server")
    if capture:
        override, key = "SEDIMENT_INGEST_TOKEN", "SEDIMENT_API_BEARER_TOKEN"
        expected, prefix = "ingest:client", "capture_"
        action = "capture credential enrolled for"
    else:
        override, key = "SEDIMENT_SESSION_TOKEN", "SEDIMENT_OPERATOR_TOKEN"
        expected, prefix = "operator", ""
        action = "logged in to"
    if override in os.environ:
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
            "ingest:client": "use --capture to save an ingest token",
            "retrieval": "retrieval tokens cannot be used for login",
        }
        raise ValueError(
            f"{expected} authority required for this login; {hint.get(me['authority'], 'integration tokens cannot be used for login')}"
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
            if (
                identity["authority"] != "ingest:client"
                or identity["org_id"] != me["org_id"]
            ):
                raise ValueError(
                    "ingest:client authority for the same org is required for capture enrollment"
                )
            entry.update(
                capture_token=ingest,
                capture_authority="ingest:client",
                capture_client_id=identity["client_id"],
            )
    cfg.update(current=url, servers=servers)
    write_config(cfg)
    org = ui.printable_text(me["org_id"])
    if ui.on():
        print(ui.success(f"{action.capitalize()} {ui.heading(url)}"))
        print(f"\n    Organization   {org}\n    Credentials    ~/.sediment/config.json")
    else:
        print(f"{action} {url} (org {org})")
    _login_next(
        url,
        capture=capture,
        local_demo=from_file and bool(local.get("SEDIMENT_API_BEARER_TOKEN")),
    )


def _login_next(url: str, *, capture: bool, local_demo: bool) -> None:
    if sys.stderr is None or sys.stderr.closed:
        return
    if "SEDIMENT_URL" in os.environ and norm_url(os.environ["SEDIMENT_URL"]) != url:
        print(
            ui.warn_line(
                "SEDIMENT_URL overrides this login. Unset it to use the saved server."
            ),
            file=sys.stderr,
        )
    elif capture:
        ui.note(
            "In your Git repository, review sediment install --help before enabling capture."
        )
    elif local_demo:
        ui.note("Run sediment demo to store synthetic Facts on this local server.")
    elif "SEDIMENT_DATABASE_URL" in os.environ:
        ui.note(
            "Unset SEDIMENT_DATABASE_URL before using sediment facts to check this server."
        )
    else:
        ui.note("Check stored counts with sediment facts.")


@cli.command(
    "logout",
    short_help="Remove saved credentials",
    help="Remove both saved logins for one server. Installed agent settings and environment variables stay in place.",
    epilog="sediment logout",
)
@click.option("--server", help="server URL to log out of (default: current)")
def cmd_logout(server: str | None) -> None:
    cfg = read_config(for_update=True)
    servers = saved_servers(cfg)
    url = norm_url(server) if server else cfg.get("current")
    if not isinstance(url, str) or url not in servers:
        raise ValueError(
            "no stored credentials for this server" if server else "not logged in"
        )
    removed = servers.pop(url)
    cfg["servers"] = servers
    if cfg.get("current") == url:
        cfg["current"] = None
    write_config(cfg)
    org_id = ui.printable_text(removed.get("org_id"))
    print(ui.success(f"logged out of {url} (org {org_id})"))


def _guide_ref() -> str:
    # Checkout documentation can be ahead of the most recent release tag.
    checkout = Path(__file__).resolve().parents[2] / "docs" / "operate"
    return "main" if (checkout / "agent-guide.md").is_file() else f"v{__version__}"


@cli.command(
    "guide",
    help="Read the bundled operator and developer guide.",
    epilog="sediment guide",
)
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
    epilog="sediment report model --org acme --since-days 7\nsediment report model --org acme --json",
)
def report() -> None:
    """Read PostgreSQL directly with SEDIMENT_DATABASE_URL. An empty report exits 0. Use --json for pipelines."""


@cli.group(
    short_help="Inspect or replay buffered requests",
    epilog="sediment delivery status\nsediment delivery replay --help",
)
def delivery() -> None:
    """Inspect the private sender buffer before replaying. Set SEDIMENT_DELIVERY_DIR or pass --directory. Output is JSON."""


_directory = click.option(
    "--directory", help="private buffer (default: SEDIMENT_DELIVERY_DIR)"
)


@delivery.command(
    "enqueue",
    short_help="Queue one private request from stdin",
    help="Queue a prepared JSON request from stdin. The private buffer can contain unredacted data.",
    epilog="sediment delivery enqueue < request.json",
)
@_directory
@flag("--fallback-direct", help="Try sending once if the buffer is unavailable.")
def enqueue(directory: str | None, fallback_direct: bool) -> int:
    return buffer.run(directory, ("enqueue", fallback_direct))


def _delivery_hint(result: Mapping[str, object]) -> None:
    if result.get("reason") == "buffer_disabled":
        ui.note("Select an enrolled buffer with --directory or SEDIMENT_DELIVERY_DIR.")
    elif result.get("worker_busy"):
        ui.note("Another worker owns the buffer. Check sediment delivery status.")
    elif result.get("blocked"):
        ui.note(
            "Check sender credentials and destination. Stop the worker before using sediment delivery replay --retry-blocked."
        )
    elif result.get("pending") and result.get("worker_running") is False:
        ui.note("Pending requests have no worker. See sediment delivery replay --help.")
    elif result.get("attempted") == 0 and not result.get("error"):
        ui.note(
            "No requests attempted. Check sediment delivery status for blocked or deferred requests."
        )


@delivery.command(
    "status",
    short_help="Check the sender queue and worker",
    help="Inspect pending and blocked requests and worker state. Blocked requests need an explicit retry after repair.",
    epilog="sediment delivery status",
)
@_directory
def delivery_status(directory: str | None) -> int:
    return buffer.run(directory, ("status",), notify=_delivery_hint)


@delivery.command(
    "replay",
    short_help="Retry due requests once or run a worker",
    help="Send one batch of due requests. Counts cover this batch. Use delivery status for the full queue. Correct the destination or credential before retrying blocked requests. Stop a running worker first.",
    epilog="sediment delivery replay",
)
@_directory
@flag(
    "--watch", help="Run continuously. Press Ctrl+C to stop after the current request."
)
@flag("--retry-blocked", help="Retry blocked requests once after stopping the worker.")
def replay(directory: str | None, watch: bool, retry_blocked: bool) -> int:
    if watch:
        ui.note(
            "Starting the replay worker. Press Ctrl+C to stop after the current request."
        )
    return buffer.run(
        directory, ("replay", watch, retry_blocked), notify=_delivery_hint
    )


@cli.command(
    "transcript",
    short_help="Recover observations from a transcript",
    epilog="sediment transcript --agent codex < session.json",
    help=(
        "Recover Edit observations from a Session that missed its end hook. "
        "Pass a JSON object with session_id and transcript_path on stdin. "
        "Claude Code also sends Rejected edits and Retry linkages.\n\n"
        "Set SEDIMENT_EVENTS_ENDPOINT to enable delivery. The snapshot hook caches "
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


def _usage_error(exc: click.UsageError) -> int:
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
    if ctx:
        click.echo(f"Try '{ctx.command_path} --help' for examples.", err=True)
    raise SystemExit(2) from exc


def main(argv: list[str] | None = None) -> int:
    try:
        return int(
            bool(cli.main(args=argv, prog_name="sediment", standalone_mode=False))
        )
    except click.Abort:
        return ui.fail("Interrupted. Check the result before retrying.", code=130)
    except click.UsageError as exc:
        return _usage_error(exc)
    except ClientError as exc:
        return ui.fail(str(exc), hint=exc.hint)
    except (OSError, ValueError) as exc:
        return ui.fail(str(exc))
    except RuntimeError as exc:
        # Loading migration errors imports Alembic even for help and hooks.
        from sediment_core.postgres_engine import DatabaseOperationError
        from sediment_core.postgres_migrations import MigrationError

        if not isinstance(exc, (DatabaseOperationError, MigrationError)):
            raise
        code = ui.fail(str(exc))
        ui.note(
            "Check the PostgreSQL connection and role. See sediment db status --help."
        )
        return code


if __name__ == "__main__":
    sys.exit(main())
