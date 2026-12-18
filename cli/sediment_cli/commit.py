# SPDX-License-Identifier: AGPL-3.0-or-later
"""Inspect a commit through the authenticated API."""

from __future__ import annotations

from urllib.parse import urlencode

import click
from pydantic import BaseModel
from sediment_core import ForgeProvider

from . import ui
from ._commands import operator_command, parse_scope_time
from .client import ClientError, get_json, maybe_warn_version_skew, validate_response


class _Outcome(BaseModel):
    result: str
    workflow_name: str


class _Call(BaseModel):
    inference_call_id: str
    session_id: str
    gateway_provider: str
    model_provider: str | None
    model: str
    attribution_source: str


class _RepoKey(BaseModel):
    provider: str
    host: str
    repository_id: str


class _Observation(BaseModel):
    session_id: str


class _Repository(BaseModel):
    repo: str
    repository_identity: _RepoKey | None = None
    observed_sessions: list[_Observation] = []
    session_commit_unobserved: int = 0
    inference_calls: list[_Call] = []
    decisions: int
    ci_outcomes: list[_Outcome] = []


class _Commit(BaseModel):
    commit_sha: str
    repos: list[_Repository] = []
    repository_skipped: dict[str, int] = {}
    unresolved_ci_outcomes: list[_Outcome] = []


@operator_command(
    "commit",
    help="Use an operator login to read Attribution, decisions and CI outcomes for a full 40- or 64-character commit SHA.",
    epilog='sediment commit "$(git rev-parse HEAD)"',
)
@click.argument("sha")
@click.option("--repo", help="Repository name. Supply its identity if ambiguous.")
@click.option(
    "--repository-provider",
    type=click.Choice([p.value for p in ForgeProvider]),
    help="forge provider (requires host and ID)",
)
@click.option("--repository-host", help="forge hostname (requires provider and ID)")
@click.option("--repository-id", help="Repository ID (requires provider and host).")
@click.option("--as-of", help="Latest evidence time (RFC 3339 with offset).")
def commit(sha: str, **selectors: str | None) -> None:
    identity = [
        selectors[key]
        for key in ("repository_provider", "repository_host", "repository_id")
    ]
    if 0 < identity.count(None) < 3:
        raise ClientError(
            "repository identity requires all three flags. Supply --repository-provider, --repository-host and --repository-id."
        )
    if as_of := parse_scope_time(selectors["as_of"], "as_of"):
        selectors["as_of"] = as_of.isoformat()
    query = urlencode({k: v for k, v in selectors.items() if v is not None})
    path = f"/query/commit/{sha}"
    maybe_warn_version_skew()
    data = validate_response(_Commit, get_json(f"{path}?{query}" if query else path))
    for reason, count in sorted(data.repository_skipped.items()):
        print(f"{ui.printable_text(reason)}: {ui.number(count)}")
    for outcome in data.unresolved_ci_outcomes:
        print(
            ui.printable_text(
                f"unresolved repository: ci {outcome.result} {outcome.workflow_name}"
            )
        )
    sha = ui.heading(ui.printable_text(data.commit_sha))
    if not data.repos:
        print(f"{sha}: no attributions")
        ui.note(
            "Check the commit SHA, repository identity and capture setup with sediment doctor ."
        )
        return
    print(sha)
    for repo in data.repos:
        label = repo.repo
        if key := repo.repository_identity:
            label += f" ({key.provider} {key.host} repository {key.repository_id})"
        print(f"  {ui.style(ui.printable_text(label), 'sandstone')}")
        for session in repo.observed_sessions:
            print(f"    observed Session: {ui.printable_text(session.session_id)}")
        if not repo.observed_sessions:
            print("    Session observations: unavailable")
        if repo.session_commit_unobserved:
            print(
                f"    session_commit_unobserved: {ui.number(repo.session_commit_unobserved)}"
            )
        for call in repo.inference_calls:
            model = ui.printable_text(
                f"{call.gateway_provider}/{call.model_provider or '-'}/{call.model}"
            )
            print(
                f"    {ui.printable_text(call.inference_call_id)}  {ui.style(model, 'dim')}  "
                f"session={ui.printable_text(call.session_id)}  attribution={ui.printable_text(call.attribution_source)} (inferred call/file)"
            )
        print(f"    decisions: {ui.number(repo.decisions)}")
        for outcome in repo.ci_outcomes:
            color = {"passed": "phosphor", "failed": "iron-oxide"}.get(
                outcome.result, "dim"
            )
            print(
                f"    ci {ui.style(ui.printable_text(outcome.result), color)} {ui.printable_text(outcome.workflow_name)}"
            )
