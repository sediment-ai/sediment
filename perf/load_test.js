// SPDX-License-Identifier: AGPL-3.0-or-later
// Fixed-arrival-rate k6 load test for Sediment API read endpoints.
// Reports p50, p95, p99 and errors per endpoint and for all endpoints together.

import http from "k6/http";
import { check } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";
import exec from "k6/execution";

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8123";
if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(BASE_URL)) {
  throw new Error("Performance tests require a disposable loopback API");
}
const OPERATOR_TOKEN = __ENV.OPERATOR_TOKEN || "";
const RETRIEVAL_TOKEN = __ENV.RETRIEVAL_TOKEN || "";
const INGEST_TOKEN = __ENV.INGEST_TOKEN || "";
const MANIFEST_PATH = __ENV.MANIFEST_PATH || "./manifest.json";
const DURATION_S = Number(__ENV.ENDPOINT_DURATION_S || "8");
const MIXED_DURATION_S = Number(__ENV.MIXED_DURATION_S || "15");
const GAP_S = Number(__ENV.GAP_S || "4");
const SUMMARY_OUT = __ENV.SUMMARY_OUT || "";

const manifest = JSON.parse(open(MANIFEST_PATH));

const OP_HEADERS = { Authorization: `Bearer ${OPERATOR_TOKEN}` };
const RET_HEADERS = { Authorization: `Bearer ${RETRIEVAL_TOKEN}` };
const ING_HEADERS = { Authorization: `Bearer ${INGEST_TOKEN}` };
const JSON_OP_HEADERS = {
  Authorization: `Bearer ${OPERATOR_TOKEN}`,
  "Content-Type": "application/json",
};
const JSON_RET_HEADERS = {
  Authorization: `Bearer ${RETRIEVAL_TOKEN}`,
  "Content-Type": "application/json",
};

const ENDPOINTS = [
  { name: "v1_me", rate: 60, maxVUs: 20, weight: 8, gap: 2 },
  { name: "v1_facts", rate: 20, maxVUs: 20, weight: 4, gap: 2 },
  { name: "v1_session_facts", rate: 40, maxVUs: 20, weight: 6, gap: 2 },
  { name: "v1_session_inference_calls", rate: 40, maxVUs: 20, weight: 6, gap: 2 },
  { name: "query_ci_outcome", rate: 4, maxVUs: 24, weight: 3, gap: 6 },
  { name: "query_ci_failures", rate: 4, maxVUs: 24, weight: 3, gap: 6 },
  { name: "query_session_dossier", rate: 4, maxVUs: 16, weight: 3, gap: 6 },
  { name: "query_commit", rate: 4, maxVUs: 16, weight: 3, gap: 4 },
  { name: "query_evidence_inventory", rate: 15, maxVUs: 16, weight: 4, gap: 2 },
  { name: "query_evidence_manifest", rate: 15, maxVUs: 16, weight: 4, gap: 2 },
  { name: "query_evidence_read", rate: 15, maxVUs: 16, weight: 4, gap: 2 },
  { name: "query_context_discover", rate: 4, maxVUs: 12, weight: 2, gap: 2 },
  { name: "query_context_selected", rate: 8, maxVUs: 16, weight: 2, gap: 2 },
  { name: "reports_model_outcomes", rate: 1, maxVUs: 8, weight: 1, gap: 6 },
];

const MIXED_RATE = Number(__ENV.MIXED_RATE || "10");

const trends = {};
const errRates = {};
const reqCounts = {};
const status503Counts = {};

for (const ep of ENDPOINTS) {
  trends[ep.name] = new Trend(`lat_${ep.name}`, true);
  errRates[ep.name] = new Rate(`err_${ep.name}`);
  reqCounts[ep.name] = new Counter(`reqs_${ep.name}`);
  status503Counts[ep.name] = new Counter(`s503_${ep.name}`);
}
const mixedTrend = new Trend("lat_all_together", true);
const mixedErr = new Rate("err_all_together");
const mixedReqs = new Counter("reqs_all_together");
const mixed503 = new Counter("s503_all_together");

// Smooth weighted round-robin distributes heavy worker-pool routes evenly
// instead of bursting identical routes back-to-back against QUERY_SLOTS = 2.
const weightedPool = [];
const totalWeight = ENDPOINTS.reduce((sum, ep) => sum + ep.weight, 0);
const currentWeights = ENDPOINTS.map(() => 0);
for (let step = 0; step < totalWeight; step++) {
  let best = 0;
  for (let i = 0; i < ENDPOINTS.length; i++) {
    currentWeights[i] += ENDPOINTS[i].weight;
    if (currentWeights[i] > currentWeights[best]) {
      best = i;
    }
  }
  currentWeights[best] -= totalWeight;
  weightedPool.push(ENDPOINTS[best].name);
}

