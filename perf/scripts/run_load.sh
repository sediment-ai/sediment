#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PERF="$ROOT/perf"
RESULTS="${PERF_RESULTS_DIR:-$PERF/results}"
mkdir -p "$RESULTS"
: "${PERF_BASE_URL:=http://127.0.0.1:18000}"
: "${PERF_OPERATOR_TOKEN:?set PERF_OPERATOR_TOKEN}"
LABEL="${1:-run}"
OUT="$RESULTS/${LABEL}.summary.json"
NORM="$RESULTS/${LABEL}.normalized.json"
export PERF_BASE_URL PERF_OPERATOR_TOKEN
export PERF_CATALOG_PATH="${PERF_CATALOG_PATH:-$RESULTS/seed_catalog.json}"
k6 run \
  --env PERF_CATALOG_PATH="$PERF_CATALOG_PATH" \
  --summary-export "$OUT" \
  --env PERF_BASE_URL="$PERF_BASE_URL" \
  --env PERF_OPERATOR_TOKEN="$PERF_OPERATOR_TOKEN" \
  --env PERF_ARRIVAL_RATE="${PERF_ARRIVAL_RATE:-4}" \
  --env PERF_DURATION="${PERF_DURATION:-45s}" \
  --env PERF_VUS="${PERF_VUS:-10}" \
  --env PERF_MAX_VUS="${PERF_MAX_VUS:-24}" \
  "$PERF/k6/hot_endpoints.js"
uv run --directory "$ROOT" python "$PERF/scripts/summarize_k6.py" "$OUT" --out "$NORM"
echo "wrote $OUT and $NORM"
