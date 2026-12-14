# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Sediment CLI: login/logout, remote facts + commit, quarantine, exports, reports, mirror GC.

Remote verbs (login/logout/facts/commit/demo) speak HTTP through
``sediment_cli.client`` and never open the fact store; only explicit
local mode (``facts --database-url`` or ``SEDIMENT_DATABASE_URL``) reads the store
directly, so ``docker compose exec api sediment facts`` is unchanged.

Store verbs are presentation-only (ADR 0001): each is a ``FactStore`` method,
an export pipeline call, or a forwarded report module — the CLI adds no
semantics of its own. Store-writing verbs read the same settings as the API
(database URL, mirror path, org id), so there is exactly one configuration
surface; ``report`` and ``mirror-gc`` never construct ``Settings`` — they
take ``--org``/``--database-url``/``--mirror-path`` with the ``SEDIMENT_*`` env
vars as defaults, so a report can cover any org a deployment holds without
API auth config.

Safety posture: the bulk ``quarantine-inference-calls`` form dry-runs by
default and writes only with ``--apply``, and refuses a filterless
invocation without ``--all`` (no filters means every inference call in the org).
Per-fact ``quarantine``/``release`` act immediately — one id, reversible,
``--reason`` always required. Output vocabulary is the CONTEXT.md glossary:
facts are quarantined and released, never deleted.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import sys
from contextlib import ExitStack
from datetime import datetime
from itertools import islice
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode, urlsplit

import click
from pydantic import TypeAdapter
from sediment_core import (
    FactStore,
    FactTable,
    ForgeProvider,
    GatewayProvider,
    NonEmptyId,
    QuarantineRecord,
    normalize_org_id,
)
from sediment_core.postgres_engine import DatabaseOperationError
from sediment_derive import MirrorManager, derive_recovery_result
from sediment_derive.inference_call import inference_fact_id
from sediment_export import (
    DerivationPolicy,
    DerivationScope,
    DPOPolicy,
    SFTPolicy,
    build_derived_bundle_context,
    export_rlvr,
    export_rlvr_from_bundle,
    load_derivation_policy,
    open_derived_bundle,
    project_recovery,
    write_derived_bundle,
    write_jsonl,
)
from sediment_export.recovery import to_export_rows as recovery_to_export_rows

from . import __version__, ui
from ._commands import OperatorCommand, OperatorGroup, is_option_token
from .client import (
    ClientError,
    current_url,
    get_json,
    is_loopback_host,
    maybe_warn_version_skew,
    norm_url,
    post_json,
    probe_me,
    read_config,
    validate_server_url,
    write_config,
)
from .evidence import command as evidence_command

_TAGLINE = "A self-hosted evidence store for coding agents."

_TABLES = [t.value for t in FactTable]

_REPORTS = {
    "model": (
        "sediment_cli.reports.model_report",
        "per-model attribution/CI/acceptance; --compare significance",
    ),
    "dataset-diagnostics": (
        "sediment_cli.reports.dataset_diagnostics",
        "export-side dataset health checks",
    ),
    "recovery-yield": (
        "sediment_cli.reports.recovery_yield_report",
        "recovery-pair yield by skip reason",
    ),
    "abandonment": (
        "sediment_cli.reports.abandonment_report",
        "sessions whose accepted edits never reached a commit",
    ),
    "attribution-share": (
        "sediment_cli.reports.attribution_share_report",
        "notes-attribution share and decline alert",
    ),
    "merge-retention": (
        "sediment_cli.reports.merge_retention_report",
        "attributed change retention through pull request merge",
    ),
    "compute": (
        "sediment_cli.reports.compute_report",
        "Session completion time by final Compute allocation",
    ),
    "lifecycle": (
        "sediment_cli.reports.lifecycle_report",
        "accepted-work progression, retention, attrition, and rework evidence",
    ),
}


class LazyGroup(OperatorGroup):
    """List lazy commands without importing their implementations for help."""

    group_class = OperatorGroup

    def __init__(self, *args, lazy, **kwargs):
        super().__init__(*args, **kwargs)
        self.lazy = lazy

    def list_commands(self, ctx):
        return sorted([*self.commands, *self.lazy])

    def get_command(self, ctx, cmd_name):
        if cmd_name in self.lazy:
            module, attr, _ = self.lazy[cmd_name]
            return getattr(importlib.import_module(module), attr)
        return super().get_command(ctx, cmd_name)

    def get_help(self, ctx):
        return ui.style_help(super().get_help(ctx))

    def format_commands(self, ctx, formatter):
        rows = []
        for name in self.list_commands(ctx):
            if name in self.lazy:
                help_text = self.lazy[name][2]
            else:
                help_text = self.commands[name].get_short_help_str(80)
            if help_text:
                rows.append((name, help_text))
        with formatter.section("Commands"):
            formatter.write_dl(rows)


def _version(ctx, param, value):
    if value and not ctx.resilient_parsing:
        print(ui.version_banner(__version__) or f"  sediment {__version__}\n", end="")
        raise SystemExit(0)


@click.group(
    name="sediment",
    cls=LazyGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
    help=_TAGLINE,
    lazy={
        "mirror-gc": (
            "sediment_cli.mirror_gc",
            "command",
            "remove mirrors past push retention (dry-run; --apply deletes)",
        ),
        **{
            name: ("sediment_cli.capture", name.replace("-", "_"), description)
            for name, description in {
                "install": "install hooks and telemetry for a repo",
                "uninstall": "remove hooks from a repo",
                "doctor": "check capture configuration or verify one captured Session",
                "stamp": "send pending Session markers for HEAD as commit observations",
                "mark": None,
                "cursor-hook": None,
            }.items()
        },
    },
)
@click.option(
    "--version",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_version,
    help="Show the installed version.",
)
def cli():
    pass


def _fail(msg: str) -> int:
    print(ui.error_line(msg), file=sys.stderr)
    return 1


@cli.group(help="provision database roles or inspect and upgrade the schema")
def db():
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
@click.option(
    "--database-url",
    help="PostgreSQL URL (default: SEDIMENT_DATABASE_URL)",
)
def cmd_db_upgrade(database_url: str | None) -> int:
    """Upgrade the schema; as the migrator, also grant and validate the roles."""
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
    return 0


