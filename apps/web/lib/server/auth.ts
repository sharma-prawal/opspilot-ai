// Server-only authentication for the BFF (audit finding H1). Never import from client components.
//
// Two sign-in modes (OPSPILOT_WEB_AUTH_MODE):
//   - passphrase (default): local operators authenticate once with a passphrase configured in .env; the BFF issues an
//     HMAC-signed, HttpOnly, SameSite=Strict session cookie and calls the API with OPERATOR_TOKEN.
//   - oidc (v0.17, D189): authorization code + PKCE against OPSPILOT_WEB_OIDC_ISSUER (lib/server/oidc.ts). The session
//     cookie holds the user's access and refresh tokens, so it is encrypted (AES-256-GCM), not only signed; the BFF
//     forwards the access token and the API verifies it. Tokens never reach the browser's JavaScript.
// Mutations additionally require:
//   - same-origin Origin (and Sec-Fetch-Site when the browser sends it),
//   - a CSRF token bound to the session (double-submit via the x-opspilot-csrf header),
//   - Content-Type: application/json.
// If the auth secrets are not configured, every request fails closed (503); there is no bypass.
import { createCipheriv, createDecipheriv, createHash, createHmac, hkdfSync, randomBytes, timingSafeEqual } from "node:crypto";

export type Role = "viewer" | "operator" | "approver";
export type AuthMode = "passphrase" | "oidc";
export interface Session {
  sub: string; // display name (passphrase: the name typed at sign-in; OIDC: the API-verified username)
  role: Role; // highest role, for display
  roles: Role[];
  exp: number;
  csrf: string;
  mode: AuthMode;
  subject?: string; // OIDC ``sub``
  // OIDC only; server-side, never returned to the browser
  at?: string;
  rt?: string;
  atExp?: number;
}

export const SESSION_COOKIE = "opspilot_session";
export const CSRF_HEADER = "x-opspilot-csrf";
const SESSION_TTL_S = 8 * 3600;
const RANK: Record<Role, number> = { viewer: 0, approver: 1, operator: 2 };

export class AuthError extends Error {
  constructor(public status: 401 | 403 | 413 | 415 | 429 | 502 | 503, public klass: string, message: string) { super(message); }
}

interface AuthConfig { mode: AuthMode; sessionSecret: string; operatorPassphrase: string; viewerPassphrase?: string; expectedOrigin?: string }

export function authMode(): AuthMode {
  return process.env.OPSPILOT_WEB_AUTH_MODE === "oidc" ? "oidc" : "passphrase";
}

export function authConfig(): AuthConfig {
  const mode = authMode();
  const sessionSecret = process.env.OPSPILOT_WEB_SESSION_SECRET ?? "";
  const operatorPassphrase = process.env.OPSPILOT_WEB_OPERATOR_PASSPHRASE ?? "";
  if (sessionSecret.length < 32 || (mode === "passphrase" && operatorPassphrase.length < 12)) {
    throw new AuthError(503, "auth_not_configured",
      "web authentication is not configured (OPSPILOT_WEB_SESSION_SECRET >= 32 chars, OPSPILOT_WEB_OPERATOR_PASSPHRASE >= 12 chars)");
  }
  return { mode, sessionSecret, operatorPassphrase, viewerPassphrase: process.env.OPSPILOT_WEB_VIEWER_PASSPHRASE || undefined,
           expectedOrigin: process.env.OPSPILOT_WEB_ORIGIN || undefined };
}

const b64 = (b: Buffer) => b.toString("base64url");
const sign = (secret: string, body: string) => b64(createHmac("sha256", secret).update(body).digest());
const digestEq = (a: string, b: string) =>
  timingSafeEqual(createHash("sha256").update(a).digest(), createHash("sha256").update(b).digest());

/** Passphrase roles: the operator passphrase grants everything (one shared local identity), viewer reads. */
export function passphraseRoles(role: Role): Role[] {
  return role === "operator" ? ["viewer", "operator", "approver"] : ["viewer"];
}

export function highestRole(roles: Role[]): Role {
  return roles.reduce<Role>((best, r) => (RANK[r] > RANK[best] ? r : best), "viewer");
}

export function hasRole(session: Session, role: Role): boolean {
  return session.roles.includes(role);
}

export function issueSession(sub: string, role: Role, now = Date.now()): { value: string; session: Session } {
  const { sessionSecret } = authConfig();
  const session: Session = { sub, role, roles: passphraseRoles(role), exp: Math.floor(now / 1000) + SESSION_TTL_S,
                             csrf: b64(randomBytes(24)), mode: "passphrase" };
  const body = b64(Buffer.from(JSON.stringify({ sub, role, exp: session.exp, csrf: session.csrf })));
  return { value: `${body}.${sign(sessionSecret, body)}`, session };
}

// -- encrypted cookies (OIDC session and the short-lived sign-in flow state) ------------------------------------------
function sealKey(purpose: string): Buffer {
  const { sessionSecret } = authConfig();
  return Buffer.from(hkdfSync("sha256", sessionSecret, "opspilot-web", `opspilot ${purpose} v1`, 32));
}

export function seal(purpose: string, data: unknown): string {
  const iv = randomBytes(12);
  const c = createCipheriv("aes-256-gcm", sealKey(purpose), iv);
  const ct = Buffer.concat([c.update(JSON.stringify(data), "utf8"), c.final()]);
  return `v2.${b64(Buffer.concat([iv, ct, c.getAuthTag()]))}`;
}

