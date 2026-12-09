// Server-only OIDC client for the BFF (v0.17, OPSPILOT_WEB_AUTH_MODE=oidc, D189). Never import from client components.
//
// Authorization code flow with PKCE (S256) and a confidential client: the client secret stays in this process.
//   1. /api/auth/oidc/login: random state + code verifier, sealed in a short-lived HttpOnly cookie (SameSite=Lax, so it
//      survives the identity provider's redirect back), then a redirect to the authorization endpoint.
//   2. /api/auth/oidc/callback: state must match; the code is exchanged server-to-server with the verifier. The BFF does
//      not decode tokens: it asks the API (GET /api/v1/auth/me), which verifies the access token and returns the
//      username and OpsPilot roles. Then the encrypted session cookie is set.
//   3. Requests: the access token is forwarded to the API; within 30 s of expiry it is refreshed with the refresh token.
//   4. Sign-out: the session cookie is cleared and the browser is sent to the provider's end-session endpoint.
// The issuer must be https, except on loopback (the local Keycloak of `make oidc-up`).
import { createHash, randomBytes } from "node:crypto";
import { AuthError, highestRole, issueOidcSession, resealOidcSession, seal, unseal, type Role, type Session } from "./auth";

const API = process.env.OPSPILOT_API_URL ?? "http://127.0.0.1:8000";
export const FLOW_COOKIE = "opspilot_oidc";
const FLOW_TTL_S = 600;
const REFRESH_MARGIN_S = 30;
const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);
const ROLES: Role[] = ["viewer", "operator", "approver"];

interface OidcConfig { issuer: string; clientId: string; clientSecret: string }
interface Discovery { authorization_endpoint: string; token_endpoint: string; end_session_endpoint?: string }
interface Flow { state: string; verifier: string; returnTo: string; exp: number }
interface Tokens { access_token: string; refresh_token?: string; expires_in?: number }

export function oidcConfig(): OidcConfig {
  const issuer = (process.env.OPSPILOT_WEB_OIDC_ISSUER ?? "").replace(/\/+$/, "");
  const clientId = process.env.OPSPILOT_WEB_OIDC_CLIENT_ID ?? "";
  const clientSecret = process.env.OPSPILOT_WEB_OIDC_CLIENT_SECRET ?? "";
  let url: URL;
  try { url = new URL(issuer); } catch {
    throw new AuthError(503, "oidc_not_configured", "OIDC sign-in is not configured (OPSPILOT_WEB_OIDC_ISSUER)");
  }
  if (!(url.protocol === "https:" || (url.protocol === "http:" && LOOPBACK.has(url.hostname)))) {
    throw new AuthError(503, "oidc_not_configured", "OPSPILOT_WEB_OIDC_ISSUER must use https (http only on loopback)");
  }
  if (!clientId || clientSecret.length < 16) {
    throw new AuthError(503, "oidc_not_configured", "OIDC client is not configured (OPSPILOT_WEB_OIDC_CLIENT_ID / _SECRET)");
  }
  return { issuer, clientId, clientSecret };
}

let cached: { issuer: string; at: number; d: Discovery } | null = null;