function buildScenarios() {
  const scenarios = {};
  let offset = 0;
  for (const ep of ENDPOINTS) {
    scenarios[`ep_${ep.name}`] = {
      executor: "constant-arrival-rate",
      rate: ep.rate,
      timeUnit: "1s",
      duration: `${DURATION_S}s`,
      preAllocatedVUs: Math.min(ep.maxVUs, Math.max(4, Math.ceil(ep.rate / 2))),
      maxVUs: ep.maxVUs,
      startTime: `${offset}s`,
      exec: "runSingle",
      env: { TARGET_ENDPOINT: ep.name },
      gracefulStop: `${Math.max(4, ep.gap || GAP_S)}s`,
    };
    offset += DURATION_S + (ep.gap || GAP_S);
    // An interrupted k6 request can leave work running on the control server.
    if (
      [
        "query_ci_outcome",
        "query_ci_failures",
        "query_session_dossier",
        "reports_model_outcomes",
      ].includes(ep.name)
    ) {
      offset += Number(__ENV.PERF_STAGE_DRAIN_S || "0");
    }
  }
  scenarios["all_together"] = {
    executor: "constant-arrival-rate",
    rate: MIXED_RATE,
    timeUnit: "1s",
    duration: `${MIXED_DURATION_S}s`,
    preAllocatedVUs: 16,
    maxVUs: 48,
    startTime: `${offset}s`,
    exec: "runMixed",
    gracefulStop: "5s",
  };
  return scenarios;
}

export const options = {
  scenarios: buildScenarios(),
  maxRedirects: 0,
  thresholds: { dropped_iterations: ["count==0"], checks: ["rate==1"] },
  summaryTrendStats: ["med", "p(95)", "p(99)", "max"],
};

