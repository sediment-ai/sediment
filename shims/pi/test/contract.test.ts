// SPDX-License-Identifier: MIT
// Tests for the pure contract builders (shims/pi/lib/contract.ts).

import assert from "node:assert/strict";
import test from "node:test";

import {
  buildDecisionEvent,
  buildEventsPayload,
  verdictFromToolEnd,
  filePathFromArgs,
  markCwd,
  resolveEndpoint,
  resolveOrigin,
  resolveToken,
  resourceUserId,
} from "../lib/contract.ts";

test("buildDecisionEvent emits the native POST /v1/events shape", () => {
  const event = buildDecisionEvent({
    agent: "pi",
    sessionId: "sess-1",
    callId: "call-1",
    toolName: "write",
    verdictKind: "implicit_apply",
    filePath: "/repo/app/main.py",
    occurredAt: "2026-06-27T17:21:50.649Z",
    userId: "developer-1",
  });
  assert.deepEqual(event, {
    kind: "developer_decision",
    session_id: "sess-1",
    user_id: "developer-1",
    agent_harness: "pi",
    file_path: "/repo/app/main.py",
    verdict_kind: "implicit_apply",
    interaction_mode: "agent",
    call_ref_kind: "tool_call",
    call_ref_id: "call-1",
    tool_name: "write",
    occurred_at: "2026-06-27T17:21:50.649Z",
  });
});

test("buildEventsPayload wraps events and omits absent fields", () => {
  const event = buildDecisionEvent({
    agent: "pi",
    sessionId: "sess-1",
    callId: "call-1",
    toolName: "edit",
    verdictKind: "explicit_reject",
    filePath: "",
    userId: null,
  });
  assert.equal("user_id" in event, false);
  assert.equal("file_path" in event, false);
  assert.equal("occurred_at" in event, false);
  assert.equal(event.verdict_kind, "explicit_reject");
  assert.deepEqual(buildEventsPayload([event]), {
    schema_version: 1,
    events: [event],
  });
});

test("resolveEndpoint requires the explicit sediment endpoint and normalizes to /v1/events", () => {
  assert.equal(resolveEndpoint({}), null);
  // Never falls back to the machine's generic telemetry config.
  assert.equal(
    resolveEndpoint({ OTEL_EXPORTER_OTLP_ENDPOINT: "http://collector:4318" }),
    null,
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "https://ingest.example:9000" }),
    "https://ingest.example:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://localhost:9000/" }),
    "http://localhost:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://127.42.0.1:9000" }),
    "http://127.42.0.1:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://[::1]:9000/v1/events" }),
    "http://[::1]:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://[::ffff:127.0.0.1]:9000/v1/events" }),
    "http://[::ffff:7f00:1]:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://[::1]:9000/v1/logs" }),
    null,
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://[::ffff:8.8.8.8]:9000" }),
    null,
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "https://ingest.example:9000/v1/events" }),
    "https://ingest.example:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://ingest:9000" }),
    null,
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "http://192.168.1.10:9000" }),
    null,
  );
});

test("resolveEndpoint trims surrounding whitespace before slash-strip", () => {
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " https://localhost:9000 " }),
    "https://localhost:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "\thttps://localhost:9000\t" }),
    "https://localhost:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "\nhttps://localhost:9000\n" }),
    "https://localhost:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " https://ingest.example:9000" }),
    "https://ingest.example:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "https://ingest.example:9000 " }),
    "https://ingest.example:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " http://localhost:9000/ " }),
    "http://localhost:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " http://127.42.0.1:9000/\t" }),
    "http://127.42.0.1:9000/v1/events",
  );
});

test("resolveEndpoint trims whitespace around an already-suffixed endpoint", () => {
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "https://localhost:9000/v1/events " }),
    "https://localhost:9000/v1/events",
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " http://[::1]:9000/v1/events " }),
    "http://[::1]:9000/v1/events",
  );
});

test("resolveEndpoint treats a whitespace-only endpoint as not opted in", () => {
  assert.equal(resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " " }), null);
  assert.equal(resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "\t" }), null);
  assert.equal(resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: "\n  \t" }), null);
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " http://ingest:9000 " }),
    null,
  );
  assert.equal(
    resolveEndpoint({ SEDIMENT_EVENTS_ENDPOINT: " nota url " }),
    null,
  );
});

