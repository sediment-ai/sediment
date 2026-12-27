# SPDX-License-Identifier: AGPL-3.0-or-later
"""
GitHub forge webhook parsing: push payloads into Push facts, workflow_run
payloads into CIOutcome facts, pull_request payloads into PullRequestMerge
and PullRequestRevision facts, repository payloads into RepositoryRename
facts, plus X-Hub-Signature-256 verification.

Pure payload→fact translation — no I/O, no storage, no attribution at
ingest (ADR 0001). ``org_id`` arrives as a parameter: binding the tenant to
the webhook credential is the ingest routes' job. Pull request payloads capture
only immutable boundaries; correlation remains a Derivation.
https://docs.github.com/en/webhooks/webhook-events-and-payloads
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import TypeAdapter, ValidationError

from sediment_core import (
    CIOutcome,
    CIProvider,
    CIResult,
    ForgeProvider,
    ForgeHost,
    ProviderRepositoryId,
    RepositoryRename,
    PullRequestMerge,
    PullRequestRevision,
    Push,
    normalize_commit_sha,
    normalize_repo_slug,
    trim_identity,
)

logger = logging.getLogger("sediment.capture.github")

# GitHub's terminal vocabulary maps without collapsing non-verdict states.
# Any value outside the documented mappings remains UNKNOWN and survives
# verbatim on provider_result.
_RESULT_MAP = {
    "success": CIResult.PASSED,
    "failure": CIResult.FAILED,
    "cancelled": CIResult.CANCELLED,
    "timed_out": CIResult.TIMED_OUT,
    "skipped": CIResult.SKIPPED,
    "neutral": CIResult.NEUTRAL,
}

# PostgreSQL BIGINT is a signed 64-bit integer. Bound it here so a crafted
# payload degrades instead of failing at INSERT.
_INT64_MAX = 2**63 - 1


class PullRequestRevisionSkipReason(StrEnum):
    """Closed reasons for declining a pull request revision payload."""

    UNSUPPORTED_ACTION = "unsupported_pull_request_action"
    INVALID_BOUNDARY = "invalid_pull_request_revision_boundary"
    SYNCHRONIZE_HEAD_MISMATCH = "synchronize_head_mismatch"
    REPOSITORY_IDENTITY_ABSENT = "repository_identity_absent"
    REPOSITORY_IDENTITY_INVALID = "repository_identity_invalid"


class _RepositoryIdentityDeclined(Exception):
    def __init__(self, reason: RepositoryCaptureSkipReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


class RepositoryCaptureSkipReason(StrEnum):
    IDENTITY_ABSENT = "repository_identity_absent"
    IDENTITY_INVALID = "repository_identity_invalid"
    MALFORMED_DISCRIMINATOR = "malformed_discriminator"
    UNSUPPORTED_DISCRIMINATOR = "unsupported_discriminator"
    INVALID_RENAME_BOUNDARY = "invalid_repository_rename_boundary"
    NAME_UNCHANGED = "repository_name_unchanged"


_REPOSITORY_ID = TypeAdapter(ProviderRepositoryId)
_FORGE_HOST = TypeAdapter(ForgeHost)


def _repository_identity_fields(repository, *, org_id, github_host, role="repo"):
    """Capture one role; names and URLs never supply absent provider identity."""
    value = repository.get("id")
    reason = RepositoryCaptureSkipReason.IDENTITY_ABSENT
    if value is not None:
        try:
            # Repository IDs have a different contract from workflow/run IDs.
            if type(value) is int:
                value = str(value)
            identity = _REPOSITORY_ID.validate_python(value)
            host = _FORGE_HOST.validate_python(github_host)
        except (ValueError, ValidationError):
            reason = RepositoryCaptureSkipReason.IDENTITY_INVALID
        else:
            prefix = "head_repository" if role == "head_repo" else "repository"
            return {
                f"{prefix}_provider": ForgeProvider.GITHUB,
                f"{prefix}_host": host,
                f"{prefix}_id": identity,
            }, None
    logger.warning(
        "repository_identity_declined",
        extra={
            "org_id": org_id,
            "source": "github",
            "role": role,
            "reason": reason.value,
            "count": 1,
        },
    )
    return {}, reason


def sign_payload(payload_bytes: bytes | bytearray, secret: str) -> str:
    """Compute the ``X-Hub-Signature-256`` header value for a webhook body.

    The single source of truth for the signing scheme; ``verify_signature``
    and any caller that needs to *produce* a signature (e.g. the e2e driver)
    share it so the two can never drift.

    Accepts ``bytearray`` as well as ``bytes``: the API's capped body reader
    returns one to avoid a copy at the size ceiling, and ``hmac`` hashes any
    bytes-like to the same digest.
    """
    digest = hmac.new(secret.encode(), payload_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_signature(
    payload_bytes: bytes | bytearray, signature_header: str, secret: str
) -> bool:
    """Validate an X-Hub-Signature-256 header.

    Compares as bytes: ``hmac.compare_digest`` raises ``TypeError`` on
    non-ASCII ``str`` arguments, so a malformed (e.g. non-ASCII)
    attacker-controlled header would otherwise crash the caller with a 500
    instead of being rejected as an invalid signature (401). The comparison
    stays constant-time.
    """
    expected = sign_payload(payload_bytes, secret)
    return hmac.compare_digest(expected.encode(), (signature_header or "").encode())


def _required_text(value: object) -> str:
    """Required string fields use their schema's empty value when malformed."""
    return value if isinstance(value, str) else ""


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _path_or_none(value: object) -> str | None:
    """Stripped non-empty string or None — workflow_path's absent form is
    None, never ''."""
    value = _str_or_none(value)
    if value is None:
        return None
    return trim_identity(value) or None


