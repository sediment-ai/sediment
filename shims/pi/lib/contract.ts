// SPDX-License-Identifier: MIT
// The Sediment client capture contract (docs/agents/capture-clients.md) —
// pure builders and env resolution. No I/O here; the wiring lives in
// lib/register.ts.

import { posix, win32 } from "node:path";

// The contract scopes decisions to edit tools; reads stay out.
export const EDIT_TOOLS: ReadonlySet<string> = new Set(["edit", "write"]);

export type VerdictKind =
  | "explicit_accept"
  | "explicit_reject"
  | "implicit_apply"
  | "policy_deny"
  | "auto_classifier_deny";

export interface DeveloperDecisionEvent {
  kind: "developer_decision";
  session_id: string;
  user_id?: string;
  agent_harness: string;
  file_path?: string;
  verdict_kind: VerdictKind;
  interaction_mode: "agent" | "inline";
  call_ref_kind: "tool_call";
  call_ref_id: string;
  tool_name: string;
  occurred_at?: string;
}

export interface EventsPayload {
  schema_version: 1;
  events: DeveloperDecisionEvent[];
}

export interface DecisionInput {
  agent: string;
  sessionId: string;
  callId: string;
  toolName: string;
  verdictKind: VerdictKind;
  filePath: string;
  occurredAt?: string | null;
  userId?: string | null;
}

export function buildDecisionEvent(
  input: DecisionInput,
): DeveloperDecisionEvent {
  const event: DeveloperDecisionEvent = {
    kind: "developer_decision",
    session_id: input.sessionId,
    agent_harness: input.agent,
    verdict_kind: input.verdictKind,
    interaction_mode: "agent",
    call_ref_kind: "tool_call",
    call_ref_id: input.callId,
    tool_name: input.toolName,
  };
  // Omit unknown paths and source event times; never fill from receipt time.
  if (input.filePath) event.file_path = input.filePath;
  if (input.occurredAt) event.occurred_at = input.occurredAt;
  if (input.userId) event.user_id = input.userId;
  return event;
}

export function buildEventsPayload(
  events: DeveloperDecisionEvent[],
): EventsPayload {
  return { schema_version: 1, events };
}

export interface Env {
  [key: string]: string | undefined;
}

function isLoopbackHost(host: string): boolean {
  const name = host.toLowerCase().replace(/^\[|\]$/g, "");
  if (name === "localhost" || name === "::1") return true;
  const ipv4 = name.match(/^127(?:\.(\d{1,3})){3}$/);
  if (ipv4) {
    return name.split(".").every((part) => Number(part) <= 255);
  }
  const dotted = name.match(/^::ffff:(\d+)\.(\d+)\.(\d+)\.(\d+)$/);
  if (dotted) {
    const parts = dotted.slice(1).map(Number);
    return parts.every((part) => part <= 255) && parts[0] === 127;
  }
  const mapped = name.match(/^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/);
  const high = mapped?.[1];
  if (high === undefined) return false;
  return Number.parseInt(high, 16) >> 8 === 127;
}

function parseAllowedUrl(
  raw: string | undefined,
  allowedPaths: readonly string[],
): URL | null {
  // WHATWG URL parsing tolerates surrounding whitespace, so trim before the
  // slash-strip — mirrors the Python sibling (cli/sediment_cli/transcript.py).
  const base = (raw ?? "").trim().replace(/\/+$/, "");
  if (!base) return null;
  let endpoint: URL;
  try {
    endpoint = new URL(base);
  } catch {
    return null;
  }
  const loopback = isLoopbackHost(endpoint.hostname);
  if (
    !["http:", "https:"].includes(endpoint.protocol) ||
    endpoint.username ||
    endpoint.password ||
    endpoint.search ||
    endpoint.hash ||
    !allowedPaths.includes(endpoint.pathname) ||
    (endpoint.protocol === "http:" && !loopback)
  ) {
    return null;
  }
  return endpoint;
}

