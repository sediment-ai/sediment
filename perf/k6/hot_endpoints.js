// SPDX-License-Identifier: AGPL-3.0-or-later
// Fixed-arrival-rate load test for Sediment hot read/report/capture paths.
// Distinct session/commit/CI parameters defeat repetition caching.
import http from "k6/http";
import { check, fail } from "k6";
import { SharedArray } from "k6/data";
import { Trend, Counter, Rate } from "k6/metrics";

const catalog = new SharedArray("catalog", function () {
  return [JSON.parse(open("../fixtures/seed_catalog.json"))];
})[0];

const BASE = __ENV.PERF_BASE_URL || catalog.base_url || "http://127.0.0.1:18000";
const OPERATOR = __ENV.PERF_OPERATOR_TOKEN;
const INGEST = __ENV.PERF_INGEST_TOKEN;
if (!OPERATOR || !INGEST) {
  fail("PERF_OPERATOR_TOKEN and PERF_INGEST_TOKEN are required");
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
  "gateway_redelivery",
];
for (const name of endpoints) {
  endpointLatency[name] = new Trend(`latency_${name}`, true);
  endpointErrors[name] = new Rate(`errors_${name}`);
}
const combinedErrors = new Rate("errors_combined");
const samples = new Counter("samples_total");

export const options = {
  summaryTrendStats: ["avg", "min", "med", "max", "p(90)", "p(95)", "p(99)", "count"],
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
  // Contract-preserving statuses (including deliberate 422 capture probes) are
  // not transport failures; score correctness via errors_combined instead.
  thresholds: {
    errors_combined: ["rate<0.01"],
  },
};

function auth(token) {
  return {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    // Prevent k6 from counting intentional non-2xx probe statuses as http_req_failed.
    responseCallback: http.expectedStatuses(200, 400, 401, 403, 409, 422, 503),
    tags: {},
  };
}

function record(name, res, okStatuses) {
  samples.add(1, { endpoint: name });
  endpointLatency[name].add(res.timings.duration, { endpoint: name });
  const ok = okStatuses.includes(res.status);
  endpointErrors[name].add(!ok, { endpoint: name });
  combinedErrors.add(!ok);
  check(res, {
    [`${name} status`]: () => ok,
  });
}

export default function () {
  const i = __ITER;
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
  const primary = catalog.primary_repo;

  let res = http.get(`${BASE}/health`);
  record("health", res, [200]);

  res = http.get(`${BASE}/v1/me`, auth(OPERATOR));
  record("me", res, [200]);

  res = http.get(`${BASE}/v1/facts`, auth(OPERATOR));
  record("facts", res, [200]);

  res = http.get(`${BASE}/v1/facts/session/${sidPath}`, auth(OPERATOR));
  record("facts_session", res, [200]);

  res = http.get(`${BASE}/query/session/${sidPath}`, auth(OPERATOR));
  record("session_dossier", res, [200, 409, 503]);

  res = http.get(
    `${BASE}/query/commit/${sha}?repository_provider=${primary.repository_provider}&repository_host=${primary.repository_host}&repository_id=${encodeURIComponent(run.repository_id)}`,
    auth(OPERATOR),
  );
  record("commit", res, [200, 409, 503]);

  res = http.get(
    `${BASE}/query/ci/outcome?provider=${run.provider}&run_id=${encodeURIComponent(run.run_id)}&run_attempt=1&repository_provider=${run.repository_provider}&repository_host=${run.repository_host}&repository_id=${encodeURIComponent(run.repository_id)}`,
    auth(OPERATOR),
  );
  record("ci_outcome", res, [200, 503]);

  res = http.get(
    `${BASE}/query/ci/failures?captured_after=2020-01-01T00:00:00%2B00:00&captured_before=2030-01-01T00:00:00%2B00:00&repository_provider=${primary.repository_provider}&repository_host=${primary.repository_host}&repository_id=${encodeURIComponent(primary.repository_id)}&result=failed&limit=20`,
    auth(OPERATOR),
  );
  record("ci_failures", res, [200, 409, 503]);

  res = http.get(
    `${BASE}/query/evidence?session_id=${encodeURIComponent(sid)}`,
    auth(OPERATOR),
  );
  record("evidence", res, [200, 409, 503]);

  // Capture path under load: always redeliver the same seeded call key so
  // UNIQUE collapse keeps inventory contracts stable (stored:false).
  const callKey = `capacity/history/call-perf-lock-0`;
  const payload = {
    id: `chatcmpl-${callKey}`,
    litellm_call_id: callKey,
    trace_id: sid,
    end_user: "capacity/developer-0001",
    messages: [{ role: "user", content: "perf lock redelivery" }],
    response: {
      id: `chatcmpl-${callKey}`,
      choices: [
        {
          message: { role: "assistant", content: "ok" },
          finish_reason: "stop",
          index: 0,
        },
      ],
      created: 1735689600,
    },
    startTime: 1735689600,
    endTime: 1735689601,
    completionStartTime: 1735689600.5,
    response_time: 0.5,
    status: "success",
    status_fields: { llm_api_status: "success" },
    metadata: {
      user_api_key_user_id: "capacity/developer-0001",
      user_api_key_end_user_id: "capacity/developer-0001",
      requester_metadata: {
        user_id: "capacity/developer-0001",
        session_id: sid,
      },
    },
    hidden_params: {},
  };
  res = http.post(
    `${BASE}/ingest/gateway`,
    JSON.stringify({
      provider: "litellm",
      session_id: sid,
      user_id: "capacity/developer-0001",
      payload,
    }),
    auth(INGEST),
  );
  record("gateway_redelivery", res, [200, 422]);
}