def _role_url(variable: str, role: str) -> str:
    """A configured PostgreSQL URL whose user must be the named role."""
    from sediment_core.postgres_roles import URL_OPTIONS
    from sqlalchemy.engine import make_url

    value = os.environ.get(variable)
    if not value:
        raise ValueError(f"set {variable}")
    try:
        url = make_url(value)
        valid = (
            url.get_backend_name() == "postgresql"
            and bool(url.host)
            and bool(url.database)
        )
    except Exception:
        valid = False
    if not valid:
        raise ValueError(
            f"{variable} must name an explicit PostgreSQL host and database"
        )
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
@click.option(
    "--print-sql",
    is_flag=True,
    help="print the SQL that an administrator runs to provision the roles instead, without connecting",
)
@click.option(
    "--database",
    help="database for --print-sql (default: the database in SEDIMENT_MIGRATOR_DATABASE_URL or SEDIMENT_DATABASE_URL)",
)
def cmd_db_provision(database: str | None, print_sql: bool) -> int:
    """Provision deployment roles, or print the administrator's SQL."""
    from sediment_core.postgres_roles import (
        RoleNames,
        administrator_sql,
        provision_database,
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
        return 0
    values = {}
    for name in (
        "BOOTSTRAP_DATABASE_URL",
        "MIGRATOR_PASSWORD",
        "RUNTIME_PASSWORD",
        "OPERATOR_PASSWORD",
    ):
        value = os.environ.get(f"SEDIMENT_{name}")
        if not value:
            raise ValueError(f"set SEDIMENT_{name} for database provisioning")
        values[name.lower()] = value
    provision_database(**values, roles=roles)
    print("database roles provisioned and schema upgraded")
    return 0


@db.command("status", help="inspect the schema revision without changing it")
@click.option(
    "--database-url",
    help="PostgreSQL URL (default: SEDIMENT_DATABASE_URL)",
    envvar="SEDIMENT_DATABASE_URL",
)
def cmd_db_status(database_url: str | None) -> int:
    """Inspect the PostgreSQL physical schema without changing it."""
    from sediment_core.postgres_migrations import RevisionState, inspect_revision

    inspection = inspect_revision(_database_url(database_url))
    if inspection.state is RevisionState.AT_HEAD:
        print(f"database schema: at_head ({inspection.head_revision})")
    else:
        print(
            f"database schema: {inspection.state.value} "
            f"(supported head {inspection.head_revision})"
        )
    return 0


@db.command(
    "check", help="report every failed role and grant check without changing anything"
)
@click.option(
    "--database-url",
    help="PostgreSQL URL (default: SEDIMENT_DATABASE_URL)",
    envvar="SEDIMENT_DATABASE_URL",
)
def cmd_db_check(database_url: str | None) -> int:
    """Report every failed database role and grant check without changing it."""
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
        return 0
    print(f"{heading}: {schema}")
    for failure in result.failures:
        print(f"  {failure}")
    count = len(result.failures)
    return _fail(f"{count} database check{'s' if count != 1 else ''} failed")


def _styled_revision(quarantine_revision: object) -> str:
    """Render revision 0 quietly and later quarantine revisions prominently."""
    revision = str(quarantine_revision)
    if revision == "0":
        return ui.style(revision, "dim")
    return ui.style(revision, "sandstone", "bold")


def _print_facts(
    sessions: int, tables: dict[str, dict[str, int]], quarantine_revision: object
) -> None:
    """The §6.2 counts table — shared by the local and remote ``facts`` paths
    so both render identically. ``quarantine_revision`` is an int on both
    paths; the parameter stays ``object`` so either caller formats."""
    print(ui.style(f"{'table':<20} {'total':>7} {'visible':>8}", "dim"))
    print(f"{'sessions':<20} {sessions:>7} {'-':>8}")
    for table in FactTable:
        if table.value not in tables:
            print(f"{table.value:<20} {'unavailable':>7} {'unavailable':>8}")
            continue
        counts = tables[table.value]
        head = f"{table.value:<20} {counts['total']:>7}"
        visible = f"{counts['visible']:>8}"
        if counts["total"] == 0:
            print(ui.style(f"{head} {visible}", "dim"))
        elif counts["visible"] < counts["total"]:
            # Facts hidden from derivations — the number an operator scans for.
            print(f"{head} {ui.style(visible, 'sandstone')}")
        else:
            print(f"{head} {visible}")
    print(f"quarantine_revision: {_styled_revision(quarantine_revision)}")


def _facts_local(store: FactStore, org: str) -> None:
    """Read today's counts straight from the store (local mode)."""
    tables = {
        table.value: {
            "total": store.count_facts(org, table, include_quarantined=True),
            "visible": store.count_facts(org, table),
        }
        for table in store.available_fact_tables()
    }
    _print_facts(store.count_sessions(org), tables, store.quarantine_revision(org))


@cli.command("facts", help="fact counts per table (remote; --database-url for direct)")
@click.option(
    "--database-url",
    help="read PostgreSQL directly instead of the API",
    envvar="SEDIMENT_DATABASE_URL",
)
def cmd_facts(database_url: str | None) -> int:
    """Fact counts per table, total and derivation-facing ("visible" = not
    quarantined). Remote by default (GET /v1/facts); ``--database-url`` or a
    present ``SEDIMENT_DATABASE_URL`` opens the store directly, so
    ``docker compose exec api sediment facts`` is unchanged."""
    if database_url:
        from sediment_core import one_shot_fact_store

        org = os.environ.get("SEDIMENT_ORG_ID")
        if not org:
            raise ValueError("set SEDIMENT_ORG_ID for direct fact counts")
        with one_shot_fact_store(database_url, operation="count facts") as store:
            _facts_local(store, normalize_org_id(org))
        return 0
    maybe_warn_version_skew()
    data = get_json("/v1/facts")
    _print_facts(data["sessions"], data["tables"], data["quarantine_revision"])
    return 0


# The demo session's identity. Everything the verb writes carries these, so
# one glance at a fact row says "synthetic" and one quarantine call by
# session id removes the lot.
DEMO_SESSION_ID = "sediment-demo"
DEMO_CALL_ID = "sediment-demo-call-1"
# Fixed, not "now": ``occurred_at`` is part of both decision dedup indexes,
# so a wall-clock event time would store a second decision on every run
# while the completion (keyed on call_id) collapsed — the reader who runs
# the verb twice would watch one count move and the other stay put. A
# constant makes both facts collapse, and a synthetic fact claiming a
# synthetic time is the honest version anyway. 2026-01-01T00:00:00Z.
DEMO_EVENT_TIME = "2026-01-01T00:00:00+00:00"


def _demo_completion() -> dict[str, Any]:
    """The gateway envelope a real LiteLLM callback POSTs, with synthetic
    content.  ``litellm_call_id`` matches the decision's ``tool_use_id``
    below so the two facts join exactly as a real session's would."""
    return {
        "provider": "litellm",
        "session_id": DEMO_SESSION_ID,
        "user_id": DEMO_SESSION_ID,
        "payload": {
            "model": "sediment-demo-model",
            "litellm_call_id": DEMO_CALL_ID,
            "messages": [{"role": "user", "content": "Add a docstring to greet()."}],
            "response": {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                "def greet(name):\n"
                                '    """Return a greeting for name."""\n'
                                "    return f'hello {name}'\n"
                            ),
                        }
                    }
                ]
            },
            "usage": {"prompt_tokens": 12, "completion_tokens": 24},
            "response_time_ms": 350,
        },
    }


