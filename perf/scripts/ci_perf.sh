#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Practical CI gate: seed → contract lock → dual load → p99 regression check.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PERF="$ROOT/perf"
RESULTS="${PERF_RESULTS_DIR:-$PERF/results}"
mkdir -p "$RESULTS"

: "${PERF_BASE_URL:?set PERF_BASE_URL}"
: "${PERF_OPERATOR_TOKEN:?set PERF_OPERATOR_TOKEN}"
: "${PERF_INGEST_TOKEN:?set PERF_INGEST_TOKEN}"

export PYTHONPATH="$ROOT"
export PERF_BASE_URL PERF_OPERATOR_TOKEN PERF_INGEST_TOKEN
export PERF_ARRIVAL_RATE="${PERF_ARRIVAL_RATE:-4}"
export PERF_DURATION="${PERF_DURATION:-20s}"
export PERF_VUS="${PERF_VUS:-8}"
export PERF_MAX_VUS="${PERF_MAX_VUS:-16}"

# Match the dimensions used when the contract lock and p99 baseline were frozen.
uv run --directory "$ROOT" python "$PERF/scripts/seed_api.py" \
  --sessions "${PERF_SEED_SESSIONS:-24}" \
  --calls "${PERF_SEED_CALLS:-12}" \
  --ci-repos "${PERF_SEED_CI_REPOS:-400}" \
  --seed "${PERF_SEED:-520}"

# One-time lock ingest so gateway redelivery stays stored:false under load.
uv run --directory "$ROOT" python - <<'PY'
import json, os, urllib.request
cat = json.load(open("perf/fixtures/seed_catalog.json"))
sid = cat["path_sessions"][0]
call_key = "capacity/history/call-perf-lock-0"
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
body = json.dumps(
    {
        "provider": "litellm",
        "session_id": sid,
        "user_id": "capacity/developer-0001",
        "payload": payload,
    }
).encode()
req = urllib.request.Request(
    os.environ["PERF_BASE_URL"].rstrip("/") + "/ingest/gateway",
    data=body,
    headers={
        "Authorization": f"Bearer {os.environ['PERF_INGEST_TOKEN']}",
        "Content-Type": "application/json",
    },
    method="POST",
)
with urllib.request.urlopen(req, timeout=60) as resp:
    print(resp.status, resp.read().decode())
PY

uv run --directory "$ROOT" python "$PERF/scripts/contract_lock.py" --allow-catalog-drift
"$PERF/scripts/run_load.sh" ci_run_a
"$PERF/scripts/run_load.sh" ci_run_b
uv run --directory "$ROOT" python "$PERF/scripts/check_p99_regression.py" \
  --baseline "$PERF/baselines/hot_endpoints.json" \
  --current-a "$RESULTS/ci_run_a.normalized.json" \
  --current-b "$RESULTS/ci_run_b.normalized.json" \
  --noise-floor "$PERF/baselines/noise_floor.json" \
  --margin-factor "${PERF_NOISE_MARGIN_FACTOR:-1.5}"
