# SPDX-License-Identifier: AGPL-3.0-or-later
"""Seeded extension of the #94 capacity workload. No local source files."""

import base64
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

START = datetime(2025, 1, 1, tzinfo=UTC)
CANARY = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz"
FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "packages/capture/tests/fixtures/litellm_standard_logging_object.json"
).read_bytes()
# developers, sessions per developer, turns, additional metadata calls
PROFILES = {
    "smoke": (2, 3, 10, 0),
    "groups": (2, 3, 38, 0),
    "pilot": (100, 24, 100, 0),
    "enterprise": (5000, 10, 50, 0),
    "regression": (2, 3, 10, 50001),
}


def instant(session, turn):
    return START + timedelta(
        seconds=turn + int(session in (2, 3)), days=0 if session == 0 else -1
    )


def group_turns(groups):
    return [0, 1, *range(8, 8 + 2 * (groups - 1))]


def payloads(
    session, calls, seed=520, *, developers=2, size=2048, per_developer=3, groups=1
):
    """Yield independent SLOs in capture order, with stable natural keys."""
    agent = session % 3
    sid = f"capacity/history/session-{session:06d}"
    if agent != 0:
        sid = str(uuid5(NAMESPACE_URL, sid))
    # Rotate contiguous owner ranges so Session zero stays independent.
    owner = ((session - 1) // per_developer + 1) % developers
    user = f"capacity/developer-{owner:04d}"
    proposals = group_turns(groups) if session == 0 else []
    rng = random.Random(f"{seed}/{session}")
    source = [f"def task_{i}(x): return x + {i}\n" for i in range(256)]
    history = [
        {
            "role": "system",
            # Redacted content never trains, so the training Session carries its
            # canary in metadata.
            "content": "Review synthetic tasks. "
            + (CANARY if session else "No secrets.")
            + "\n"
            + "".join(source[:32]),
        },
        {"role": "user", "content": "Repair task_0, then check adjacent tasks."},
    ]
    if session in (2, 3) and per_developer >= 3:
        # Two independent branches inherit the parent's first read.
        parent = payloads(
            1, 2, seed, developers=developers, size=size, per_developer=per_developer
        )
        next(parent)
        history = next(parent)["messages"]
        history.append(
            {
                "role": "user",
                "content": f"Parallel review branch {session} of {history[2]['tool_calls'][0]['id']}",
            }
        )
    for turn in range(calls):
        if turn == 4 and agent == 1:
            history = history[:-2]
        if turn == 7 and agent == 2:
            history = history[:1] + [
                {
                    "role": "user",
                    "content": "Summary: prior tasks repaired. Resume tests.",
                }
            ]
        key = f"capacity/history/call-{session}-{turn}"
        tool = {
            "id": "tool-" + key,
            "type": "function",
            "function": {
                "name": ("read", "edit", "shell")[turn % 3],
                "arguments": json.dumps(
                    {"file": "tasks.py", "line": turn, "increment": turn + 1}
                ),
            },
        }
        answer = {
            "role": "assistant",
            "content": f"Check task_{turn} before proceeding.",
            "tool_calls": [tool],
        }
        if turn in proposals:
            answer["content"] = proposal(turn)
        payload = json.loads(FIXTURE)
        payload["id"] = payload["response"]["id"] = "chatcmpl-" + key
        payload["litellm_call_id"] = key
        payload["trace_id"] = sid
        payload["end_user"] = user
        payload["messages"] = history.copy()
        payload["response"]["choices"] = [
            {"message": answer, "finish_reason": "tool_calls", "index": 0}
        ]
        payload["startTime"] = instant(session, turn).timestamp()
        payload["endTime"] = payload["completionStartTime"] = (
            payload["startTime"] + payload["response_time"]
        )
        payload["response"]["created"] = int(payload["startTime"])
        meta = payload["metadata"]
        meta["user_api_key_user_id"] = meta["user_api_key_end_user_id"] = user
        meta["requester_metadata"] = {"user_id": user}
        if session == 0:
            meta["requester_metadata"]["note"] = CANARY
        if agent == 0:
            meta["requester_metadata"]["session_id"] = sid
        elif agent == 1:
            meta["requester_custom_headers"] = {
                "x-codex-turn-metadata": json.dumps({"session_id": sid})
            }
        else:
            meta["requester_custom_headers"] = {"x-sediment-session": sid}
        for obj in (payload, payload["response"], meta, payload["hidden_params"]):
            for name in (
                "usage",
                "usage_object",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "response_cost",
                "cost_breakdown",
                "saved_cache_cost",
            ):
                obj.pop(name, None)
        if turn == 2:
            payload["status"] = "failure"
            payload["status_fields"]["llm_api_status"] = "failure"
            payload["response"] = {"error": "synthetic timeout"}
            yield payload
            continue  # retry with identical messages and a fresh call ID
        yield payload
        if turn in proposals and turn % 2 == 0:
            continue  # rejected proposal, regenerate against identical input
        index = turn % 128
        if turn % 3 == 1:
            source[index] = f"def task_{index}(x): return x + {turn + 1}\n"
        length = size * (32 if session % 20 == 0 and turn == 5 else 1)
        if session % 6 == 4:
            result = "A" * length
        elif session % 6 == 5:
            result = base64.b64encode(rng.randbytes(length)).decode()
        elif turn % 3 == 2:
            result = "".join(
                f"test_{i} passed {rng.randrange(10000)}us\n"
                for i in range(length // 16)
            )
        else:
            result = ("".join(source[index:]) * (1 + length // 2048))[:length]
        history = history + [
            answer,
            {"role": "tool", "tool_call_id": tool["id"], "content": result},
        ]


def proposal(turn):
    name, field = ("invoice", "balance") if turn == 0 else ("shipment", "weight")
    if turn >= 8:
        # Distinct lexical witnesses give each changed file one exact source.
        name, field = f"region{turn}", f"amount{turn}"
        return (
            "\n".join(
                f"{name}_entry_{i} = {field}_value_{i} + {turn}" for i in range(12)
            )
            + "\n"
        )
    return f"""def validate_{name}({field}, minimum, maximum):
    if {field} < minimum:
        raise ValueError('invalid {name} {field}')
    return min({field}, maximum)
"""