def _demo_decision() -> dict[str, object]:
    """Native POST /v1/events batch for one synthetic Developer decision."""
    return {
        "schema_version": 1,
        "events": [
            {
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
        ],
    }


def _is_loopback(url: str) -> bool:
    # urlsplit() strips brackets from an IPv6 authority before the helper.
    host = urlsplit(url).hostname
    return host is not None and is_loopback_host(host)


@cli.command("demo", help="plant one synthetic session so facts is non-zero")
@click.option(
    "--force",
    is_flag=True,
    help="allow a non-loopback server (writes synthetic facts to it)",
)
def cmd_demo(force: bool) -> int:
    """Plant one synthetic session through the real ingest doors, then print
    the fact counts.  This exists so the quickstart ends on a captured fact
    instead of a table of zeros: it proves the ingest path works end to end,
    and proves nothing about the reader's own agent, which is still unwired.

    Refuses a non-loopback server without ``--force``.  Seeding a shared
    deployment with synthetic facts is the failure this guard exists to
    prevent — the facts are real once stored, and removing them is a
    quarantine call, not an undo."""
    url = current_url()
    if not _is_loopback(url) and not force:
        print(
            ui.error_line(
                f"{url} is not a local server. `demo` writes synthetic facts, "
                "so it refuses a shared deployment. Pass --force if you meant it."
            ),
            file=sys.stderr,
        )
        return 1

    maybe_warn_version_skew()
    print(f"posting demo session (synthetic) to {url}")
    inference_call = post_json("/ingest/gateway", _demo_completion())
    if inference_call.get("skipped"):
        raise ClientError(
            "the server skipped the demo inference call: "
            f"{inference_call.get('reason')}"
        )
    # The OTLP door answers {} whether it stored the record or skipped it —
    # per-record results are invisible to an exporter by design. So this
    # says what was *posted*; the counts below are the only authority on
    # what landed, and the check after them is what makes the difference
    # actionable instead of a table the reader has to audit.
    post_json("/v1/events", _demo_decision())
    print(f"  posted 1 inference call and 1 decision as session {DEMO_SESSION_ID}")
    print()

    data = get_json("/v1/facts")
    _print_facts(data["sessions"], data["tables"], data["quarantine_revision"])
    print()

    session_data = get_json(f"/v1/facts/session/{DEMO_SESSION_ID}")
    missing = [
        table
        for table in ("inference_calls", "developer_decisions")
        if session_data["tables"].get(table, {}).get("total", 0) == 0
    ]
    if missing:
        print(
            ui.error_line(
                f"posted, but {' and '.join(missing)} stayed empty — the server "
                "took the payload and stored nothing. Check the api logs."
            ),
            file=sys.stderr,
        )
        return 1

    print(
        ui.style(
            "These are synthetic facts, not your agent's. They prove the "
            "ingest path works end to end.",
            "dim",
        )
    )
    return 0


def _load_server_env(env_file: Path) -> dict[str, str]:
    """KEY=VALUE lines from a previous run's server.env; {} when absent."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    pairs = {}
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith("#"):
            pairs[key] = value
    return pairs


@cli.command("server", help="run a local API server with managed PostgreSQL")
@click.option("--host", default="127.0.0.1")
@click.option("--port", default=8000, type=int)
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


def _run_server(host: str, port: int, root: Path, stack: ExitStack) -> int:
    """Migrate, then serve with runtime database authority only.

    Without a database URL, Sediment owns a private PostgreSQL cluster and
    provisions it on each start. SEDIMENT_MIGRATOR_DATABASE_URL selects an
    external database that is already provisioned: each start runs the
    migrate step as the migrator, as `coder server` does, and the API serves
    with SEDIMENT_DATABASE_URL. Private server.env stores separate
    capture/operator API tokens and managed role passwords. An exported secret
    takes precedence over its saved value.
    """
    import secrets as secrets_module

    from sediment_core.postgres_roles import (
        RoleNames,
        migrate_database,
        provision_database,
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
    if env_file.is_symlink() or (env_file.exists() and env_file.stat().st_nlink != 1):
        raise ValueError("server.env must be a regular private file")
    stored = _load_server_env(env_file)
    additions = {}
    api_keys = ["SEDIMENT_OPERATOR_TOKEN", "SEDIMENT_GITHUB_WEBHOOK_SECRET"]
    if not (
        os.environ.get("SEDIMENT_INGEST_TOKENS") or stored.get("SEDIMENT_INGEST_TOKENS")
    ):
        api_keys.append("SEDIMENT_API_BEARER_TOKEN")
    # Only the managed cluster's roles take generated passwords.
    database_keys = (
        []
        if external
        else [
            "SEDIMENT_MIGRATOR_PASSWORD",
            "SEDIMENT_RUNTIME_PASSWORD",
            "SEDIMENT_OPERATOR_PASSWORD",
            "SEDIMENT_BOOTSTRAP_PASSWORD",
        ]
    )
    for key in (*api_keys, *database_keys):
        if not (os.environ.get(key) or stored.get(key)):
            stored[key] = secrets_module.token_hex(32)
            additions[key] = stored[key]
    existing_content = env_file.read_bytes() if env_file.exists() else b""
    separator = (
        "\n"
        if existing_content and not existing_content.endswith(b"\n") and additions
        else ""
    )
    content = separator + "".join(
        f"{key}={value}\n" for key, value in additions.items()
    )
    fd = os.open(
        env_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise ValueError("server.env must be a regular private file")
        os.fchmod(stream.fileno(), 0o600)
        stream.write(content)

    effective = {
        key: os.environ.get(key) or stored.get(key)
        for key in (
            *api_keys,
            *database_keys,
            "SEDIMENT_API_BEARER_TOKEN",
            "SEDIMENT_INGEST_TOKENS",
        )
    }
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
        provision_database(
            bootstrap,
            migrator_password=effective["SEDIMENT_MIGRATOR_PASSWORD"],
            runtime_password=effective["SEDIMENT_RUNTIME_PASSWORD"],
            operator_password=effective["SEDIMENT_OPERATOR_PASSWORD"],
            roles=roles,
        )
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
        "SEDIMENT_MIGRATOR_PASSWORD",
        "SEDIMENT_RUNTIME_PASSWORD",
        "SEDIMENT_OPERATOR_PASSWORD",
        "SEDIMENT_BOOTSTRAP_PASSWORD",
        "SEDIMENT_BOOTSTRAP_DATABASE_URL",
        "SEDIMENT_MIGRATOR_DATABASE_URL",
        "SEDIMENT_OPERATOR_DATABASE_URL",
    ):
        os.environ.pop(key, None)
    os.environ.setdefault("SEDIMENT_ORG_ID", stored.get("SEDIMENT_ORG_ID", "default"))
    os.environ.setdefault("SEDIMENT_MIRROR_PATH", str(root / "mirror"))
    for key in (*api_keys, "SEDIMENT_API_BEARER_TOKEN", "SEDIMENT_INGEST_TOKENS"):
        if effective.get(key):
            os.environ[key] = effective[key]

    url = f"http://{host}:{port}"
    ui.banner("sediment", f"v{__version__}")
    if additions:
        print(f"Generated server credentials in {env_file}")
    else:
        print(f"Using credentials from {env_file} and explicit environment overrides")
    print(f"Serving on {ui.style(url, 'sandstone', 'bold')}")
    print(f"Next:  {ui.style(f'sediment login {url}', 'sandstone')}")
    print("Agents: sediment guide")

    del effective, stored, additions
    import uvicorn

    uvicorn.run("sediment_api.main:app", host=host, port=port)
    return 0


def _prompt_token() -> str:
    import getpass

    return getpass.getpass("Bearer token: ")


def _eval_server_token(url: str, *, capture: bool = False) -> str | None:
    """The token ``sediment server`` generated for *this machine's own* eval
    server, so ``sediment login http://127.0.0.1:8000`` needs nothing pasted
    or piped — the quickstart's whole login step is that one line.

    Loopback only.  The token is a local secret; offering it to whatever
    host the operator typed would hand it to that host.  A non-default
    ``server --root`` is not searched either.
    # ponytail: default root only — `--with-token` covers every other
    # posture, and a --root flag on login would be config for a value that
    # does not vary in the quickstart.
    """
    host = urlsplit(url).hostname
    if host is None or not is_loopback_host(host):
        return None
    env = _load_server_env(Path.home() / ".sediment" / "server" / "server.env")
    return (
        env.get("SEDIMENT_API_BEARER_TOKEN" if capture else "SEDIMENT_OPERATOR_TOKEN")
        or None
    )


def _store_login(
    url: str,
    token: str,
    me: dict,
    *,
    capture: bool = False,
    capture_identity: tuple[str, dict] | None = None,
) -> int:
    """Persist validated credentials and say which org they resolved to."""
    cfg = read_config()
    expected = "ingest" if capture else "operator"
    if me.get("authority") != expected:
        return _fail(
            f"{expected} authority required for this login; use --capture for an ingest credential"
        )
    cfg["current"] = url
    servers = dict(cfg.get("servers") or {})
    existing = servers.get(url)
    entry = dict(existing) if isinstance(existing, dict) else {}
    prefix = "capture_" if capture else ""
    entry.update(
        {
            f"{prefix}token": token,
            f"{prefix}authority": expected,
            f"{prefix}client_id": me["client_id"],
            "org_id": me["org_id"],
        }
    )
    if capture_identity is not None:
        capture_token, capture_me = capture_identity
        if (
            capture_me.get("authority") != "ingest"
            or capture_me.get("org_id") != me["org_id"]
        ):
            return _fail(
                "ingest authority for the same org is required for capture enrollment"
            )
        entry.update(
            capture_token=capture_token,
            capture_authority="ingest",
            capture_client_id=capture_me["client_id"],
        )
    servers[url] = entry
    cfg["servers"] = servers
    write_config(cfg)
    action = "capture credential enrolled for" if capture else "logged in to"
    org_id = ui.printable_text(me["org_id"])
    print(f"{ui.glyph('✓', 'phosphor')}{action} {url} (org {org_id})")
    return 0


@cli.command(
    "login",
    help="store verified operator credentials, or separate ingest credentials with --capture. Remote URLs must use HTTPS; HTTP is accepted only for localhost or a literal loopback IP address. A loopback URL enrolls both credentials sediment server generated in ~/.sediment/server/server.env; any other server prompts, or takes --with-token on stdin.",
    short_help="store credentials for a server",
)
@click.argument("url")
@click.option(
    "--capture",
    is_flag=True,
    help="enroll an ingest credential for capture without replacing operator login",
)
@click.option(
    "--with-token",
    is_flag=True,
    help="read the token from stdin instead of prompting (unattended)",
)
def cmd_login(url: str, capture: bool, with_token: bool) -> int:
    """Store credentials for a server after live-validating the token via
    GET /v1/me. A 401 re-prompts; a connection failure stops. Refuses an
    environment override for the selected authority because it would silently
    win over the stored credential.

    Nothing needs answering in the quickstart: a loopback URL reuses
    the eval server's own generated token.  Every other server — remote, or
    local under a custom ``--root`` — takes ``--with-token``: one line on
    stdin, no prompt and no re-prompt.  getpass is not that path, since it
    reads /dev/tty when one exists, so piping into the prompt hangs."""
    override = "SEDIMENT_INGEST_TOKEN" if capture else "SEDIMENT_SESSION_TOKEN"
    if os.environ.get(override):
        return _fail(
            f"{override} is set; unset it first — it would "
            "silently override the stored token"
        )
    url = validate_server_url(url)
    generated = None if with_token else _eval_server_token(url, capture=capture)
    if generated:
        try:
            me = probe_me(url, generated)
        except ClientError as exc:
            # A stale server.env (the server was restarted under a different
            # token) is the one case worth falling through on: nobody typed
            # this token, so asking for one is the fix.  Anything else — an
            # unreachable server above all — is the operator's real error and
            # must not be buried under a prompt.
            if str(exc) != "that's not a valid token":
                return _fail(str(exc))
        else:
            print(ui.style("using the token from ~/.sediment/server/server.env", "dim"))
            capture_identity = None
            if not capture and (capture_token := _eval_server_token(url, capture=True)):
                try:
                    capture_identity = (capture_token, probe_me(url, capture_token))
                except ClientError as exc:
                    return _fail(f"capture enrollment failed: {exc}")
            return _store_login(
                url, generated, me, capture=capture, capture_identity=capture_identity
            )
    while True:
        if with_token:
            token = sys.stdin.readline().strip()
            if not token:
                return _fail("no token on stdin")
        else:
            try:
                token = _prompt_token()
            except EOFError:
                # Piped/closed stdin (a 401 re-prompt with no second line to
                # read): clean error, never a traceback — the module contract.
                return _fail("no token provided")
        try:
            me = probe_me(url, token)
        except ClientError as exc:
            msg = str(exc)
            if msg == "that's not a valid token" and not with_token:
                print(ui.error_line(msg), file=sys.stderr)
                continue
            return _fail(msg)
        return _store_login(url, token, me, capture=capture)


@cli.command("logout", help="remove stored credentials")
@click.option("--server", help="server URL to log out of (default: current)")
def cmd_logout(server: str | None) -> int:
    """Remove one server's stored credentials (``--server``, default the
    current entry), then say what was removed."""
    cfg = read_config()
    servers = dict(cfg.get("servers") or {})
    if server:
        url = norm_url(server)
        if url not in servers:
            return _fail(f"no stored credentials for {url}")
    else:
        current = cfg.get("current")
        if not isinstance(current, str) or current not in servers:
            return _fail("not logged in")
        url = current
    removed = servers.pop(url)
    cfg["servers"] = servers
    if cfg.get("current") == url:
        cfg["current"] = None
    write_config(cfg)
    org_id = ui.printable_text(removed.get("org_id"))
    print(f"{ui.glyph('✓', 'phosphor')}logged out of {url} (org {org_id})")
    return 0


def _guide_ref() -> str:
    """The ref whose docs match this CLI.

    A released wheel ships the guide and the pages it links from one commit, so
    its tag resolves. A source checkout runs ahead of that tag: its guide links
    pages the last release never had, and `v{__version__}` would name a release
    predating them. Those runs resolve against `main` instead.
    """
    checkout = Path(__file__).resolve().parents[2] / "docs" / "operate"
    return "main" if (checkout / "agent-guide.md").is_file() else f"v{__version__}"


@cli.command("guide", help="print the agent guide for operators and developers")
def cmd_guide() -> int:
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
    return 0


@cli.command(
    "commit",
    help="Pretty-print attributions for a commit. Supply the full 40- or 64-character SHA.",
    short_help="pretty-print attributions for a commit",
)
@click.argument("sha")
@click.option(
    "--repo", help="observed repository name; ambiguous names require identity"
)
@click.option(
    "--repository-provider",
    type=click.Choice([p.value for p in ForgeProvider]),
    help="forge provider (requires host and ID)",
)
@click.option("--repository-host", help="forge hostname (requires provider and ID)")
@click.option(
    "--repository-id", help="provider repository ID (requires provider and host)"
)
@click.option(
    "--as-of", help="inclusive evidence boundary as an aware RFC 3339 timestamp"
)
def cmd_commit(sha: str, **selectors) -> int:
    """GET /query/commit/{sha} and pretty-print the per-repo attributions,
    decisions, and CI outcomes."""
    identity = [
        selectors[name]
        for name in ("repository_provider", "repository_host", "repository_id")
    ]
    if any(value is not None for value in identity) and not all(
        value is not None for value in identity
    ):
        raise ClientError("repository identity requires all three components")
    if selectors["as_of"] is not None:
        selectors["as_of"] = _parse_scope_time(selectors["as_of"], "as_of").isoformat()
    query = urlencode(
        {name: value for name, value in selectors.items() if value is not None}
    )
    path = f"/query/commit/{sha}"
    maybe_warn_version_skew()
    data = get_json(f"{path}?{query}" if query else path)
    sha = data.get("commit_sha", sha)
    for reason, count in sorted(data.get("repository_skipped", {}).items()):
        print(f"{reason}: {count}")
    for outcome in data.get("unresolved_ci_outcomes", []):
        print(
            f"unresolved repository: ci {outcome['result']} {outcome['workflow_name']}"
        )
    if not data.get("repos"):
        print(f"{sha}: no attributions")
        return 0
    print(ui.style(sha, "bleached", "bold"))
    for repo in data.get("repos", []):
        identity = repo.get("repository_identity")
        label = repo["repo"]
        if identity is not None:
            label += f" ({identity['provider']} {identity['host']} repository {identity['repository_id']})"
        print(f"  {ui.style(label, 'sandstone')}")
        observations = repo.get("observed_sessions", [])
        for session in observations:
            print(f"    observed Session: {session['session_id']}")
        if not observations:
            print("    Session observations: unavailable")
        if repo.get("session_commit_unobserved"):
            print(f"    session_commit_unobserved: {repo['session_commit_unobserved']}")
        for inference_call in repo.get("inference_calls", []):
            print(
                f"    {inference_call['inference_call_id']}  "
                + ui.style(
                    f"{inference_call['gateway_provider']}/"
                    f"{inference_call['model_provider'] or '-'}/"
                    f"{inference_call['model']}",
                    "dim",
                )
                + f"  session={inference_call['session_id']}  "
                f"attribution={inference_call['attribution_source']} (inferred call/file)"
            )
        print(f"    decisions: {repo['decisions']}")
        for outcome in repo.get("ci_outcomes", []):
            color = {"passed": "phosphor", "failed": "iron-oxide"}.get(
                outcome["result"], "dim"
            )
            print(
                f"    ci {ui.style(outcome['result'], color)}  {outcome['workflow_name']}"
            )
    return 0


def cmd_quarantine_or_release(store: FactStore, org: str, args: SimpleNamespace) -> int:
    if args.command == "quarantine":
        store.quarantine_fact(org, args.table, args.fact_id, reason=args.reason)
        print(
            f"{ui.glyph('✓', 'phosphor')}quarantined {args.table}/{args.fact_id} "
            "(reversible: sediment release)"
        )
    else:
        store.release_fact(org, args.table, args.fact_id, reason=args.reason)
        print(f"{ui.glyph('✓', 'phosphor')}released {args.table}/{args.fact_id}")
    return 0


def cmd_quarantine_log(store: FactStore, org: str, args: SimpleNamespace) -> int:
    if args.all:
        shown = store.read_quarantine_log(org)
        total = len(shown)
    else:
        shown = store.read_quarantine_log(org, limit=args.tail)
        total = store.count_quarantine_log(org)
    for rec in shown:
        color = "sandstone" if rec.action == "quarantine" else "phosphor"
        print(
            ui.style(rec.recorded_at.isoformat(), "dim")
            + f"  {ui.style(f'{rec.action:<10}', color)} "
            f"{rec.fact_table}/{rec.fact_id}  {rec.reason}"
        )
    if len(shown) < total:
        print(
            ui.style(
                f"... showing last {len(shown)} of {total} rows (--all for all)",
                "dim",
            )
        )
    revision = _styled_revision(store.quarantine_revision(org))
    print(f"{total} rows; quarantine_revision: {revision}")
    return 0


def _resolve_quarantine_inference_filters(
    args: SimpleNamespace,
) -> tuple[str | None, tuple[datetime, datetime] | None]:
    provider = None
    if args.provider is not None:
        try:
            provider = GatewayProvider(args.provider).value
        except ValueError:
            choices = ", ".join(item.value for item in GatewayProvider)
            raise ValueError(f"--provider must be one of: {choices}") from None
    between = None
    if args.between:
        try:
            lo, hi = (datetime.fromisoformat(t) for t in args.between)
        except ValueError as exc:
            raise ValueError(f"--between wants two ISO-8601 datetimes: {exc}") from None
        if lo.tzinfo is None or hi.tzinfo is None:
            raise ValueError("--between bounds must be timezone-aware")
        if lo > hi:
            raise ValueError(f"--between bounds are reversed ({lo} > {hi})")
        between = (lo, hi)
    return provider, between


def cmd_quarantine_inference_calls(
    store: FactStore, org: str, args: SimpleNamespace
) -> int:
    provider, between = args._quarantine_inference_filters
    n = store.quarantine_inference_calls_where(
        org,
        captured_between=between,
        session_id=args.session_id,
        provider=provider,
        reason=args.reason,
        dry_run=not args.apply,
    )
    if args.apply:
        print(f"{ui.glyph('✓', 'phosphor')}quarantined {n} model-call facts")
    else:
        print(
            f"{n} model-call facts would be quarantined "
            + ui.style("(dry run; add --apply)", "sandstone")
        )
    return 0


def _mirrors(mirror_path: str | None = None) -> MirrorManager | None:
    """The mirror store every export reads, or None once a missing
    SEDIMENT_MIRROR_PATH has been reported."""
    if not mirror_path:
        _fail("SEDIMENT_MIRROR_PATH is not set; the export needs mirrors")
        return None
    return MirrorManager(mirror_path)


def _print_written(written: dict) -> None:
    """The export payoff lines, shared by every export verb so ✓/dim reads
    the same everywhere."""
    if written:
        for path, count in written.items():
            print(f"{ui.glyph('✓', 'phosphor')}wrote {path} ({count} rows)")
    else:
        print(
            ui.style(
                "nothing written (empty projections leave existing files untouched)",
                "dim",
            )
        )


def _default_derivation_policy() -> DerivationPolicy:
    return DerivationPolicy()


def _parse_scope_time(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an RFC 3339 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed


_NON_EMPTY_ID_ADAPTER: TypeAdapter[NonEmptyId] = TypeAdapter(NonEmptyId)


def _prepare_store_command(args: SimpleNamespace) -> None:
    """Validate store-command semantics before settings or connectivity."""
    if args.command in {"quarantine", "release", "quarantine-inference-calls"}:
        # Use the fact model's canonical audit-reason validator at the CLI
        # trust boundary without constructing or persisting a placeholder fact.
        QuarantineRecord._reason_required(args.reason)
    if args.command in {"quarantine", "release"}:
        _NON_EMPTY_ID_ADAPTER.validate_python(args.fact_id)
    if args.command == "quarantine-log" and not args.all and args.tail < 1:
        raise ValueError("--tail must be >= 1")
    if args.command == "quarantine-inference-calls":
        if args.session_id is not None:
            _NON_EMPTY_ID_ADAPTER.validate_python(args.session_id)
        filters = _resolve_quarantine_inference_filters(args)
        args._quarantine_inference_filters = filters
        provider, between = filters
        if not (between or args.session_id or provider) and not args.all:
            raise ValueError(
                "no filters given — this would quarantine the org's every "
                "model-call fact; pass --all if that is what you mean"
            )
    if args.command == "derive":
        if args.sample < 0:
            raise ValueError("--sample must be zero or greater")
        policy = (
            load_derivation_policy(Path(args.policy))
            if args.policy
            else _default_derivation_policy()
        )
        scope = DerivationScope(
            since=_parse_scope_time(args.since, "--since"),
            until=_parse_scope_time(args.until, "--until"),
            users=args.users or None,
        )
        args._derivation = (policy, scope)


def cmd_derive(store: FactStore, org: str, args: SimpleNamespace) -> int:
    mirrors = _mirrors(getattr(args, "_mirror_path", None))
    if mirrors is None:
        return 1
    policy, scope = args._derivation
    destination = Path(args.out)
    with build_derived_bundle_context(
        store, mirrors, org, policy=policy, scope=scope
    ) as bundle:
        try:
            write_derived_bundle(bundle, destination)
        except OSError as exc:
            return _fail(str(exc))
        print(f"{ui.glyph('✓', 'phosphor')}wrote {destination}")
        print(f"attributed completions: {len(bundle.attributed_completions)}")
        print(f"rollouts: {len(bundle.rollouts)}")
        print(f"referenced inference calls: {len(bundle.inference_calls)}")
        print(f"skipped: {dict(bundle.skipped)}")
        print(f"excluded: {dict(bundle.excluded)}")
        print(f"fragmented: {dict(bundle.fragmented)}")
        print(f"policy digest: {bundle.policy.digest}")
        print(f"as of: {bundle.as_of.isoformat() if bundle.as_of else 'none'}")
    for name in (
        "manifest.json",
        "attributed_completions.jsonl",
        "rollouts.jsonl",
        "inference_calls.jsonl",
        "inference_call_identities.jsonl",
        "repository_identities.jsonl",
        "repository_renames.jsonl",
    ):
        with (destination / name).open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        print(f"sha256: {name} {digest}")
    if args.sample:
        for name in ("attributed_completions.jsonl", "rollouts.jsonl"):
            with (destination / name).open(encoding="utf-8") as handle:
                for line in islice(handle, args.sample):
                    print(f"sample {name}: {line}", end="")
    return 0


def _attributed_completion_pipeline(
    store: FactStore | None,
    mirrors: MirrorManager | None,
    org: str | None,
    out_dir: str,
    base_name: str,
    *,
    label: str,
    extra: dict | None = None,
    from_bundle: str | None = None,
    profile: str | None = None,
) -> int:
    """Project complete evidence groups from a validated, live bundle context."""
    from sediment_export.bounded_training import project_training_bundle

    with ExitStack() as contexts:
        if from_bundle is not None:
            bundle = contexts.enter_context(open_derived_bundle(Path(from_bundle)))
        else:
            if store is None or mirrors is None or org is None:
                raise ValueError("direct export requires the fact store and mirrors")
            bundle = contexts.enter_context(
                build_derived_bundle_context(
                    store, mirrors, org, policy=_default_derivation_policy()
                )
            )
        projection = contexts.enter_context(
            project_training_bundle(
                bundle, objective=base_name.replace("_", "-"), **(extra or {})
            )
        )
        split_enabled = bundle.policy.eval_fraction > 0
        if profile is not None:
            from sediment_export.compatibility import write_compatible_export

            # The consumer adapter reads the staged rows within the open context;
            # its own published view is the profile's declared envelope.
            summary = write_compatible_export(
                projection.rows,
                out_dir,
                profile,
                split_enabled=split_enabled,
                canonical_skipped=projection.skipped,
            )
            written = summary["written"]
            print(f"compatibility profile: {profile}")
            print(f"dataset diagnostics: {summary['diagnostics']}")
        else:
            result = write_jsonl(
                projection.rows,
                Path(out_dir) / f"{base_name}.jsonl",
                split_enabled=split_enabled,
                max_bytes=projection.remaining_bytes,
            )
            written = result.written
        count_str = ui.style(str(len(projection.rows)), "bleached", "bold")
        print(f"{label} projected: {count_str}  skipped: {dict(projection.skipped)}")
        _print_written(written)
    return 0


def _export_rlvr(
    store: FactStore | None, org: str | None, args: SimpleNamespace
) -> int:
    profile_name = getattr(args, "profile", None)
    if profile_name is not None:
        from sediment_export.compatibility import get_profile, require_dependencies

        profile = get_profile(profile_name, objective="rlvr")
        if profile.consumer != args.target:
            raise ValueError("profile and --target must name the same consumer")
        require_dependencies(profile)
    elif getattr(args, "consumer_config", None):
        raise ValueError("--consumer-config requires --profile")
    with ExitStack() as contexts:
        bundle = (
            contexts.enter_context(open_derived_bundle(Path(args.from_bundle)))
            if args.from_bundle
            else None
        )
        needs_mirror = bundle is None or args.target != "nemo-gym"
        mirrors = (
            _mirrors(getattr(args, "_mirror_path", None)) if needs_mirror else None
        )
        if needs_mirror and mirrors is None:
            return 1
        if profile_name is not None:
            from sediment_export.consumer_rlvr import (
                export_rlvr_profile,
                load_consumer_settings,
            )

            if bundle is None:
                bundle = contexts.enter_context(
                    build_derived_bundle_context(
                        store, mirrors, org, policy=_default_derivation_policy()
                    )
                )
            # The consumer adapter reads the validated file-backed bundle within
            # this context; its own hydrated view is the profile's envelope.
            summary = export_rlvr_profile(
                bundle,
                mirrors,
                args.out,
                profile_name,
                load_consumer_settings(getattr(args, "consumer_config", None)),
            )
            print(f"compatibility profile: {profile_name}")
            print(f"rows: {summary['rows']}  skipped: {summary['skipped']}")
            print(f"canonical skipped: {summary['canonical_skipped']}")
            print(f"fragmented: {summary['fragmented']}")
            print(f"dataset diagnostics: {summary['diagnostics']}")
            _print_written(summary["written"])
            return 0
        if bundle is not None:
            summary = export_rlvr_from_bundle(
                bundle,
                mirrors,
                args.out,
                target=args.target,
            )
        else:
            summary = export_rlvr(store, mirrors, org, args.out, target=args.target)
    print(f"rollouts derived: {ui.style(str(summary['rollouts']), 'bleached', 'bold')}")
    print(f"task rows: {summary['task_rows']}  skipped: {summary['task_skipped']}")
    print(
        f"rollout rows: {summary['rollout_rows']}  "
        f"skipped: {summary['rollout_skipped']}"
    )
    print(f"fragmented: {summary['fragmented']}")
    _print_written(summary["written"])
    if summary["environment_manifest"]:
        print(
            f"{ui.glyph('✓', 'phosphor')}wrote {summary['environment_manifest']} "
            "(experimental taskset manifest)"
        )
    return 0


def _export_recovery(store: FactStore, org: str, args: SimpleNamespace) -> int:
    mirrors = _mirrors(getattr(args, "_mirror_path", None))
    if mirrors is None:
        return 1
    fraction = DerivationPolicy().eval_fraction
    split_enabled = fraction > 0
    with store.read_snapshot() as snapshot:
        derivation = derive_recovery_result(snapshot, mirrors, org)
        inference_calls = {
            inference_fact_id(call): call for call in snapshot.read_inference_calls(org)
        }
    projection = project_recovery(derivation.pairs, inference_calls, fraction)
    rows = recovery_to_export_rows(projection.rows)
    result = write_jsonl(
        rows, Path(args.out) / "recovery.jsonl", split_enabled=split_enabled
    )
    pairs = ui.style(str(len(derivation.pairs)), "bleached", "bold")
    print(f"pairs derived: {pairs}  skipped: {dict(derivation.skipped)}")
    print(f"recovery rows: {len(projection.rows)}  skipped: {dict(projection.skipped)}")
    _print_written(result.written)
    return 0


def _store(handler, args):
    if getattr(args, "from_bundle", None):
        args._mirror_path = os.environ.get("SEDIMENT_MIRROR_PATH")
        return handler(None, None, args)
    _prepare_store_command(args)
    from sediment_api.config import settings
    from sediment_core import one_shot_fact_store

    args._mirror_path = settings.mirror_path
    with one_shot_fact_store(
        settings.database_url.get_secret_value(), operation=f"run {args.command}"
    ) as store:
        return handler(store, settings.org_id, args)


@cli.group(
    cls=LazyGroup,
    lazy={
        name: (module, "command", description)
        for name, (module, description) in _REPORTS.items()
    },
)
def report():
    """Read-only reports. An empty result exits 0."""


@cli.group()
def delivery():
    """Deliver prepared gateway and events requests."""


@delivery.command("enqueue", help="durably enqueue a bounded JSON request from stdin")
@click.option("--directory", help="private buffer (default: SEDIMENT_DELIVERY_DIR)")
@click.option(
    "--fallback-direct",
    is_flag=True,
    help="allow one best-effort send when buffering is disabled or storage fails",
)
def enqueue(**kwargs):
    from .delivery import run

    return run(SimpleNamespace(command="enqueue", **kwargs))


@delivery.command("status", help="inspect private buffer and worker state")
@click.option("--directory", help="private buffer (default: SEDIMENT_DELIVERY_DIR)")
def delivery_status(**kwargs):
    from .delivery import run

    return run(SimpleNamespace(command="status", **kwargs))


@delivery.command("replay", help="replay a bounded batch of due payloads")
@click.option("--directory", help="private buffer (default: SEDIMENT_DELIVERY_DIR)")
@click.option("--watch", is_flag=True, help="supervise replay until stopped")
@click.option(
    "--retry-blocked",
    is_flag=True,
    help="retry blocked payloads once; stop the existing worker first",
)
def replay(**kwargs):
    from .delivery import run

    return run(SimpleNamespace(command="replay", **kwargs))


@cli.command(
    "transcript",
    help="Read one hook event on stdin: a JSON object with session_id and transcript_path. Extract the Session's Edit observations from that agent transcript, and send them to SEDIMENT_OTLP_ENDPOINT. For Claude Code, also send Rejected edits and Retry linkages. Use snapshot for the PreToolUse hook to cache line hashes around an edit. Agent session-end hooks run this command. Run it yourself to recover a Session that ended without its extractor. The command always exits 0 and reports problems on stderr. If SEDIMENT_OTLP_ENDPOINT is unset, it does nothing.",
)
@click.argument("snapshot", required=False, type=click.Choice(["snapshot"]))
@click.option(
    "--agent",
    required=True,
    type=click.Choice(("claude-code", "codex", "pi")),
    help="agent harness that wrote the transcript",
)
def transcript(**kwargs):
    from .transcript import run

    return run(SimpleNamespace(**kwargs))


@cli.group(help="read selected Session evidence with operator authority")
def evidence():
    pass


@evidence.command(
    "inventory", help="print a complete bounded Session inventory as JSON"
)
@click.argument("session_id", metavar="SESSION")
def inventory(**kwargs):
    return evidence_command("inventory", **kwargs)


@evidence.command("inspect", help="print one Inference call's part manifest as JSON")
@click.argument("session_id", metavar="SESSION")
@click.argument("inference_call_id", metavar="INFERENCE_CALL")
def inspect(**kwargs):
    return evidence_command("inspect", **kwargs)


@evidence.command("fetch", help="write exact selected parts to a private local packet")
@click.argument("session_id", metavar="SESSION")
@click.option(
    "--references",
    metavar="PATH",
    required=True,
    help="version 1 selection JSON (64 KiB; 1–32 distinct references)",
)
@click.option(
    "--output",
    metavar="PATH",
    required=True,
    help="packet destination (0600; must not exist)",
)
def fetch(**kwargs):
    return evidence_command("fetch", **kwargs)


@cli.command(
    "quarantine",
    help="quarantine one fact by id",
    epilog="Tables: " + ", ".join(_TABLES),
)
@click.argument("table", metavar="TABLE", type=click.Choice(_TABLES))
@click.argument("fact_id")
@click.option("--reason", required=True)
def quarantine(**kwargs):
    return _store(
        cmd_quarantine_or_release, SimpleNamespace(command="quarantine", **kwargs)
    )


@cli.command(
    "release",
    help="release one quarantined fact by id",
    epilog="Tables: " + ", ".join(_TABLES),
)
@click.argument("table", metavar="TABLE", type=click.Choice(_TABLES))
@click.argument("fact_id")
@click.option("--reason", required=True)
def release(**kwargs):
    return _store(
        cmd_quarantine_or_release, SimpleNamespace(command="release", **kwargs)
    )


@cli.command("quarantine-log", help="the org's quarantine history")
@click.option("--tail", default=20, type=int, help="rows shown (default 20)")
@click.option("--all", is_flag=True, help="show the full history")
def quarantine_log(**kwargs):
    return _store(
        cmd_quarantine_log, SimpleNamespace(command="quarantine-log", **kwargs)
    )


@cli.command(
    "quarantine-inference-calls",
    help="bulk-quarantine inference calls by filter (dry-run by default)",
)
@click.option("--session-id")
@click.option(
    "--provider",
    metavar="{" + ",".join(provider.value for provider in GatewayProvider) + "}",
    help="gateway provider filter",
)
@click.option(
    "--between",
    nargs=2,
    metavar="FROM TO",
    help="ISO-8601 capture-time bounds, timezone-aware, inclusive",
)
@click.option("--all", is_flag=True, help="allow a filterless (org-wide) run")
@click.option("--apply", is_flag=True, help="write; without it, dry-run only")
@click.option("--reason", required=True)
def quarantine_inference_calls(**kwargs):
    return _store(
        cmd_quarantine_inference_calls,
        SimpleNamespace(command="quarantine-inference-calls", **kwargs),
    )


class DeriveCommand(OperatorCommand):
    def parse_args(self, ctx, args):
        # Expand each space-separated group for Click. Preserve argparse's
        # last-group-wins behaviour without hiding errors in earlier groups.
        expanded = []
        collecting = False
        size = 0
        for index, arg in enumerate(args):
            if arg == "--":
                expanded.extend(args[index:])
                break
            if is_option_token(arg):
                collecting = arg == "--users"
                if collecting:
                    size = 0
                elif arg.startswith("--users="):
                    size = 1
            elif collecting:
                if size:
                    expanded.append("--users")
                size += 1
            expanded.append(arg)
        rest = super().parse_args(ctx, expanded)
        if size:
            ctx.params["users"] = ctx.params["users"][-size:]
        return rest


@cli.command(
    "derive",
    cls=DeriveCommand,
    help="materialize a reviewed canonical derivation bundle",
)
@click.option("--out", required=True, help="new bundle directory")
@click.option("--policy", help="strict derivation policy TOML file")
@click.option("--since", help="inclusive RFC 3339 completion time")
@click.option("--until", help="exclusive RFC 3339 completion time")
@click.option(
    "--users",
    metavar="USER",
    help="space-separated user IDs (default: every user in the organization)",
    multiple=True,
)
@click.option(
    "--sample",
    metavar="N",
    default=0,
    type=int,
    help="print the first N canonical rows after writing",
)
def derive(**kwargs):
    return _store(cmd_derive, SimpleNamespace(command="derive", **kwargs))


@cli.group()
def export():
    """Run an export projection."""


def _export_attributed(store, org, args):
    objective = args.format.replace("-", "_")
    profile = getattr(args, "profile", None)
    if profile:
        from sediment_export.compatibility import get_profile, require_dependencies

        require_dependencies(get_profile(profile, objective=objective))
    needs_mirror = not args.from_bundle or objective == "diff_sft"
    mirrors = _mirrors(args._mirror_path) if needs_mirror else None
    if needs_mirror and mirrors is None:
        return 1
    policy = DPOPolicy if objective == "dpo" else SFTPolicy
    extra = {"policy": policy(recipe_id=args.recipe)}
    if objective == "diff_sft":
        extra["mirrors"] = mirrors
    return _attributed_completion_pipeline(
        store,
        mirrors,
        org,
        args.out,
        objective,
        label="pairs" if objective == "dpo" else "samples",
        extra=extra,
        from_bundle=args.from_bundle,
        profile=profile,
    )


_SFT_RECIPES = ("sft_curated", "sft_verified")
_FORMATS = {
    "rlvr": (_export_rlvr, (), "export one explicit RLVR target"),
    "dpo": (
        _export_attributed,
        ("dpo_human", "dpo_outcome"),
        "dpo.jsonl — chosen/rejected pairs",
    ),
    "sft": (
        _export_attributed,
        _SFT_RECIPES,
        "sft.jsonl — supervised training targets",
    ),
    "diff-sft": (
        _export_attributed,
        _SFT_RECIPES,
        "diff_sft.jsonl — per-commit, per-file training rows",
    ),
    "recovery": (
        _export_recovery,
        ("recovery_ci",),
        "recovery.jsonl — red-to-green CI-transition recovery pairs",
    ),
}


class ProfileChoice(click.Choice):
    """Keep migration guidance for retired profiles at the option boundary."""

    def __init__(self, objective):
        from sediment_export.compatibility import PROFILES

        self.objective = objective
        super().__init__([p.id for p in PROFILES if p.objective == objective])

    def convert(self, value, param, ctx):
        from sediment_export.compatibility import CompatibilityError, get_profile

        try:
            return get_profile(value, objective=self.objective).id
        except CompatibilityError as exc:
            self.fail(str(exc), param, ctx)


def _export_command(name, handler, recipes, description):
    def invoke(**kwargs):
        return _store(handler, SimpleNamespace(command="export", format=name, **kwargs))

    options = [click.Option(["--out"], required=True, help="output directory")]
    if recipes:
        options.append(
            click.Option(
                ["--recipe"],
                type=click.Choice(recipes),
                default=recipes[0],
                show_default=True,
                help="evidence recipe",
            )
        )
    if name != "recovery":
        options.append(
            click.Option(
                ["--from", "from_bundle"], help="validated derived bundle directory"
            )
        )
    if name == "rlvr":
        options.extend(
            [
                click.Option(
                    ["--target"],
                    type=click.Choice(["sediment", "swe-bench", "nemo-gym"]),
                    required=True,
                    help="explicit consumer contract",
                ),
                click.Option(
                    ["--consumer-config"],
                    help="JSON task and response configuration for the selected profile",
                ),
            ]
        )
    if name in {"dpo", "sft", "rlvr"}:
        options.append(
            click.Option(
                ["--profile"],
                type=ProfileChoice(name),
                help="exact optional consumer compatibility profile",
            )
        )
    return OperatorCommand(name, params=options, callback=invoke, help=description)


for name, spec in _FORMATS.items():
    export.add_command(_export_command(name, *spec))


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
                return _fail(exc.format_message())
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
                "Choose --target (sediment, swe-bench, nemo-gym). See docs/exports/rlvr-export.md",
                err=True,
            )
        raise SystemExit(2) from exc
    except (ClientError, DatabaseOperationError, OSError, ValueError) as exc:
        return _fail(str(exc))
    except RuntimeError as exc:
        # Loading migration errors imports Alembic even for help and hooks.
        from sediment_core.postgres_migrations import MigrationError

        if not isinstance(exc, MigrationError):
            raise
        return _fail(str(exc))


if __name__ == "__main__":
    sys.exit(main())
