// SPDX-License-Identifier: MIT
// Public extension -> installed Python helper -> real HTTP receiver.

import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import { chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import test, { type TestContext } from "node:test";

const execute = promisify(execFile);
const extension = new URL("../index.ts", import.meta.url).href;
const implementation = fileURLToPath(new URL("../../../cli/sediment_cli/delivery.py", import.meta.url));
const python = process.env.SEDIMENT_PI_TEST_PYTHON ?? execFileSync("python3", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).trim();
const observedMs = 1789171200123;
const privateText = "synthetic-private-source-and-token";

function fixture(t: TestContext) {
  const root = mkdtempSync(join(tmpdir(), "sediment-pi-delivery-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const scripts = join(root, "scripts");
  mkdirSync(scripts);
  copyFileSync(implementation, join(scripts, "sediment_delivery.py"));
  writeFileSync(join(scripts, "sediment_attribution.py"), `import sys\nfrom pathlib import Path\nsys.stdin.read()\nPath("marked").write_text("yes")\n`);
  writeFileSync(join(scripts, "sediment_transcript.py"), `raise RuntimeError("content consent disabled")\n`);
  return { root, scripts, directory: join(root, "queue") };
}

async function runExtension(
  root: string,
  env: Record<string, string>,
  { startup = false, tool = true } = {},
) {
  return execute(process.execPath, ["--input-type=module", "-e", `
    import sedimentPi from ${JSON.stringify(extension)};
    Date.now = () => ${observedMs};
    const handlers = new Map();
    sedimentPi({ on: (name, handler) => handlers.set(name, handler) });
    const ctx = {
      cwd: ${JSON.stringify(root)},
      sessionManager: {
        getSessionId: () => "session-original",
        getSessionFile: () => { throw new Error("disabled content read"); },
      },
    };
    if (${startup}) await handlers.get("session_start")?.({reason: "startup"}, ctx);
    if (${tool}) {
      const event = { toolName: "write", toolCallId: "call-original", isError: false,
        args: { path: "source.py", content: ${JSON.stringify(privateText)} } };
      await handlers.get("tool_execution_start")(event, ctx);
      await handlers.get("tool_execution_end")(event, ctx);
    }
    await handlers.get("session_shutdown")({reason: "quit"}, ctx);
    console.log("completed");
  `], {
    cwd: root,
    env: {
      PATH: "", HOME: root,
      SEDIMENT_SCRIPT_DIR: join(root, "scripts"), SEDIMENT_PYTHON: python,
      SEDIMENT_EVENTS_ENDPOINT: "", SEDIMENT_INGEST_TOKEN: privateText,
      SEDIMENT_PI_TRANSCRIPTS: "0", ...env,
    },
    timeout: 15_000,
  });
}

const EVENTS_OK = '{"stored":1,"duplicates":0,"skipped":{},"retryable_skips":0}';
const LEGACY_EVENTS_OK = '{"stored":1,"duplicates":0,"skipped":{}}';

async function receiver(t: TestContext, response = EVENTS_OK, status = 200, hold = false) {
  const bodies: Buffer[] = [];
  const server = createServer(async (request, res) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(Buffer.from(chunk));
    bodies.push(Buffer.concat(chunks));
    assert.equal(request.url, "/v1/events");
    if (hold) return;
    res.writeHead(status, { "Content-Type": "application/json" });
    res.end(response);
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise<void>((resolve) => {
    server.closeAllConnections();
    server.close(() => resolve());
  }));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  return { bodies, endpoint: `http://127.0.0.1:${address.port}` };
}

for (const installed of [false, true]) {
  test(`storage fault uses visible direct fallback through ${installed ? "installed wheel" : "standalone helper"}`, {
    skip: installed && !process.env.SEDIMENT_PI_TEST_INSTALLED_BIN ? "set SEDIMENT_PI_TEST_INSTALLED_BIN for installed wheel acceptance" : false,
  }, async (t) => {
    const { root, directory } = fixture(t);
    mkdirSync(directory);
    chmodSync(directory, 0o755);
    if (installed) execFileSync("git", ["init", "-q", root], {
      env: { PATH: process.env.PATH, HOME: root, GIT_CONFIG_NOSYSTEM: "1" },
    });
    const { endpoint, bodies } = await receiver(t);
    const result = await runExtension(root, {
      SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory,
      ...(installed ? { PATH: process.env.SEDIMENT_PI_TEST_INSTALLED_BIN! + delimiter + process.env.PATH } : {}),
    });
    assert.equal(bodies.length, 1, "storage failure must still attempt bounded delivery");
    assert.match(result.stderr, /delivery_mode channel=decision mode=best_effort reason=unsafe_storage/);
    assert.doesNotMatch(result.stderr, /capture_failed|synthetic-private-source-and-token/);
    assert.deepEqual(readdirSync(directory), []);
    const firstBody = bodies[0];
    assert.ok(firstBody);
    const parsed = JSON.parse(firstBody.toString());
    assert.equal(parsed.schema_version, 1);
    const [event] = parsed.events;
    assert.equal(event.kind, "developer_decision");
    assert.equal("occurred_at" in event, false);
    assert.equal(event.call_ref_id, "call-original");
    assert.equal(event.session_id, "session-original");
    if (installed) {
      const marker = JSON.parse(readFileSync(join(root, ".git", "sediment-sessions"), "utf8"));
      assert.equal(marker.session_id, "session-original");
      assert.equal(marker.tool, "pi");
    } else {
      assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
    }
  });

  test(`buffered Decision survives restart through ${installed ? "installed wheel command" : "standalone helper copy"}`, {
    skip: installed && !process.env.SEDIMENT_PI_TEST_INSTALLED_BIN ? "set SEDIMENT_PI_TEST_INSTALLED_BIN for installed wheel acceptance" : false,
  }, async (t) => {
    const { root, directory } = fixture(t);
    const { endpoint, bodies } = await receiver(t);
    const env = {
      SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory,
      ...(installed ? { PATH: process.env.SEDIMENT_PI_TEST_INSTALLED_BIN! } : {}),
    };
    const first = await runExtension(root, env);
    assert.equal(first.stdout.trim(), "completed");
    assert.doesNotMatch(first.stderr, /channel=decision/);
    assert.equal(bodies.length, 0, "enqueue must not wait for network delivery");
    const dbPath = join(directory, "delivery.sqlite3");
    assert.equal(existsSync(dbPath), true);
    const queued = JSON.parse(execFileSync(python, [
      "-c",
      "import base64, json, sqlite3, sys; " +
      "conn = sqlite3.connect(sys.argv[1]); " +
      "rows = conn.execute('SELECT delivery_id, captured_at, body FROM deliveries WHERE completed_at IS NULL').fetchall(); " +
      "print(json.dumps([{'delivery_id': r[0], 'captured_at': r[1], 'body_b64': base64.b64encode(r[2]).decode()} for r in rows]))",
      dbPath,
    ], { encoding: "utf8" }));
    assert.equal(queued.length, 1);
    const header = queued[0];
    const body = Buffer.from(header.body_b64, "base64");
    assert.match(header.delivery_id, /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/);
    assert.equal(Date.parse(header.captured_at), observedMs);
    const [event] = JSON.parse(body.toString()).events;
    assert.equal(event.kind, "developer_decision");
    assert.equal("occurred_at" in event, false);
    assert.equal(event.call_ref_id, "call-original");
    assert.doesNotMatch(body.toString(), new RegExp(privateText));
    const restarted = await runExtension(root, env, { startup: true, tool: false });
    assert.equal(restarted.stdout.trim(), "completed");
    assert.equal(bodies.length, 1);
    assert.deepEqual(bodies[0], body, "replay must send the exact prepared body");
    const receipt = JSON.parse(execFileSync(python, [
      "-c",
      "import json, sqlite3, sys; " +
      "conn = sqlite3.connect(sys.argv[1]); " +
      "row = conn.execute('SELECT status, reason, body FROM deliveries WHERE delivery_id = ?', (sys.argv[2],)).fetchone(); " +
      "print(json.dumps({'status': row[0], 'reason': row[1], 'body_cleared': row[2] is None}))",
      dbPath, header.delivery_id,
    ], { encoding: "utf8" }));
    assert.equal(receipt.status, "acknowledged");
    assert.equal(receipt.reason, "events_delivered");
    assert.equal(receipt.body_cleared, true);
  });
}

test("storage fault with failed direct acknowledgment stays visibly failed", async (t) => {
  const { root, directory } = fixture(t);
  mkdirSync(directory);
  chmodSync(directory, 0o755);
  const { endpoint, bodies } = await receiver(t, '{"partialSuccess":{}}');
  const result = await runExtension(root, { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory });
  assert.equal(bodies.length, 1);
  assert.match(result.stderr, /capture_failed channel=decision reason=nonzero_exit/);
  assert.deepEqual(readdirSync(directory), []);
  assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
});

for (const mutation of ["empty", "wrong-id", "wrong-version", "wrong-status", "wrong-reason", "extra-field", "unknown-fallback", "false-durable", "oversized", "nonzero"]) {
  test(`enqueue ${mutation} is visible and does not suppress Attribution`, async (t) => {
    const { root, scripts, directory } = fixture(t);
    const { endpoint } = await receiver(t);
    writeFileSync(join(scripts, "sediment_delivery.py"), `
import json, sys
request = json.load(sys.stdin)
result = {"format_version": 2, "delivery_id": request["delivery_id"], "status": "queued", "reason": "buffered"}
mutation = ${JSON.stringify(mutation)}
if mutation == "wrong-id": result["delivery_id"] = "00000000-0000-4000-8000-000000000000"
if mutation == "wrong-version": result["format_version"] = 1
if mutation == "wrong-status": result["status"] = "acknowledged"
if mutation == "wrong-reason": result["reason"] = "unknown"
if mutation == "extra-field": result["private"] = ${JSON.stringify(privateText)}
if mutation == "unknown-fallback": result.update(status="acknowledged", reason="events_delivered", fallback_reason=${JSON.stringify(privateText)})
if mutation == "false-durable": result["fallback_reason"] = "unsafe_storage"
if mutation == "nonzero": sys.exit(1)
if mutation == "oversized": print(${JSON.stringify(privateText)} * 10000)
elif mutation != "empty": print(json.dumps(result))
`);
    const result = await runExtension(root, { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory });
    assert.equal(result.stdout.trim(), "completed");
    assert.match(result.stderr, /channel=decision reason=(invalid_acknowledgment|stdout_too_large|nonzero_exit)/);
    assert.doesNotMatch(result.stderr, new RegExp(privateText));
    assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
  });
}

test("matching already-buffered acknowledgment allows Attribution to continue", async (t) => {
  const { root, scripts, directory } = fixture(t);
  const { endpoint } = await receiver(t);
  writeFileSync(join(scripts, "sediment_delivery.py"), `
import json, sys
request = json.load(sys.stdin)
print(json.dumps({"format_version": 2, "delivery_id": request["delivery_id"], "status": "queued", "reason": "already_buffered"}))
`);
  const result = await runExtension(root, { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory });
  assert.doesNotMatch(result.stderr, /channel=decision/);
  assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
});

test("startup drain timeout leaves every prepared body intact and pi continues", async (t) => {
  const { root, directory } = fixture(t);
  const { endpoint, bodies } = await receiver(t, "{}", 200, true);
  const env = { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory };
  for (let index = 0; index < 3; index++) await runExtension(root, env);
  const dbPath = join(directory, "delivery.sqlite3");
  const snapshot = (): [string, string][] => JSON.parse(execFileSync(python, [
    "-c",
    "import base64, json, sqlite3, sys; " +
    "conn = sqlite3.connect(sys.argv[1]); " +
    "rows = conn.execute('SELECT delivery_id, body FROM deliveries WHERE completed_at IS NULL ORDER BY enqueued_at, delivery_id').fetchall(); " +
    "print(json.dumps([[r[0], base64.b64encode(r[1]).decode()] for r in rows]))",
    dbPath,
  ], { encoding: "utf8" }));
  const prepared = snapshot();
  assert.equal(prepared.length, 3);
  rmSync(join(root, "marked"));
  const started = performance.now();
  const result = await runExtension(root, env, { startup: true });
  assert.match(result.stderr, /channel=delivery reason=timeout/);
  assert.equal(result.stdout.trim(), "completed");
  assert.ok(performance.now() - started < 13_000);
  assert.ok(bodies.length >= 1);
  const after = new Map(snapshot());
  for (const [id, bodyB64] of prepared) {
    assert.equal(after.get(id), bodyB64);
  }
  assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
});

test("missing delivery helper is visible and does not fall back to network or suppress Attribution", async (t) => {
  const { root, scripts, directory } = fixture(t);
  rmSync(join(scripts, "sediment_delivery.py"));
  const { endpoint, bodies } = await receiver(t);
  const result = await runExtension(root, { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory });
  assert.match(result.stderr, /channel=decision reason=helper_missing/);
  assert.equal(bodies.length, 0);
  assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
});

for (const endpoint of ["", "http://remote.invalid"]) {
  test(`absent or rejected endpoint ${JSON.stringify(endpoint)} never invokes delivery or content capture`, async (t) => {
    const { root, scripts, directory } = fixture(t);
    writeFileSync(join(scripts, "sediment_delivery.py"), `from pathlib import Path\nPath("delivery-read").write_text("bad")\n`);
    const result = await runExtension(root, { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: directory }, { startup: true });
    assert.equal(result.stdout.trim(), "completed");
    assert.equal(existsSync(directory), false);
    assert.equal(existsSync(join(root, "delivery-read")), false);
    assert.doesNotMatch(result.stderr, /content|transcript/);
  });
}

for (const [status, body] of [[200, EVENTS_OK], [200, LEGACY_EVENTS_OK], [200, EVENTS_OK.replace("0}", "-1}")], [200, "{}"], [200, "[]"], [200, ""], [200, '{"partialSuccess":{}}'], [201, EVENTS_OK], [200, " ".repeat(20_000) + EVENTS_OK]] as const) {
  test(`direct events acknowledgment status=${status} body=${body.slice(0, 20)}${body.slice(-20)}`, async (t) => {
    const { root, directory } = fixture(t);
    const { endpoint } = await receiver(t, body, status);
    const result = await runExtension(root, { SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_DELIVERY_DIR: "   " }, { startup: true });
    if (status === 200 && (body === EVENTS_OK || body === LEGACY_EVENTS_OK)) assert.doesNotMatch(result.stderr, /channel=decision/);
    else assert.match(result.stderr, /channel=decision reason=post_failed/);
    assert.equal(existsSync(directory), false);
    assert.equal(readFileSync(join(root, "marked"), "utf8"), "yes");
  });
}

test("settle and shutdown readings are two dated observations of one edit", async (t) => {
  const { root, scripts } = fixture(t);
  const cli = fileURLToPath(new URL("../../../cli", import.meta.url));
  writeFileSync(join(scripts, "sediment_transcript.py"), `import sys
sys.path.insert(0, ${JSON.stringify(cli)})
from sediment_cli.transcript import main
sys.exit(main())
`);
  const source = join(root, "source.py");
  const session = join(root, "session.jsonl");
  const message = (id: string, body: object) => ({ type: "message", id, parentId: null, message: body });
  writeFileSync(session, [
    { type: "session", version: 3, id: "session-original", cwd: root },
    message("call", { role: "assistant", timestamp: observedMs, content: [
      { type: "toolCall", id: "call-original", name: "write", arguments: { path: "source.py", content: "first" } },
    ] }),
    message("result", { role: "toolResult", toolCallId: "call-original", isError: false, timestamp: observedMs }),
  ].map((entry) => JSON.stringify(entry)).join("\n"));
  const { endpoint, bodies } = await receiver(t);
  const { stderr } = await execute(process.execPath, ["--no-warnings", "--input-type=module", "-e", `
    import { writeFileSync } from "node:fs";
    import sedimentPi from ${JSON.stringify(extension)};
    const handlers = new Map();
    sedimentPi({ on: (name, handler) => handlers.set(name, handler) });
    const ctx = { cwd: ${JSON.stringify(root)}, sessionManager: {
      getSessionId: () => "session-original", getSessionFile: () => ${JSON.stringify(session)},
    } };
    for (const [name, text] of [["agent_settled", "first"], ["session_shutdown", "revised"]]) {
      writeFileSync(${JSON.stringify(source)}, text);
      await handlers.get(name)({ reason: "quit" }, ctx);
    }
  `], {
    cwd: root,
    env: {
      PATH: "", HOME: root, SEDIMENT_SCRIPT_DIR: scripts, SEDIMENT_PYTHON: python,
      SEDIMENT_EVENTS_ENDPOINT: endpoint, SEDIMENT_INGEST_TOKEN: privateText,
      SEDIMENT_PI_TRANSCRIPTS: "1", SEDIMENT_EXTRACT_ON_SETTLE: "1",
    },
    timeout: 15_000,
  });
  assert.equal(stderr, "");
  const events = bodies.flatMap((body) => JSON.parse(body.toString()).events);
  assert.deepEqual(events.map((event) => event.observed_file_text), ["first", "revised"]);
  assert.deepEqual(events.map((event) => event.call_ref_id), ["call-original", "call-original"]);
  assert.ok(Date.parse(events[0].observed_at) < Date.parse(events[1].observed_at));
});
