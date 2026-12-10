// SPDX-License-Identifier: MIT
// The Sediment client capture contract (docs/agents/capture-clients.md) —
// pure builders and env resolution. No I/O here; the wiring lives in
// lib/register.ts. Decisions are native POST /v1/events JSON.

import { dirname } from "node:path";

// The contract scopes decisions to edit tools; reads stay out.
export const EDIT_TOOLS: ReadonlySet<string> = new Set(["edit", "write"]);

export interface DecisionInput {
  agent: string;
  sessionId: string;
  callId: string;
  toolName: string;
  decision: "accept" | "reject";
  explicit: boolean;
  filePath: string;
  occurredAt: string;
}

export interface DecisionEvent {
  kind: "developer_decision";
  agent_harness: string;
  session_id: string;
  call_id: string;
  file_path: string;
  accepted: boolean;
  explicit: boolean;
  interaction_mode: "agent";
  occurred_at: string;
  raw: { tool_name: string };
  user_id?: string;
}

export interface EventsPayload {
  schema_version: 1;
  events: DecisionEvent[];
}

export function buildDecisionEvent(input: DecisionInput): DecisionEvent {
  return {
    kind: "developer_decision",
    agent_harness: input.agent,
    session_id: input.sessionId,
    call_id: input.callId,
    file_path: input.filePath,
    accepted: input.decision === "accept",
    explicit: input.explicit,
    interaction_mode: "agent",
    occurred_at: input.occurredAt,
    raw: { tool_name: input.toolName },
  };
}

export function buildEventsPayload(
  events: DecisionEvent[],
  userId: string | null,
): EventsPayload {
  return {
    schema_version: 1,
    events: userId
      ? events.map((event) => ({ ...event, user_id: userId }))
      : events,
  };
}

export interface Env {
  [key: string]: string | undefined;
}

/**
 * The ingest endpoint, or null when not opted in. Deliberately NO
 * OTEL_EXPORTER_OTLP_ENDPOINT fallback: a generic collector must never
 * receive decision events. An origin, /v1/logs, or /v1/events all resolve
 * to <origin>/v1/events. Explicit opt-in only (same posture as the Python
 * clients).
 */
export function resolveEndpoint(env: Env): string | null {
  // WHATWG URL parsing tolerates surrounding whitespace, so trim before the
  // slash-strip — mirrors the Python sibling (cli/sediment_cli/transcript.py).
  const base = (env.SEDIMENT_OTLP_ENDPOINT ?? "").trim().replace(/\/+$/, "");
  if (!base) return null;
  let endpoint: URL;
  try {
    endpoint = new URL(base);
  } catch {
    return null;
  }
  const host = endpoint.hostname.toLowerCase();
  const ipv4Loopback = /^127(?:\.\d{1,3}){3}$/.test(host);
  const loopback =
    host === "localhost" || host === "::1" || host === "[::1]" || ipv4Loopback;
  if (
    !["http:", "https:"].includes(endpoint.protocol) ||
    endpoint.username ||
    endpoint.password ||
    endpoint.search ||
    endpoint.hash ||
    !["/", "/v1/logs", "/v1/events"].includes(endpoint.pathname) ||
    (endpoint.protocol === "http:" && !loopback)
  ) {
    return null;
  }
  return `${endpoint.protocol}//${endpoint.host}/v1/events`;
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
 * The decision a tool_execution_end carries, or null when there is none to
 * emit. Stock pi has no human approval gesture, so an applied edit is an
 * implicit accept; an errored execution never touched the file and emits
 * nothing (absent, never guessed at).
 */
export function decisionFromToolEnd(
  toolName: string,
  isError: boolean,
): { decision: "accept"; explicit: false } | null {
  if (!EDIT_TOOLS.has(toolName) || isError) return null;
  return { decision: "accept", explicit: false };
}

/** file_path from tool args; "" when unobservable (the reject convention). */
export function filePathFromArgs(args: unknown): string {
  if (typeof args !== "object" || args === null) return "";
  const path = (args as Record<string, unknown>).path;
  return typeof path === "string" ? path : "";
}

/**
 * The cwd `mark` should run in: the edited file's directory when the path is
 * absolute, else the session cwd. ACP agents edit clones beneath the
 * workspace root — the session cwd is not a git repo, so `mark` there heals
 * nothing. Any directory inside the repo works: git walks up to the repo
 * root.
 */
export function markCwd(filePath: string, sessionCwd: string): string {
  return filePath.startsWith("/") ? dirname(filePath) : sessionCwd;
}