def _github_id_or_none(value: object) -> str | None:
    """A positive GitHub integer id, or a non-empty string spelling."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        return trim_identity(value) or None
    return None


def _positive_int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value <= _INT64_MAX else None


def _head_repository_deleted(head: dict[str, object]) -> bool:
    """GitHub sets ``head.repo: null`` once a pull request's source fork no
    longer exists. The base, head ref, and SHA remain valid evidence. A
    missing or malformed ``repo`` is not a deletion."""
    return "repo" in head and head["repo"] is None


def _repo_slug_or_absent(value: object) -> str | None:
    """``owner/repo`` lowercased, or None when a crafted payload's full_name
    has no usable shape. The missing-repo warnings downstream are the trail; a
    junk repo must degrade, never raise at fact construction."""
    try:
        return normalize_repo_slug(_required_text(value))
    except ValueError:
        return None


def _push_commits(payload: dict[str, object], head: str) -> dict[str, object]:
    """GitHub caps commits at 2,048. distinct_size counts a different population.

    A list without the pushed head can't be complete. Only a declared total of
    zero explains an empty one: a new branch and a forced rewind also send none.
    """
    entries = payload.get("commits")
    size = payload.get("size")
    total = size if type(size) is int and 0 <= size <= _INT64_MAX else None
    commits: list[str] = []
    if isinstance(entries, list):
        for item in entries:
            try:
                sha = normalize_commit_sha(
                    _required_text(item.get("id") if isinstance(item, dict) else None)
                )
            except ValueError:
                continue
            if sha.strip("0"):
                commits.append(sha)
    count = len(commits)
    coverage = "unknown"
    if total is not None and total < count:
        # The contradictory total cannot bound the observed evidence.
        total = None
    elif total is not None and total > count:
        coverage = "partial"
    elif isinstance(entries, list):
        if len(entries) != count or len(set(commits)) != count:
            if total is None:
                coverage = "partial"
        elif count < 2048 and (
            (head in commits and ("size" not in payload or total is not None))
            or total == 0
        ):
            coverage = "complete"
    return dict(
        commit_shas=commits, commit_coverage=coverage, declared_commit_count=total
    )


def parse_push_result(
    payload: dict[str, object], *, org_id: str, github_host: str = "github.com"
) -> tuple[Push | None, RepositoryCaptureSkipReason | None]:
    """Parse a GitHub push webhook payload into a Push fact and optional identity skip reason.

    Returns ``(None, None)`` when there is nothing to correlate: a non-branch
    ref, a branch deletion, a falsy or invalid ``after`` SHA, or an invalid
    fact. Returns ``(None, reason)`` when repository identity is absent or
    malformed.
    """
    ref = _required_text(payload.get("ref"))
    if not ref.startswith("refs/heads/"):
        return None, None
    if not payload.get("after"):  # None / "" / 0 / False → nothing to correlate
        return None, None
    after = _required_text(payload.get("after"))
    # Branch deletion: the documented `deleted` flag (exact bool — a crafted
    # string like "false" must not skip a real push) plus the all-zeros sha
    # backstop, hash-size agnostic (40 for SHA-1, 64 for SHA-256).
    if payload.get("deleted") is True or (after and after.strip("0") == ""):
        return None, None

    # A malformed sha must skip-and-warn, never raise: both shas are
    # uq_pushes_natural components and Push validates them, so a crafted
    # signature-valid payload would otherwise 500 at construction.
    # You cannot 422 a webhook into correctness.
    try:
        before = normalize_commit_sha(_required_text(payload.get("before")))
        after = normalize_commit_sha(after)
    except ValueError:
        logger.warning("push_invalid_sha", extra={"org_id": org_id, "ref": ref})
        return None, None

    repository = payload.get("repository")
    repository = repository if isinstance(repository, dict) else {}
    identity, reason = _repository_identity_fields(
        repository, org_id=org_id, github_host=github_host
    )
    if reason is not None:
        return None, reason
    repo = _repo_slug_or_absent(repository.get("full_name"))
    if not repo:
        # Stored anyway (facts first; quarantine covers bad facts) but the
        # mirror cannot fetch a repo-less push — leave a trail.
        logger.warning("push_missing_repo", extra={"org_id": org_id, "ref": ref})
    try:
        return (
            Push(
                org_id=org_id,
                **identity,
                provider=ForgeProvider.GITHUB,
                repo=repo,
                clone_url=_required_text(repository.get("clone_url")),
                ref=ref,
                # GitHub sends all zeros when the push created the branch.
                before_sha=before if before.strip("0") else None,
                after_sha=after,
                forced=payload.get("forced") is True,
                **_push_commits(payload, after),
            ),
            None,
        )
    except ValidationError:
        logger.warning(
            "push_invalid_fact",
            extra={
                "org_id": org_id,
                "source": "github",
                "record_position": 0,
                "reason": "invalid_fact",
            },
        )
        return None, None


def parse_push(
    payload: dict[str, object], *, org_id: str, github_host: str = "github.com"
) -> Push | None:
    """Parse a GitHub push webhook payload into a Push fact."""
    return parse_push_result(payload, org_id=org_id, github_host=github_host)[0]


@dataclass(frozen=True)
class _PRBoundary:
    repository: dict[str, object]
    head_repository: dict[str, object]
    repo: str | None
    head_repo: str | None
    pr_number: int | None
    head_ref: str | None
    base_ref: str | None
    head: dict[str, object]
    base: dict[str, object]


def _extract_pr_boundary(
    payload: dict[str, object], pull_request: dict[str, object]
) -> _PRBoundary:
    repository = payload.get("repository")
    repository = repository if isinstance(repository, dict) else {}
    head = pull_request.get("head")
    head = head if isinstance(head, dict) else {}
    head_repository = head.get("repo")
    head_repository = head_repository if isinstance(head_repository, dict) else {}
    base = pull_request.get("base")
    base = base if isinstance(base, dict) else {}
    return _PRBoundary(
        repository=repository,
        head_repository=head_repository,
        repo=_repo_slug_or_absent(_str_or_none(repository.get("full_name"))),
        head_repo=_repo_slug_or_absent(_str_or_none(head_repository.get("full_name"))),
        pr_number=_positive_int_or_none(pull_request.get("number")),
        head_ref=_path_or_none(head.get("ref")),
        base_ref=_path_or_none(base.get("ref")),
        head=head,
        base=base,
    )


def _pr_common_kwargs(
    boundary: _PRBoundary,
    *,
    org_id: str,
    github_host: str,
    source_event_id: str | None,
    kind: str,
) -> dict[str, object]:
    head_sha_value = _str_or_none(boundary.head.get("sha"))
    base_sha_value = _str_or_none(boundary.base.get("sha"))
    if head_sha_value is None or base_sha_value is None:
        raise ValueError("non-string commit sha")
    head_sha = normalize_commit_sha(head_sha_value)
    base_sha = normalize_commit_sha(base_sha_value)
    head_deleted = _head_repository_deleted(boundary.head)
    if (
        not boundary.repo
        or (not boundary.head_repo and not head_deleted)
        or boundary.pr_number is None
        or not boundary.head_ref
        or not boundary.base_ref
    ):
        raise ValueError(f"incomplete {kind} boundary")
    repo_identity, repo_reason = _repository_identity_fields(
        boundary.repository, org_id=org_id, github_host=github_host
    )
    if repo_reason is not None:
        raise _RepositoryIdentityDeclined(repo_reason)
    if head_deleted:
        head_identity = dict.fromkeys(
            (
                "head_repository_provider",
                "head_repository_host",
                "head_repository_id",
            )
        )
    else:
        head_identity, head_reason = _repository_identity_fields(
            boundary.head_repository,
            org_id=org_id,
            github_host=github_host,
            role="head_repo",
        )
        if head_reason is not None:
            raise _RepositoryIdentityDeclined(head_reason)
    return {
        "org_id": org_id,
        **repo_identity,
        "provider": ForgeProvider.GITHUB,
        "repo": boundary.repo,
        "pr_number": boundary.pr_number,
        "head_repo": boundary.head_repo,
        **head_identity,
        "head_ref": boundary.head_ref,
        "head_sha": head_sha,
        "base_ref": boundary.base_ref,
        "base_sha": base_sha,
        "source_event_id": _path_or_none(source_event_id),
    }


def _decline_github_action(action: object, *, org_id: str) -> None:
    logger.info(
        "github_action_declined",
        extra={
            "org_id": org_id,
            "source": "github",
            "record_position": 0,
            "reason": "unsupported_discriminator"
            if isinstance(action, str)
            else "malformed_discriminator",
        },
    )


def parse_pull_request_merge_result(
    payload: dict[str, object],
    *,
    org_id: str,
    source_event_id: str | None = None,
    github_host: str = "github.com",
) -> tuple[PullRequestMerge | None, RepositoryCaptureSkipReason | None]:
    """Parse a merged GitHub pull request and return any repository identity skip reason."""
    action = payload.get("action")
    if not isinstance(action, str) or action != "closed":
        _decline_github_action(action, org_id=org_id)
        return None, None
    pull_request = payload.get("pull_request")
    if not isinstance(pull_request, dict) or pull_request.get("merged") is not True:
        return None, None
    boundary = _extract_pr_boundary(payload, pull_request)
    try:
        common = _pr_common_kwargs(
            boundary,
            org_id=org_id,
            github_host=github_host,
            source_event_id=source_event_id,
            kind="merge",
        )
        merge_commit_sha_value = _str_or_none(pull_request.get("merge_commit_sha"))
        if merge_commit_sha_value is None:
            raise ValueError("non-string commit sha")
        merged_at_value = _path_or_none(pull_request.get("merged_at"))
        if merged_at_value is None:
            raise ValueError("missing merged_at")
        merged_at = datetime.fromisoformat(merged_at_value.replace("Z", "+00:00"))
        if merged_at.tzinfo is None or merged_at.utcoffset() is None:
            raise ValueError("naive merged_at")
        return (
            PullRequestMerge(
                **common,
                merge_commit_sha=normalize_commit_sha(merge_commit_sha_value),
                merged_at=merged_at,
                occurred_at=merged_at,
            ),
            None,
        )
    except _RepositoryIdentityDeclined as exc:
        return None, exc.reason
    except (ValueError, ValidationError):
        logger.warning(
            "pull_request_merge_invalid_boundary",
            extra={
                "org_id": org_id,
                "repo": boundary.repo,
                "pr_number": boundary.pr_number,
            },
        )
        return None, None


def parse_pull_request_merge(
    payload: dict[str, object],
    *,
    org_id: str,
    source_event_id: str | None = None,
    github_host: str = "github.com",
) -> PullRequestMerge | None:
    """Parse a merged GitHub pull request into its immutable merge boundary."""
    return parse_pull_request_merge_result(
        payload,
        org_id=org_id,
        source_event_id=source_event_id,
        github_host=github_host,
    )[0]


def parse_pull_request_revision(
    payload: dict[str, object],
    *,
    org_id: str,
    source_event_id: str | None = None,
    github_host: str = "github.com",
) -> tuple[PullRequestRevision | None, PullRequestRevisionSkipReason | None]:
    """Parse an observed GitHub pull request head into an immutable Fact."""
    action = payload.get("action")
    if not isinstance(action, str) or action not in {"opened", "synchronize"}:
        _decline_github_action(action, org_id=org_id)
        return None, PullRequestRevisionSkipReason.UNSUPPORTED_ACTION
    pull_request = payload.get("pull_request")
    boundary = _extract_pr_boundary(
        payload, pull_request if isinstance(pull_request, dict) else {}
    )
    try:
        common = _pr_common_kwargs(
            boundary,
            org_id=org_id,
            github_host=github_host,
            source_event_id=source_event_id,
            kind="revision",
        )
        previous_head_sha = None
        if action == "synchronize":
            after_value = _str_or_none(payload.get("after"))
            before_value = _str_or_none(payload.get("before"))
            if after_value is None or before_value is None:
                raise ValueError("missing synchronize head chain")
            after_sha = normalize_commit_sha(after_value)
            previous_head_sha = normalize_commit_sha(before_value)
            if after_sha != common["head_sha"]:
                logger.warning(
                    "pull_request_revision_synchronize_head_mismatch",
                    extra={
                        "org_id": org_id,
                        "repo": boundary.repo,
                        "pr_number": boundary.pr_number,
                    },
                )
                return None, PullRequestRevisionSkipReason.SYNCHRONIZE_HEAD_MISMATCH
        return PullRequestRevision(**common, previous_head_sha=previous_head_sha), None
    except _RepositoryIdentityDeclined as exc:
        return None, PullRequestRevisionSkipReason(exc.reason.value)
    except (ValueError, ValidationError):
        logger.warning(
            "pull_request_revision_invalid_boundary",
            extra={
                "org_id": org_id,
                "repo": boundary.repo,
                "pr_number": boundary.pr_number,
            },
        )
        return None, PullRequestRevisionSkipReason.INVALID_BOUNDARY


def _completion_time(run: dict[str, object]) -> datetime | None:
    """Only an explicit completion timestamp qualifies. Standard runs omit it."""
    value = _str_or_none(run.get("completed_at"))
    if value is None:
        return None
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is not None:
            return result.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def parse_workflow_run_result(
    payload: dict[str, object],
    *,
    org_id: str,
    source_event_id: str | None = None,
    github_host: str = "github.com",
) -> tuple[CIOutcome | None, RepositoryCaptureSkipReason | None]:
    """Parse a GitHub workflow_run webhook payload and return any identity skip reason."""
    if payload.get("action") != "completed":
        return None, None

    run = payload.get("workflow_run")
    run = run if isinstance(run, dict) else {}
    repository = payload.get("repository")
    repository = repository if isinstance(repository, dict) else {}
    repo = _repo_slug_or_absent(repository.get("full_name"))
    raw_run_id = run.get("id")
    run_id = _github_id_or_none(raw_run_id)
    if run_id is None:
        logger.warning("workflow_run_invalid_run_id", extra={"org_id": org_id})
        return None, None

    # Widened from "empty" to "not a valid CommitSha": a junk head_sha used
    # to store a CIOutcome that could never join a commit — the failure
    # surfaced months later as a coverage gap, not an error.
    try:
        head_sha = normalize_commit_sha(_required_text(run.get("head_sha")))
    except ValueError:
        logger.warning(
            "workflow_run_invalid_sha",
            extra={"org_id": org_id, "repo": repo, "run_id": raw_run_id},
        )
        return None, None
    if not repo:
        # Stored anyway (facts first; quarantine covers bad facts) but the
        # mirror can never resolve workflow_path without a repo — leave a trail.
        logger.warning(
            "workflow_run_missing_repo", extra={"org_id": org_id, "run_id": run_id}
        )

    identity, reason = _repository_identity_fields(
        repository, org_id=org_id, github_host=github_host
    )
    if reason is not None:
        return None, reason

    conclusion = _path_or_none(run.get("conclusion"))
    html_url = _str_or_none(run.get("html_url")) or ""
    run_url = trim_identity(html_url) or None

    try:
        return (
            CIOutcome(
                org_id=org_id,
                provider=CIProvider.GITHUB_ACTIONS,
                **identity,
                run_id=run_id,
                run_attempt=_positive_int_or_none(run.get("run_attempt")),
                repo=repo,
                commit_sha=head_sha,
                branch=_required_text(run.get("head_branch")),
                result=_RESULT_MAP.get(conclusion or "", CIResult.UNKNOWN),
                workflow_name=_required_text(run.get("name")),
                workflow_id=_github_id_or_none(run.get("workflow_id")),
                # Whitespace-only degrades to absent: the model strips, and a
                # stored "" is a different spelling of None that the comment on
                # CIOutcome.workflow_path promises the parsers never produce.
                workflow_path=_path_or_none(run.get("path")),
                run_url=run_url,
                provider_result=conclusion,
                source_event_type="github.workflow_run.completed",
                source_event_id=_path_or_none(source_event_id),
                # GitHub Actions runs on the forge instance that signed this.
                ci_instance_host=identity["repository_host"],
                pr_numbers=_pull_request_numbers(run),
                occurred_at=_completion_time(run),
                raw=run,
            ),
            None,
        )
    except ValidationError:
        logger.warning(
            "workflow_run_invalid_fact",
            extra={
                "org_id": org_id,
                "source": "github",
                "record_position": 0,
                "reason": "invalid_fact",
            },
        )
        return None, None


def parse_workflow_run(
    payload: dict[str, object],
    *,
    org_id: str,
    source_event_id: str | None = None,
    github_host: str = "github.com",
) -> CIOutcome | None:
    """Parse a GitHub workflow_run webhook payload into a CIOutcome fact."""
    return parse_workflow_run_result(
        payload,
        org_id=org_id,
        source_event_id=source_event_id,
        github_host=github_host,
    )[0]


def parse_repository_rename(
    payload: dict[str, object],
    *,
    org_id: str,
    source_event_id: str | None = None,
    github_host: str = "github.com",
) -> tuple[RepositoryRename | None, RepositoryCaptureSkipReason | None]:
    """Capture a named transition, without guessing when GitHub performed it."""
    action = payload.get("action")
    if not isinstance(action, str) or action != "renamed":
        reason = (
            RepositoryCaptureSkipReason.UNSUPPORTED_DISCRIMINATOR
            if isinstance(action, str)
            else RepositoryCaptureSkipReason.MALFORMED_DISCRIMINATOR
        )
    else:
        repository = payload.get("repository")
        repository = repository if isinstance(repository, dict) else {}
        identity, reason = _repository_identity_fields(
            repository, org_id=org_id, github_host=github_host
        )
        if reason is not None:
            return None, reason
        try:
            old_name = payload["changes"]["repository"]["name"]["from"]
            full_name = repository["full_name"]
            if not isinstance(old_name, str) or not isinstance(full_name, str):
                raise ValueError
            new_repo = normalize_repo_slug(full_name)
            old_repo = normalize_repo_slug(f"{new_repo.split('/')[0]}/{old_name}")
            if old_repo == new_repo:
                reason = RepositoryCaptureSkipReason.NAME_UNCHANGED
            else:
                return RepositoryRename(
                    org_id=org_id,
                    **identity,
                    old_repo=old_repo,
                    new_repo=new_repo,
                    source_event_id=_path_or_none(source_event_id),
                ), None
        except (KeyError, TypeError, ValueError, ValidationError):
            reason = RepositoryCaptureSkipReason.INVALID_RENAME_BOUNDARY
    logger.warning(
        "repository_rename_declined",
        extra={
            "org_id": org_id,
            "source": "github",
            "record_position": 0,
            "reason": reason.value,
            "count": 1,
        },
    )
    return None, reason


def _pull_request_numbers(run: dict[str, object]) -> list[int]:
    """Every usable pull request number; a malformed entry costs only itself."""
    linked = run.get("pull_requests")
    return [
        number
        for item in (linked if isinstance(linked, list) else [])
        if isinstance(item, dict)
        and (number := _positive_int_or_none(item.get("number"))) is not None
    ]
