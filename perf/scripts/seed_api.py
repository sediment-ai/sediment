#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Seed a local Sediment API with diverse Facts for load and contract tests.

Rebuilds the seed catalog from the fixed seed inputs and writes it to a
gitignored results path. Uses only HTTP ingest against a loopback API.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parents[1]
for _path in (_SCRIPT_DIR, _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from catalog_io import catalog_path  # noqa: E402
from sim.capacity_workload import payloads  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"


def _post(base: str, path: str, token: str, body: object) -> tuple[int, object]:
    data = json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw) if raw else {"detail": raw.decode()}
        except json.JSONDecodeError:
            payload = {"detail": raw.decode("utf-8", "replace")}
        return exc.code, payload


def build_seed_catalog(
    *,
    sessions: int,
    calls: int,
    ci_repos: int,
    seed: int,
) -> dict[str, object]:
    """Build the load catalog from the same fixed seed inputs as ingest."""
    developers = max(2, sessions // 3)
    session_ids = [
        str(
            next(
                payloads(
                    session,
                    calls,
                    seed=seed,
                    developers=developers,
                    per_developer=3,
                )
            )["trace_id"]
        )
        for session in range(sessions)
    ]
    ci_runs: list[dict[str, str]] = []
    commit_shas: list[str] = []
    for index in range(ci_repos):
        sha = f"{index + 1:040x}"
        commit_shas.append(sha)
        result = "failed" if index % 5 == 0 else "passed"
        ci_runs.append(
            {
                "provider": "jenkins",
                "run_id": f"perf-run-{index:04d}",
                "repo": f"synthetic/tasks-{index % 17}",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": str(520 + index),
                "commit_sha": sha,
                "result": result,
            }
        )
    path_sessions = [sid for sid in session_ids if "/" not in sid]
    return {
        "sessions": session_ids,
        "path_sessions": path_sessions,
        "commit_shas": commit_shas,
        "ci_runs": ci_runs,
        "primary_repo": {
            "repo": ci_runs[0]["repo"],
            "repository_provider": "github",
            "repository_host": "github.com",
            "repository_id": ci_runs[0]["repository_id"],
        },
        "failed_ci": [row for row in ci_runs if row["result"] == "failed"][:50],
        "seed": seed,
        "sessions_count": len(session_ids),
        "ci_count": len(ci_runs),
    }


def encode_catalog(catalog: dict[str, object]) -> str:
    return json.dumps(catalog, indent=2, sort_keys=True) + "\n"


def _get(base: str, path: str, token: str | None) -> tuple[int, dict[str, str], bytes]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base.rstrip("/") + path, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return (
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            {k.lower(): v for k, v in exc.headers.items()},
            exc.read(),
        )


def _historical_call(sid: str, call_key: str) -> dict[str, object]:
    payload = {
        "id": f"chatcmpl-{call_key}",
        "litellm_call_id": call_key,
        "trace_id": sid,
        "end_user": "capacity/developer-0001",
        "messages": [{"role": "user", "content": "perf lock redelivery"}],
        "response": {
            "id": f"chatcmpl-{call_key}",
            "choices": [
                {
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                    "index": 0,
                }
            ],
            "created": 1735689600,
        },
        "startTime": 1735689600,
        "endTime": 1735689601,
        "completionStartTime": 1735689600.5,
        "response_time": 0.5,
        "status": "success",
        "status_fields": {"llm_api_status": "success"},
        "metadata": {
            "user_api_key_user_id": "capacity/developer-0001",
            "user_api_key_end_user_id": "capacity/developer-0001",
            "requester_metadata": {
                "user_id": "capacity/developer-0001",
                "session_id": sid,
            },
        },
        "hidden_params": {},
    }
    return {
        "provider": "litellm",
        "session_id": sid,
        "user_id": payload["end_user"],
        "payload": payload,
    }


def _seed_lock_history(base: str, token: str, sessions: list[str]) -> None:
    # The original lock followed a mixed k6 run. Reproduce its Facts once,
    # before measurement. The inference list preserves per-Session order.
    history = json.loads((FIXTURES / "lock_history.json").read_text())
    calls = [
        (sessions[row["session_index"]], f"perf-k6-{row['iteration']}-{vu}")
        for row in history
        for vu in row["vus"]
    ]
    calls.append((sessions[1], "capacity/history/call-perf-lock-0"))
    for sid, key in calls:
        status, body = _post(base, "/ingest/gateway", token, _historical_call(sid, key))
        if status != 200:
            raise RuntimeError(f"history seed failed {key=} {status=} {body=}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", default=os.environ.get("PERF_BASE_URL", "http://127.0.0.1:18000")
    )
    parser.add_argument(
        "--operator-token",
        default=os.environ.get("PERF_OPERATOR_TOKEN")
        or os.environ.get("SEDIMENT_OPERATOR_TOKEN", ""),
    )
    parser.add_argument(
        "--ingest-token",
        default=os.environ.get("PERF_INGEST_TOKEN")
        or os.environ.get("SEDIMENT_API_BEARER_TOKEN", ""),
    )
    parser.add_argument("--sessions", type=int, default=24)
    parser.add_argument("--calls", type=int, default=12)
    parser.add_argument("--ci-repos", type=int, default=400)
    parser.add_argument("--seed", type=int, default=520)
    parser.add_argument("--lock-history", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/?", args.base_url):
        parser.error("use a disposable loopback server at http://127.0.0.1:PORT")
    if args.lock_history and (args.sessions, args.calls, args.ci_repos, args.seed) != (
        24,
        12,
        400,
        520,
    ):
        parser.error(
            "the frozen contract requires 24 Sessions, 12 calls, 400 CI repos and seed 520"
        )
    if not args.operator_token or not args.ingest_token:
        print("operator and ingest tokens are required", file=sys.stderr)
        return 2

    session_ids: list[str] = []
    call_ids: dict[str, list[str]] = {}
    commit_shas: list[str] = []
    ci_runs: list[dict[str, str]] = []

    print(f"seeding gateway calls sessions={args.sessions} calls={args.calls}")
    for session in range(args.sessions):
        for turn, payload in enumerate(
            payloads(
                session,
                args.calls,
                seed=args.seed,
                developers=max(2, args.sessions // 3),
                per_developer=3,
            )
        ):
            sid = payload["trace_id"]
            if turn == 0:
                session_ids.append(sid)
                call_ids[sid] = []
            status, body = _post(
                args.base_url,
                "/ingest/gateway",
                args.ingest_token,
                {
                    "provider": "litellm",
                    "session_id": sid,
                    "user_id": payload["end_user"],
                    "payload": payload,
                },
            )
            if status != 200:
                print(
                    f"gateway failed session={session} turn={turn} status={status} body={body}",
                    file=sys.stderr,
                )
                return 1
            if isinstance(body, dict) and body.get("fact_id"):
                call_ids[sid].append(str(body["fact_id"]))

    print(f"seeding CI outcomes repos={args.ci_repos}")
    for index in range(args.ci_repos):
        sha = f"{index + 1:040x}"
        commit_shas.append(sha)
        result = "failed" if index % 5 == 0 else "passed"
        run_id = f"perf-run-{index:04d}"
        repo_id = str(520 + index)
        status, body = _post(
            args.base_url,
            "/ingest/ci",
            args.ingest_token,
            {
                "provider": "jenkins",
                "run_id": run_id,
                "run_attempt": 1,
                "repo": f"synthetic/tasks-{index % 17}",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": repo_id,
                "commit_sha": sha,
                "branch": "main",
                "workflow_name": f"ci-{index % 11}",
                "result": result,
            },
        )
        if status != 200:
            print(
                f"ci failed index={index} status={status} body={body}", file=sys.stderr
            )
            return 1
        ci_runs.append(
            {
                "provider": "jenkins",
                "run_id": run_id,
                "repo": f"synthetic/tasks-{index % 17}",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": repo_id,
                "commit_sha": sha,
                "result": result,
            }
        )

    print("seeding session commit observations and decisions")
    events: list[dict[str, object]] = []
    for index, sid in enumerate(session_ids[: min(12, len(session_ids))]):
        sha = commit_shas[index % len(commit_shas)]
        repo_index = index % args.ci_repos
        events.append(
            {
                "kind": "session_commit_observation",
                "session_id": sid,
                "repo": f"synthetic/tasks-{repo_index % 17}",
                "commit_sha": sha,
                "source_push_id": f"perf-push-{index:04d}",
                "repository_provider": "github",
                "repository_host": "github.com",
                "repository_id": str(520 + repo_index),
            }
        )
        events.append(
            {
                "kind": "developer_decision",
                "session_id": sid,
                "user_id": f"capacity/developer-{(index % 4):04d}",
                "agent_harness": "pi",
                "file_path": f"/repo/tasks_{index}.py",
                "accepted": index % 2 == 0,
                "explicit": True,
                "interaction_mode": "agent",
                "call_id": f"perf-call-{index}",
                "tool_name": "edit",
                "occurred_at": "2025-01-02T12:00:00+00:00",
            }
        )
    # Batch in chunks of 50.
    for start in range(0, len(events), 50):
        status, body = _post(
            args.base_url,
            "/v1/events",
            args.ingest_token,
            {"schema_version": 1, "events": events[start : start + 50]},
        )
        if status != 200:
            print(f"events failed status={status} body={body}", file=sys.stderr)
            return 1

    if args.lock_history:
        _seed_lock_history(args.base_url, args.ingest_token, session_ids)

    # Path-parameter routes cannot carry '/' (Starlette rejects %2F in segments).
    path_sessions = [sid for sid in session_ids if "/" not in sid]
    if not path_sessions:
        print("no slash-free session ids available for path routes", file=sys.stderr)
        return 1
    catalog = build_seed_catalog(
        sessions=args.sessions,
        calls=args.calls,
        ci_repos=args.ci_repos,
        seed=args.seed,
    )
    if catalog["sessions"] != session_ids or catalog["ci_runs"] != ci_runs:
        print(
            "seeded identifiers drifted from the fixed catalog inputs", file=sys.stderr
        )
        return 1
    if catalog["path_sessions"] != path_sessions:
        print("path session ids drifted from the fixed catalog inputs", file=sys.stderr)
        return 1
    encoded = encode_catalog(catalog)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    destination = catalog_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(encoded)
    print(
        f"wrote {destination} sessions={len(session_ids)} "
        f"ci={len(ci_runs)} sha256={digest}"
    )

    # Warm-path probe so operators can confirm the API answers before load tests.
    status, _headers, body = _get(args.base_url, "/v1/facts", args.operator_token)
    if status != 200:
        print(
            f"facts probe failed status={status} body={body[:200]!r}", file=sys.stderr
        )
        return 1
    print("facts probe ok", body.decode()[:200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
