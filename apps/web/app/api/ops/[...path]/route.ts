// Backend-for-frontend proxy (audit finding H1).
//
// Every request requires a valid session. Mutations also require same-origin, a session-bound CSRF token
// and application/json. Authorization is per route: viewers may read and search; operator actions require
// the operator role. The backend operator token is attached server-side only after these checks and is
// never returned to the browser. Operator identity for decisions/cancellations comes from the session,
// not from the request body.
// v0.17 OIDC mode: every request carries the user's access token instead (refreshed here when it is about to expire);
// the API verifies it and enforces roles itself. Approval decisions need the approver role.
import type { NextRequest } from "next/server";
import {
  AuthError, SESSION_COOKIE, assertSafeMutation, cookieAttributes, cookieValue, errorResponse, hasRole, readSession,
  type Role, type Session,
} from "@/lib/server/auth";
import { refreshIfNeeded } from "@/lib/server/oidc";
import { redact } from "@/lib/server/redact";

const API = process.env.OPSPILOT_API_URL ?? "http://127.0.0.1:8000";
const READABLE = /^(api\/v1\/auth\/me|api\/v1\/(system|knowledge|incidents|investigations|approvals|connectors)(\/[\w\-./]*)?|api\/v1\/alerts(\/(status|[0-9a-f-]{36}(\/dismiss)?))?|health\/(live|ready|dependencies))$/;
// v0.16: the alert inbox is readable and an operator may dismiss; the Alertmanager webhook is never proxied (Alertmanager
// calls the API directly with its own token, and the browser must not be able to post alerts).

interface Rule { pattern: RegExp; role: Role; identity?: "decided_by" | "actor" }
const MUTATIONS: Rule[] = [
  { pattern: /^api\/v1\/knowledge\/search$/, role: "viewer" },
  { pattern: /^api\/v1\/knowledge\/ingest$/, role: "operator" },
  { pattern: /^api\/v1\/incidents\/simulate$/, role: "operator" },
  // v0.5 uploaded evidence (files travel as JSON text; size bounded below and again by the API)
  { pattern: /^api\/v1\/incidents\/upload\/preview$/, role: "operator" },
  { pattern: /^api\/v1\/incidents\/upload$/, role: "operator" },
  { pattern: /^api\/v1\/incidents\/[0-9a-f-]{36}\/discard$/, role: "operator" },
  // v0.6 connected observability: connection tests, service discovery and snapshots contact the configured
  // Loki/Prometheus/Datadog/Azure Monitor/AWS CloudWatch, so they are operator-only. The request carries IDs and a
  // time window, never a URL, workspace, region, log group, table or query. v0.15: custom adapters add their own
  // kinds, so any connector-kind slug is forwarded; the API answers unknown kinds with an error.
  { pattern: /^api\/v1\/connectors\/[a-z][a-z0-9_]{1,30}\/(test|services)$/, role: "operator" },
  { pattern: /^api\/v1\/incidents\/connected\/preview$/, role: "operator" },
  { pattern: /^api\/v1\/incidents\/connected$/, role: "operator" },
  { pattern: /^api\/v1\/incidents\/[0-9a-f-]{36}\/investigations$/, role: "operator" },
  { pattern: /^api\/v1\/investigations\/[0-9a-f-]{36}\/resume$/, role: "operator" },
  { pattern: /^api\/v1\/investigations\/[0-9a-f-]{36}\/cancel$/, role: "operator", identity: "actor" },
  { pattern: /^api\/v1\/approvals\/[0-9a-f-]{36}\/decision$/, role: "approver", identity: "decided_by" },
  { pattern: /^api\/v1\/alerts\/[0-9a-f-]{36}\/dismiss$/, role: "operator" },
];
// Largest accepted request body: 8 MB of uploaded file text plus JSON escaping and metadata (the API re-checks
// every per-file and total limit on the decoded content).
const MAX_BODY_BYTES = 12 * 1024 * 1024;

function authenticate(req: Request): Session {
  const session = readSession(cookieValue(req));
  if (!session) throw new AuthError(401, "unauthenticated", "sign in required");
  return session;
}

async function upstream(req: NextRequest, joined: string, body: string | undefined, session: Session): Promise<Response> {
  const headers: Record<string, string> = { "content-type": "application/json" };
  const rid = req.headers.get("x-request-id");
  if (rid && /^[\w-]{1,64}$/.test(rid)) headers["x-request-id"] = rid;
  if (session.mode === "oidc") {
    headers.authorization = `Bearer ${session.at ?? ""}`;  // the API verifies it (D189); never the operator token
  } else if (req.method === "POST") {
    const token = process.env.OPERATOR_TOKEN ?? "";
    if (token.length < 16) throw new AuthError(503, "backend_auth_not_configured", "OPERATOR_TOKEN not configured");
    headers.authorization = `Bearer ${token}`;
  }
  try {
    const res = await fetch(`${API}/${joined}${req.nextUrl.search}`, { method: req.method, headers, body, cache: "no-store" });
    // Only status, content-type and body are relayed; no upstream headers (e.g. cookies) pass through.
    // JSON bodies pass the shared redaction policy (finding E).
    const type = res.headers.get("content-type") ?? "application/json";
    let out: BodyInit | null = res.body;
    if (type.includes("json")) {
      const raw = await res.text();
      try { out = JSON.stringify(redact(JSON.parse(raw))); } catch { out = raw; }
    }
    return new Response(out, { status: res.status, headers: { "content-type": type, "cache-control": "no-store" } });
  } catch {
    return Response.json({ error: { class: "unavailable", message: "OpsPilot API unreachable" } }, { status: 502 });
  }
}

async function handle(req: NextRequest, ctx: RouteContext<"/api/ops/[...path]">): Promise<Response> {
  try {
    const { path } = await ctx.params;
    const joined = path.join("/");
    if (!READABLE.test(joined) || joined.includes("..")) {
      return Response.json({ error: { class: "not_found", message: "unknown API path" } }, { status: 404 });
    }
    const session = authenticate(req);
    const refreshed = await refreshIfNeeded(session);
    const withCookie = (res: Response): Response => {
      if (refreshed) res.headers.append("set-cookie", `${SESSION_COOKIE}=${refreshed}; ${cookieAttributes(req)}`);
      return res;
    };
    if (req.method === "GET") return withCookie(await upstream(req, joined, undefined, session));

    const rule = MUTATIONS.find((r) => r.pattern.test(joined));
    if (!rule) return Response.json({ error: { class: "not_found", message: "unknown API path" } }, { status: 404 });
    assertSafeMutation(req, session);
    if (!hasRole(session, rule.role)) {
      throw new AuthError(403, "forbidden", `this requires the ${rule.role} role`);
    }
    let payload: unknown = {};
    const declared = Number(req.headers.get("content-length") ?? "0");
    if (declared > MAX_BODY_BYTES) throw new AuthError(413, "payload_too_large", "request body too large");
    const raw = await req.text();
    if (raw.length > MAX_BODY_BYTES) throw new AuthError(413, "payload_too_large", "request body too large");
    if (raw) {
      try { payload = JSON.parse(raw); } catch { throw new AuthError(415, "unsupported_media_type", "invalid JSON body"); }
    }
    if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
      throw new AuthError(415, "unsupported_media_type", "JSON object body required");
    }
    if (rule.identity) (payload as Record<string, unknown>)[rule.identity] = session.sub; // attributable, not spoofable
    return withCookie(await upstream(req, joined, JSON.stringify(payload), session));
  } catch (e) {
    if (e instanceof AuthError) return errorResponse(e);
    throw e;
  }
}

export const GET = handle;
export const POST = handle;