test("resolveToken prefers the sediment token, then OTLP headers bearer", () => {
  assert.equal(resolveToken({}), null);
  assert.equal(resolveToken({ SEDIMENT_INGEST_TOKEN: "tok-1" }), "tok-1");
  assert.equal(
    resolveToken({ OTEL_EXPORTER_OTLP_HEADERS: "Authorization=Bearer%20tok-2" }),
    "tok-2",
  );
  assert.equal(
    resolveToken({
      SEDIMENT_INGEST_TOKEN: "tok-1",
      OTEL_EXPORTER_OTLP_HEADERS: "Authorization=Bearer%20tok-2",
    }),
    "tok-1",
  );
  assert.equal(
    resolveToken({ OTEL_EXPORTER_OTLP_HEADERS: "api-key=abc" }),
    null,
  );
});

test("resourceUserId reads user.id from OTEL_RESOURCE_ATTRIBUTES", () => {
  assert.equal(resourceUserId({}), null);
  assert.equal(
    resourceUserId({ OTEL_RESOURCE_ATTRIBUTES: "team=x,user.id=developer-1" }),
    "developer-1",
  );
  assert.equal(
    resourceUserId({ OTEL_RESOURCE_ATTRIBUTES: "team=x" }),
    null,
  );
});

test("verdictFromToolEnd: applied edit tools are implicit applies", () => {
  assert.equal(verdictFromToolEnd("write", false), "implicit_apply");
  assert.equal(verdictFromToolEnd("edit", false), "implicit_apply");
  assert.equal(verdictFromToolEnd("edit", true), null);
  assert.equal(verdictFromToolEnd("read", false), null);
  assert.equal(verdictFromToolEnd("bash", false), null);
});

test("filePathFromArgs extracts path, degrades to empty string", () => {
  assert.equal(filePathFromArgs({ path: "/repo/a.py" }), "/repo/a.py");
  assert.equal(filePathFromArgs({}), "");
  assert.equal(filePathFromArgs({ path: 42 }), "");
  assert.equal(filePathFromArgs(undefined), "");
});

test("resolveOrigin accepts HTTPS and loopback HTTP origins and rejects paths or credentials", () => {
  assert.equal(resolveOrigin(undefined), null);
  assert.equal(resolveOrigin("   "), null);
  assert.equal(
    resolveOrigin(" https://sediment.example:8443/ "),
    "https://sediment.example:8443",
  );
  assert.equal(
    resolveOrigin("http://127.0.0.1:8000///"),
    "http://127.0.0.1:8000",
  );
  assert.equal(resolveOrigin("http://[::1]:8000"), "http://[::1]:8000");
  assert.equal(resolveOrigin("http://sediment.example:8000"), null);
  assert.equal(resolveOrigin("https://sediment.example/v1/events"), null);
  assert.equal(resolveOrigin("https://sediment.example/?a=1"), null);
  assert.equal(resolveOrigin("https://sediment.example/#frag"), null);
  const credentialsInUrl = new URL("https://sediment.example");
  credentialsInUrl.username = "fixture-user";
  credentialsInUrl.password = "fixture-password";
  assert.equal(resolveOrigin(credentialsInUrl.href), null);
});

for (const [name, filePath, cwd, expected] of [
  ["absolute", "/clone/src/a.py", "/work", "/clone/src"],
  ["relative", "clone/src/a.py", "/work", "/work/clone/src"],
  ["relative parent", "../clone/a.py", "/work/here", "/work/clone"],
  ["bare name", "a.py", "/work", "/work"],
  ["absent", "", "/work", "/work"],
  ["drive", "C:\\repo\\src\\a.py", "C:\\work", "C:\\repo\\src"],
  ["drive with slashes", "D:/repo/a.py", "C:\\work", "D:\\repo"],
  ["relative to a drive", "src\\a.py", "C:\\work", "C:\\work\\src"],
  ["UNC", "\\\\host\\share\\repo\\a.py", "C:\\work", "\\\\host\\share\\repo"],
  ["home", "~/repo/a.py", "/work", "/work"],
  ["at prefix", "@src/a.py", "/work", "/work"],
  ["file URL", "file:///repo/a.py", "/work", "/work"],
] as const) {
  test(`markCwd resolves a path: ${name}`, () => {
    assert.equal(markCwd(filePath, cwd), expected);
  });
}
