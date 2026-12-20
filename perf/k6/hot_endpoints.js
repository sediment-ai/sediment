// SPDX-License-Identifier: AGPL-3.0-or-later
// Fixed-arrival-rate load test for Sediment hot GET paths.
// Distinct session/commit/CI parameters defeat repetition caching.
import exec from "k6/execution";
import http from "k6/http";
import { check, fail } from "k6";
import { SharedArray } from "k6/data";
import { Trend, Counter, Rate } from "k6/metrics";

const catalog = new SharedArray("catalog", function () {
  const catalogPath = __ENV.PERF_CATALOG_PATH || "../results/seed_catalog.json";
  return [JSON.parse(open(catalogPath))];
})[0];

const BASE = __ENV.PERF_BASE_URL || catalog.base_url || "http://127.0.0.1:18000";
const OPERATOR = __ENV.PERF_OPERATOR_TOKEN;
if (!OPERATOR || !/^http:\/\/127\.0\.0\.1:\d+$/.test(BASE)) {
  fail("Set the operator token and a loopback fixture URL");
}

const endpointLatency = {};
const endpointErrors = {};
const endpoints = [
  "health",
  "me",
  "facts",
  "facts_session",
  "session_dossier",
  "commit",
  "ci_outcome",
  "ci_failures",
  "evidence",
];
for (const name of endpoints) {
  endpointLatency[name] = new Trend(`latency_${name}`, true);
  endpointErrors[name] = new Rate(`errors_${name}`);
}
const combinedErrors = new Rate("errors_combined");
const samples = new Counter("samples_total");

export const options = {
  summaryTrendStats: ["min", "med", "max", "p(90)", "p(95)", "p(99)", "count"],
  scenarios: {
    hot_combined: {
      executor: "constant-arrival-rate",
      rate: Number(__ENV.PERF_ARRIVAL_RATE || 4),
      timeUnit: "1s",
      duration: __ENV.PERF_DURATION || "45s",
      preAllocatedVUs: Number(__ENV.PERF_VUS || 10),
      maxVUs: Number(__ENV.PERF_MAX_VUS || 24),
    },
  },
  thresholds: {
    errors_combined: ["rate==0"],
    dropped_iterations: ["count==0"],
  },
};

function auth(token) {
  return {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    redirects: 0,
    tags: {},
  };
}

function record(name, res) {
  samples.add(1, { endpoint: name });
  endpointLatency[name].add(res.timings.duration, { endpoint: name });
  const ok = res.status === 200;
  endpointErrors[name].add(!ok, { endpoint: name });
  combinedErrors.add(!ok);
  check(res, {
    [`${name} status`]: () => ok,
  });
}

export default function () {
  const i = exec.scenario.iterationInTest;
  const sessions = catalog.path_sessions || catalog.sessions;
  const commits = catalog.commit_shas;
  const ciRuns = catalog.ci_runs;
  const sid = sessions[i % sessions.length];
  if (String(sid).includes("/")) {
    fail("path session ids must not contain '/'");
  }
  const sidPath = encodeURIComponent(sid);
  const sha = commits[i % commits.length];
  const run = ciRuns[i % ciRuns.length];
  const failed = catalog.failed_ci[i % catalog.failed_ci.length];

  let res = http.get(`${BASE}/health`, { redirects: 0 });
  record("health", res);

  res = http.get(`${BASE}/v1/me`, auth(OPERATOR));
  record("me", res);

  res = http.get(`${BASE}/v1/facts`, auth(OPERATOR));
  record("facts", res);

  res = http.get(`${BASE}/v1/facts/session/${sidPath}`, auth(OPERATOR));
  record("facts_session", res);

  res = http.get(`${BASE}/query/session/${sidPath}`, auth(OPERATOR));
  record("session_dossier", res);

  res = http.get(
    `${BASE}/query/commit/${sha}?repository_provider=${run.repository_provider}&repository_host=${run.repository_host}&repository_id=${encodeURIComponent(run.repository_id)}`,
    auth(OPERATOR),
  );
  record("commit", res);

  res = http.get(
    `${BASE}/query/ci/outcome?provider=${run.provider}&run_id=${encodeURIComponent(run.run_id)}&run_attempt=1&repository_provider=${run.repository_provider}&repository_host=${run.repository_host}&repository_id=${encodeURIComponent(run.repository_id)}`,
    auth(OPERATOR),
  );
  record("ci_outcome", res);

  res = http.get(
    `${BASE}/query/ci/failures?captured_after=2020-01-01T00:00:00%2B00:00&captured_before=2030-01-01T00:00:00%2B00:00&repository_provider=${failed.repository_provider}&repository_host=${failed.repository_host}&repository_id=${encodeURIComponent(failed.repository_id)}&result=failed&limit=20`,
    auth(OPERATOR),
  );
  record("ci_failures", res);

  res = http.get(
    `${BASE}/query/evidence?session_id=${encodeURIComponent(sid)}`,
    auth(OPERATOR),
  );
  record("evidence", res);
}
