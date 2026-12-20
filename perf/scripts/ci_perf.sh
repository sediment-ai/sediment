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
export PERF_DURATION="${PERF_DURATION:-100s}"
export PERF_VUS="${PERF_VUS:-8}"
export PERF_MAX_VUS="${PERF_MAX_VUS:-16}"
export PERF_CATALOG_PATH="${PERF_CATALOG_PATH:-$RESULTS/seed_catalog.json}"

# Match the dimensions used when the contract lock and p99 baseline were frozen.
uv run --directory "$ROOT" python "$PERF/scripts/seed_api.py" \
  --sessions "${PERF_SEED_SESSIONS:-24}" \
  --calls "${PERF_SEED_CALLS:-12}" \
  --ci-repos "${PERF_SEED_CI_REPOS:-400}" \
  --seed "${PERF_SEED:-520}" --lock-history

uv run --directory "$ROOT" python "$PERF/scripts/contract_lock.py"
"$PERF/scripts/run_load.sh" ci_run_a
"$PERF/scripts/run_load.sh" ci_run_b
uv run --directory "$ROOT" python "$PERF/scripts/check_p99_regression.py" \
  --baseline "$PERF/baselines/hot_endpoints.json" \
  --current-a "$RESULTS/ci_run_a.normalized.json" \
  --current-b "$RESULTS/ci_run_b.normalized.json" \
  --noise-floor "$PERF/baselines/noise_floor.json" \
  --margin-factor "${PERF_NOISE_MARGIN_FACTOR:-1.5}"