async function discovery(cfg: OidcConfig): Promise<Discovery> {
  if (cached && cached.issuer === cfg.issuer && Date.now() - cached.at < 600_000) return cached.d;
  let meta: Record<string, unknown>;
  try {
    const res = await fetch(`${cfg.issuer}/.well-known/openid-configuration`, { cache: "no-store", redirect: "error" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    meta = await res.json();
  } catch {
    throw new AuthError(502, "oidc_unavailable", "the identity provider is unreachable");
  }
  if (String(meta.issuer ?? "").replace(/\/+$/, "") !== cfg.issuer) {
    throw new AuthError(502, "oidc_misconfigured", "the identity provider reports a different issuer");
  }
  const sameHost = (u: unknown) => {
    try { const x = new URL(String(u)); const i = new URL(cfg.issuer); return x.protocol === i.protocol && x.host === i.host; }
    catch { return false; }
  };
  if (!sameHost(meta.authorization_endpoint) || !sameHost(meta.token_endpoint)) {
    throw new AuthError(502, "oidc_misconfigured", "the identity provider's endpoints are not on the issuer's host");
  }
  const d: Discovery = {
    authorization_endpoint: String(meta.authorization_endpoint),
    token_endpoint: String(meta.token_endpoint),
    end_session_endpoint: sameHost(meta.end_session_endpoint) ? String(meta.end_session_endpoint) : undefined,
  };
  cached = { issuer: cfg.issuer, at: Date.now(), d };
  return d;
}

const b64 = (b: Buffer) => b.toString("base64url");

/** The browser-facing origin (OPSPILOT_WEB_ORIGIN when set), for redirect URIs. */
export function publicOrigin(req: Request): string {
  const configured = process.env.OPSPILOT_WEB_ORIGIN;
  if (configured) return configured.replace(/\/+$/, "");
  const url = new URL(req.url);
  const host = req.headers.get("host");
  const proto = (req.headers.get("x-forwarded-proto") ?? url.protocol.replace(":", "")).split(",")[0].trim();
  return host ? `${proto}://${host}` : url.origin;
}

export function safeReturnTo(value: string | null): string {
  return value && value.startsWith("/") && !value.startsWith("//") && !value.includes("\\") ? value.slice(0, 512) : "/";
}

export async function beginLogin(req: Request): Promise<{ location: string; flowCookie: string }> {
  const cfg = oidcConfig();
  const d = await discovery(cfg);
  const verifier = b64(randomBytes(32));
  const flow: Flow = {
    state: b64(randomBytes(24)),
    verifier,
    returnTo: safeReturnTo(new URL(req.url).searchParams.get("returnTo")),
    exp: Math.floor(Date.now() / 1000) + FLOW_TTL_S,
  };
  const url = new URL(d.authorization_endpoint);
  url.search = new URLSearchParams({
    response_type: "code",
    client_id: cfg.clientId,
    redirect_uri: `${publicOrigin(req)}/api/auth/oidc/callback`,
    scope: "openid profile",
    state: flow.state,
    code_challenge: b64(createHash("sha256").update(verifier).digest()),
    code_challenge_method: "S256",
  }).toString();
  return { location: url.toString(), flowCookie: seal("flow", flow) };
}

async function tokenRequest(cfg: OidcConfig, d: Discovery, params: Record<string, string>): Promise<Tokens> {
  let res: Response;
  try {
    res = await fetch(d.token_endpoint, {
      method: "POST",
      headers: {
        "content-type": "application/x-www-form-urlencoded",
        authorization: `Basic ${Buffer.from(`${encodeURIComponent(cfg.clientId)}:${encodeURIComponent(cfg.clientSecret)}`).toString("base64")}`,
      },
      body: new URLSearchParams(params).toString(),
      cache: "no-store",
      redirect: "error",
    });
  } catch {
    throw new AuthError(502, "oidc_unavailable", "the identity provider is unreachable");
  }
  const body = (await res.json().catch(() => ({}))) as Partial<Tokens> & { error?: string };
  if (!res.ok || typeof body.access_token !== "string") {
    throw new AuthError(401, "oidc_token_refused", `the identity provider refused the request (${body.error ?? res.status})`);
  }
  return body as Tokens;
}

/** Ask the API who this token belongs to: the API verifies it and maps roles (the BFF never decodes tokens). */
async function whoami(accessToken: string): Promise<{ username: string; subject: string; roles: Role[] }> {
  let res: Response;
  try {
    res = await fetch(`${API}/api/v1/auth/me`, { headers: { authorization: `Bearer ${accessToken}` }, cache: "no-store" });
  } catch {
    throw new AuthError(502, "api_unreachable", "OpsPilot API unreachable");
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (res.status === 403) throw new AuthError(403, "no_role", "your account has no OpsPilot role; ask an administrator");
  if (!res.ok || body.auth_mode !== "oidc") {
    throw new AuthError(503, "api_not_oidc", "the OpsPilot API is not in OIDC mode (AUTH_MODE=oidc)");
  }
  const roles = (Array.isArray(body.roles) ? body.roles : []).filter((r): r is Role => ROLES.includes(r as Role));
  return { username: String(body.username ?? ""), subject: String(body.subject ?? ""), roles };
}

const expiry = (t: Tokens) => Math.floor(Date.now() / 1000) + Math.max(30, Math.min(t.expires_in ?? 300, 3600));

export async function finishLogin(req: Request, flowValue: string | undefined): Promise<{ cookie: string; returnTo: string }> {
  const flow = unseal<Flow>("flow", flowValue);
  const params = new URL(req.url).searchParams;
  if (!flow || flow.exp <= Math.floor(Date.now() / 1000)) {
    throw new AuthError(401, "oidc_flow_expired", "the sign-in attempt expired; start again");
  }
  if (params.get("error")) throw new AuthError(401, "oidc_denied", "sign-in was cancelled or refused by the identity provider");
  const state = params.get("state") ?? "";
  const code = params.get("code") ?? "";
  if (!code || state.length !== flow.state.length || state !== flow.state) {
    throw new AuthError(401, "oidc_state_mismatch", "sign-in response does not match this browser's request");
  }
  const cfg = oidcConfig();
  const d = await discovery(cfg);
  const tokens = await tokenRequest(cfg, d, {
    grant_type: "authorization_code",
    code,
    redirect_uri: `${publicOrigin(req)}/api/auth/oidc/callback`,
    code_verifier: flow.verifier,
  });
  const who = await whoami(tokens.access_token);
  const { value } = issueOidcSession({
    sub: who.username, subject: who.subject, roles: who.roles,
    at: tokens.access_token, rt: tokens.refresh_token, atExp: expiry(tokens),
  });
  return { cookie: value, returnTo: flow.returnTo };
}

/** Refresh the access token when it is about to expire. Returns the new cookie value, or null when still fresh. */
export async function refreshIfNeeded(session: Session): Promise<string | null> {
  if (session.mode !== "oidc" || (session.atExp ?? 0) - Math.floor(Date.now() / 1000) > REFRESH_MARGIN_S) return null;
  if (!session.rt) throw new AuthError(401, "session_expired", "your sign-in expired; sign in again");
  const cfg = oidcConfig();
  const d = await discovery(cfg);
  const tokens = await tokenRequest(cfg, d, { grant_type: "refresh_token", refresh_token: session.rt });
  const who = await whoami(tokens.access_token);  // roles may have changed at the provider
  session.at = tokens.access_token;
  session.rt = tokens.refresh_token ?? session.rt;
  session.atExp = expiry(tokens);
  session.roles = who.roles;
  session.role = highestRole(who.roles);
  return resealOidcSession(session);
}

export async function logoutUrl(req: Request): Promise<string | null> {
  try {
    const cfg = oidcConfig();
    const d = await discovery(cfg);
    if (!d.end_session_endpoint) return null;
    const url = new URL(d.end_session_endpoint);
    url.search = new URLSearchParams({ client_id: cfg.clientId, post_logout_redirect_uri: `${publicOrigin(req)}/login` }).toString();
    return url.toString();
  } catch {
    return null;
  }
}