export function unseal<T>(purpose: string, value: string | undefined): T | null {
  if (!value?.startsWith("v2.")) return null;
  try {
    const raw = Buffer.from(value.slice(3), "base64url");
    if (raw.length < 29) return null;
    const d = createDecipheriv("aes-256-gcm", sealKey(purpose), raw.subarray(0, 12));
    d.setAuthTag(raw.subarray(raw.length - 16));
    const pt = Buffer.concat([d.update(raw.subarray(12, raw.length - 16)), d.final()]);
    return JSON.parse(pt.toString("utf8")) as T;
  } catch {
    return null;
  }
}

export function issueOidcSession(
  fields: { sub: string; subject: string; roles: Role[]; at: string; rt?: string; atExp: number },
  now = Date.now(),
): { value: string; session: Session } {
  const session: Session = {
    ...fields,
    role: highestRole(fields.roles),
    exp: Math.floor(now / 1000) + SESSION_TTL_S,
    csrf: b64(randomBytes(24)),
    mode: "oidc",
  };
  return { value: seal("session", session), session };
}

/** Re-seal after a token refresh, keeping the CSRF token and the session's absolute expiry. */
export function resealOidcSession(session: Session): string {
  return seal("session", session);
}

export function readSession(cookieValue: string | undefined, now = Date.now()): Session | null {
  const { sessionSecret, mode } = authConfig();
  if (!cookieValue) return null;
  const nowS = Math.floor(now / 1000);
  if (mode === "oidc") {  // only encrypted OIDC sessions; a passphrase cookie is not accepted in this mode
    const s = unseal<Session>("session", cookieValue);
    if (!s || s.mode !== "oidc" || typeof s.exp !== "number" || s.exp <= nowS || !Array.isArray(s.roles)) return null;
    return s;
  }
  const [body, sig] = cookieValue.split(".");
  if (!body || !sig || !digestEq(sig, sign(sessionSecret, body))) return null;
  try {
    const s = JSON.parse(Buffer.from(body, "base64url").toString()) as Session;
    if (typeof s.exp !== "number" || s.exp <= nowS) return null;
    if (s.role !== "viewer" && s.role !== "operator") return null;
    return { sub: s.sub, role: s.role, roles: passphraseRoles(s.role), exp: s.exp, csrf: s.csrf, mode: "passphrase" };
  } catch {
    return null;
  }
}

/** What the browser may see of a session (never tokens). */
export function publicSession(s: Session): Record<string, unknown> {
  return { authenticated: true, sub: s.sub, role: s.role, roles: s.roles, csrf: s.csrf, exp: s.exp, mode: s.mode };
}

export function checkPassphrase(passphrase: string): Role | null {
  const cfg = authConfig();
  if (digestEq(passphrase, cfg.operatorPassphrase)) return "operator";
  if (cfg.viewerPassphrase && digestEq(passphrase, cfg.viewerPassphrase)) return "viewer";
  return null;
}

export function cookieAttributes(req: Request, maxAge = SESSION_TTL_S): string {
  const secure = new URL(req.url).protocol === "https:" || process.env.NODE_ENV === "production";
  return `Path=/; HttpOnly; SameSite=Strict; Max-Age=${maxAge}${secure ? "; Secure" : ""}`;
}

export function cookieValue(req: Request, name = SESSION_COOKIE): string | undefined {
  const raw = req.headers.get("cookie") ?? "";
  for (const part of raw.split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return v.join("=");
  }
  return undefined;
}

/** Origins this server answers on: OPSPILOT_WEB_ORIGIN if set, else the scheme + Host the browser used.
 * (req.url may be normalised by the framework, e.g. 127.0.0.1 -> localhost, so Host is authoritative.) */
function expectedOrigins(req: Request): Set<string> {
  const configured = authConfig().expectedOrigin;
  if (configured) return new Set([configured]);
  const url = new URL(req.url);
  const host = req.headers.get("host");
  const proto = (req.headers.get("x-forwarded-proto") ?? url.protocol.replace(":", "")).split(",")[0].trim();
  return new Set([url.origin, ...(host ? [`${proto}://${host}`] : [])]);
}

export function assertSameOrigin(req: Request): void {
  const origin = req.headers.get("origin");
  if (!origin || !expectedOrigins(req).has(origin)) {
    throw new AuthError(403, "cross_origin", "cross-origin or missing Origin");
  }
  const site = req.headers.get("sec-fetch-site");
  if (site && site !== "same-origin") throw new AuthError(403, "cross_origin", `Sec-Fetch-Site ${site} not allowed`);
}

export function assertJson(req: Request): void {
  const ctype = (req.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
  if (ctype !== "application/json") throw new AuthError(415, "unsupported_media_type", "Content-Type must be application/json");
}

export function assertCsrf(req: Request, session: Session): void {
  const token = req.headers.get(CSRF_HEADER) ?? "";
  if (!token || !digestEq(token, session.csrf)) throw new AuthError(403, "csrf", "missing or invalid CSRF token");
}

/** Same-origin + JSON (+ CSRF when a session exists) for any state-changing request. Origin checks alone
 * are not authentication: callers must also hold a valid session (checked separately). */
export function assertSafeMutation(req: Request, session: Session | null): void {
  assertSameOrigin(req);
  assertJson(req);
  if (session) assertCsrf(req, session);
}

export function errorResponse(e: AuthError): Response {
  return Response.json({ error: { class: e.klass, message: e.message } }, { status: e.status });
}

// Simple per-process login throttle (local single-operator deployment).
const failures = new Map<string, { n: number; until: number }>();
export function throttle(key: string, failed: boolean, now = Date.now()): void {
  const f = failures.get(key);
  if (!failed) { failures.delete(key); return; }
  const n = (f && f.until > now ? f.n : 0) + 1;
  failures.set(key, { n, until: now + 5 * 60_000 });
}
export function throttled(key: string, now = Date.now()): boolean {
  const f = failures.get(key);
  return !!f && f.until > now && f.n >= 5;
}