/** Validate a bare API origin (HTTPS or literal loopback HTTP, no path/query/creds). */
export function resolveOrigin(raw: string | undefined): string | null {
  const endpoint = parseAllowedUrl(raw, ["/"]);
  return endpoint ? endpoint.origin : null;
}

/**
 * The native events ingest endpoint, or null when not opted in. Deliberately
 * NO OTEL_EXPORTER_OTLP_ENDPOINT fallback: explicit opt-in only (same posture
 * as the Python clients). Accepts an origin or /v1/events URL and normalizes
 * both to <origin>/v1/events.
 */
export function resolveEndpoint(env: Env): string | null {
  const endpoint = parseAllowedUrl(env.SEDIMENT_EVENTS_ENDPOINT, ["/", "/v1/events"]);
  return endpoint ? `${endpoint.origin}/v1/events` : null;
}

/** Pairs of an OTLP-spec list: `Key=url-encoded-value,Key2=...`. */
function* pairs(list: string | undefined): Generator<[string, string]> {
  for (const part of (list ?? "").split(",")) {
    const eq = part.indexOf("=");
    if (eq >= 0) yield [part.slice(0, eq).trim(), part.slice(eq + 1).trim()];
  }
}

export function resolveToken(env: Env): string | null {
  const token = env.SEDIMENT_INGEST_TOKEN;
  if (token) return token;
  // Safe to read the machine's generic OTLP headers here: the token is only
  // ever sent to the explicit sediment endpoint above.
  for (const [key, value] of pairs(env.OTEL_EXPORTER_OTLP_HEADERS)) {
    if (key.toLowerCase() !== "authorization") continue;
    const decoded = decodeURIComponent(value);
    const space = decoded.indexOf(" ");
    const scheme = space < 0 ? decoded : decoded.slice(0, space);
    const credential = space < 0 ? "" : decoded.slice(space + 1).trim();
    if (scheme.toLowerCase() === "bearer" && credential) return credential;
  }
  return null;
}

export function resourceUserId(env: Env): string | null {
  for (const [key, value] of pairs(env.OTEL_RESOURCE_ATTRIBUTES)) {
    if (key === "user.id" && value) return value;
  }
  return null;
}

/**
 * The verdict a tool_execution_end carries, or null when there is none to
 * emit. Stock pi has no human approval gesture, so an applied edit is an
 * implicit apply; an errored execution never touched the file and emits
 * nothing (absent, never guessed at).
 */
export function verdictFromToolEnd(
  toolName: string,
  isError: boolean,
): "implicit_apply" | null {
  if (!EDIT_TOOLS.has(toolName) || isError) return null;
  return "implicit_apply";
}

/** The path in the tool args, or "" when the caller can't observe one. */
export function filePathFromArgs(args: unknown): string {
  if (typeof args !== "object" || args === null) return "";
  const path = (args as Record<string, unknown>).path;
  return typeof path === "string" ? path : "";
}

const WINDOWS_ROOT = /^(?:[A-Za-z]:[\\/]|\\\\)/;

/**
 * The cwd `mark` should run in: the directory of the edited file, resolved
 * against the session cwd. ACP agents edit clones beneath the workspace root,
 * where the session cwd isn't a git repo. Any directory inside the repo works,
 * because git walks up to the repo root.
 *
 * The syntax of either path picks the rules, not the host, so a drive or UNC
 * path resolves the same way everywhere. pi expands `~`, `@` and `file:` paths
 * itself. This function doesn't, so those keep the session cwd.
 */
export function markCwd(filePath: string, sessionCwd: string): string {
  if (!filePath || /^(?:[~@]|file:)/.test(filePath)) return sessionCwd;
  const windows = WINDOWS_ROOT.test(filePath) || WINDOWS_ROOT.test(sessionCwd);
  const path = windows ? win32 : posix;
  return path.dirname(path.resolve(sessionCwd, filePath));
}