function qs(obj) {
  return Object.entries(obj)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`)
    .join("&");
}

function invoke(name, idx) {
  switch (name) {
    case "v1_me": {
      const headers = idx % 3 === 0 ? OP_HEADERS : idx % 3 === 1 ? RET_HEADERS : ING_HEADERS;
      return http.get(`${BASE_URL}/v1/me`, { headers, tags: { endpoint: name } });
    }
    case "v1_facts":
      return http.get(`${BASE_URL}/v1/facts`, { headers: OP_HEADERS, tags: { endpoint: name } });
    case "v1_session_facts": {
      const sid = manifest.sessions[idx % manifest.sessions.length];
      return http.get(`${BASE_URL}/v1/facts/session/${encodeURIComponent(sid)}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "v1_session_inference_calls": {
      const sid = manifest.sessions[idx % manifest.sessions.length];
      return http.get(
        `${BASE_URL}/v1/facts/session/${encodeURIComponent(sid)}/inference-calls`,
        { headers: OP_HEADERS, tags: { endpoint: name } }
      );
    }
    case "query_ci_outcome": {
      const run = manifest.ci_runs[idx % manifest.ci_runs.length];
      const params =
        idx % 2 === 0
          ? {
              provider: run.provider,
              run_id: run.run_id,
              run_attempt: run.run_attempt,
              repo: run.repo,
              as_of: manifest.as_of_end,
            }
          : {
              provider: run.provider,
              run_id: run.run_id,
              run_attempt: run.run_attempt,
              repository_provider: run.repository_provider,
              repository_host: run.repository_host,
              repository_id: run.repository_id,
              as_of: manifest.as_of_end,
            };
      return http.get(`${BASE_URL}/query/ci/outcome?${qs(params)}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_ci_failures": {
      const q = manifest.ci_failure_queries[idx % manifest.ci_failure_queries.length];
      return http.get(`${BASE_URL}/query/ci/failures?${qs(q)}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_session_dossier": {
      const sid = manifest.sessions[idx % manifest.sessions.length];
      return http.get(`${BASE_URL}/query/session/${encodeURIComponent(sid)}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_commit": {
      const c = manifest.commits[idx % manifest.commits.length];
      const params =
        idx % 2 === 0
          ? { as_of: manifest.as_of_end }
          : { repo: c.repo, as_of: manifest.as_of_end };
      return http.get(`${BASE_URL}/query/commit/${c.commit_sha}?${qs(params)}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_evidence_inventory": {
      const sid = manifest.sessions[idx % manifest.sessions.length];
      return http.get(`${BASE_URL}/query/evidence?${qs({ session_id: sid })}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_evidence_manifest": {
      const item = manifest.evidence_calls[idx % manifest.evidence_calls.length];
      return http.get(
        `${BASE_URL}/query/evidence/manifest?${qs({
          session_id: item.session_id,
          inference_call_id: item.inference_call_id,
        })}`,
        { headers: OP_HEADERS, tags: { endpoint: name } }
      );
    }
    case "query_evidence_read": {
      const body = manifest.evidence_reads[idx % manifest.evidence_reads.length];
      return http.post(`${BASE_URL}/query/evidence/read`, JSON.stringify(body), {
        headers: JSON_OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_context_discover": {
      const body = manifest.context_discover_queries[idx % manifest.context_discover_queries.length];
      return http.post(`${BASE_URL}/query/context/discover`, JSON.stringify(body), {
        headers: JSON_RET_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "query_context_selected": {
      const body = manifest.context_selected_queries[idx % manifest.context_selected_queries.length];
      return http.post(`${BASE_URL}/query/context/selected`, JSON.stringify(body), {
        headers: JSON_RET_HEADERS,
        tags: { endpoint: name },
      });
    }
    case "reports_model_outcomes": {
      const win = manifest.report_windows[idx % manifest.report_windows.length];
      return http.get(`${BASE_URL}/v1/reports/model-outcomes?${qs(win)}`, {
        headers: OP_HEADERS,
        tags: { endpoint: name },
      });
    }
    default:
      throw new Error(`Unknown endpoint: ${name}`);
  }
}

export function runSingle() {
  const name = __ENV.TARGET_ENDPOINT;
  const idx = exec.scenario.iterationInTest;
  const res = invoke(name, idx);
  const ok = check(res, { "status is 200": (r) => r.status === 200 });
  if (ok) {
    trends[name].add(res.timings.duration);
  }
  errRates[name].add(!ok);
  reqCounts[name].add(1);
  if (res.status === 503) {
    status503Counts[name].add(1);
  }
}

export function runMixed() {
  const idx = exec.scenario.iterationInTest;
  const name = weightedPool[idx % weightedPool.length];
  const res = invoke(name, idx);
  const ok = check(res, { "status is 200": (r) => r.status === 200 });
  if (ok) {
    mixedTrend.add(res.timings.duration);
  }
  mixedErr.add(!ok);
  mixedReqs.add(1);
  if (res.status === 503) {
    mixed503.add(1);
  }
}

function fmt(v) {
  return v === undefined || v === null ? "n/a" : v.toFixed(2);
}

export function handleSummary(data) {
  const rows = [];
  const jsonReport = {
    endpoints: {}, all_together: {},
    dropped_iterations: data.metrics.dropped_iterations?.values?.count || 0,
  };
  for (const ep of ENDPOINTS) {
    const t = data.metrics[`lat_${ep.name}`]?.values || {};
    const e = data.metrics[`err_${ep.name}`]?.values || {};
    const c = data.metrics[`reqs_${ep.name}`]?.values || {};
    const s503 = data.metrics[`s503_${ep.name}`]?.values || {};
    const entry = {
      rate_rps: ep.rate,
      reqs: c.count || 0,
      p50_ms: t.med || 0,
      p95_ms: t["p(95)"] || 0,
      p99_ms: t["p(99)"] || 0,
      max_ms: t.max || 0,
      err_rate: e.rate || 0,
      s503: s503.count || 0,
    };
    jsonReport.endpoints[ep.name] = entry;
    rows.push(
      `| ${ep.name.padEnd(28)} | ${String(entry.rate_rps).padStart(4)} | ${String(entry.reqs).padStart(5)} | ${fmt(entry.p50_ms).padStart(8)} | ${fmt(entry.p95_ms).padStart(8)} | ${fmt(entry.p99_ms).padStart(8)} | ${(entry.err_rate * 100).toFixed(1).padStart(5)}% | ${String(entry.s503).padStart(4)} |`
    );
  }
  const mt = data.metrics["lat_all_together"]?.values || {};
  const me = data.metrics["err_all_together"]?.values || {};
  const mc = data.metrics["reqs_all_together"]?.values || {};
  const m503 = data.metrics["s503_all_together"]?.values || {};
  jsonReport.all_together = {
    rate_rps: MIXED_RATE,
    reqs: mc.count || 0,
    p50_ms: mt.med || 0,
    p95_ms: mt["p(95)"] || 0,
    p99_ms: mt["p(99)"] || 0,
    max_ms: mt.max || 0,
    err_rate: me.rate || 0,
    s503: m503.count || 0,
  };
  rows.push(
    `| ${"ALL_TOGETHER".padEnd(28)} | ${String(MIXED_RATE).padStart(4)} | ${String(jsonReport.all_together.reqs).padStart(5)} | ${fmt(jsonReport.all_together.p50_ms).padStart(8)} | ${fmt(jsonReport.all_together.p95_ms).padStart(8)} | ${fmt(jsonReport.all_together.p99_ms).padStart(8)} | ${(jsonReport.all_together.err_rate * 100).toFixed(1).padStart(5)}% | ${String(jsonReport.all_together.s503).padStart(4)} |`
  );

  const table = [
    "",
    "| Endpoint                     |  RPS |  Reqs |   p50 ms |   p95 ms |   p99 ms |  Err % |  503 |",
    "|------------------------------|------|-------|----------|----------|----------|--------|------|",
    ...rows,
    "",
  ].join("\n");

  const out = { stdout: table };
  if (SUMMARY_OUT) {
    out[SUMMARY_OUT] = JSON.stringify(jsonReport, null, 2) + "\n";
  }
  return out;
}
