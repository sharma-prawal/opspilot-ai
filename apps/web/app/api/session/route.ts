// Sign-in for the BFF. POST {name, passphrase} -> session cookie (passphrase mode only); GET -> session info incl. the
// CSRF token and the sign-in mode (the cookie itself is HttpOnly; tokens are never returned); DELETE -> sign out (OIDC:
// also returns the identity provider's end-session URL). OIDC sign-in itself is /api/auth/oidc/login (v0.17).
import {
  AuthError, SESSION_COOKIE, assertCsrf, assertSafeMutation, assertSameOrigin, authMode, checkPassphrase, cookieAttributes,
  cookieValue, errorResponse, issueSession, publicSession, readSession, throttle, throttled,
} from "@/lib/server/auth";
import { logoutUrl } from "@/lib/server/oidc";

const NAME = /^[\w.@ -]{1,64}$/;

export async function POST(req: Request): Promise<Response> {
  try {
    assertSafeMutation(req, null); // no session yet: origin + content-type checks only
    if (authMode() === "oidc") throw new AuthError(403, "oidc_mode", "passphrase sign-in is disabled; use single sign-on");
    const key = req.headers.get("x-forwarded-for") ?? "local";
    if (throttled(key)) throw new AuthError(429, "throttled", "too many failed sign-in attempts; retry later");
    let body: { name?: unknown; passphrase?: unknown };
    try { body = await req.json(); } catch { throw new AuthError(415, "unsupported_media_type", "invalid JSON body"); }
    const name = typeof body.name === "string" ? body.name.trim() : "";
    const passphrase = typeof body.passphrase === "string" ? body.passphrase : "";
    if (!NAME.test(name)) throw new AuthError(401, "invalid_credentials", "name is required");
    const role = checkPassphrase(passphrase);
    throttle(key, role === null);
    if (!role) throw new AuthError(401, "invalid_credentials", "invalid passphrase");
    const { value, session } = issueSession(name, role);
    return Response.json(publicSession(session),
      { headers: { "set-cookie": `${SESSION_COOKIE}=${value}; ${cookieAttributes(req)}` } });
  } catch (e) {
    if (e instanceof AuthError) return errorResponse(e);
    throw e;
  }
}

export async function GET(req: Request): Promise<Response> {
  try {
    const s = readSession(cookieValue(req));
    if (!s) return Response.json({ authenticated: false, mode: authMode() }, { status: 401 });
    return Response.json(publicSession(s));
  } catch (e) {
    if (e instanceof AuthError) return errorResponse(e);
    throw e;
  }
}

export async function DELETE(req: Request): Promise<Response> {
  try {
    const s = readSession(cookieValue(req));
    if (s) {
      assertSameOrigin(req);
      assertCsrf(req, s);
    }
    const logout = s?.mode === "oidc" ? await logoutUrl(req) : null;
    return Response.json({ authenticated: false, ...(logout ? { logout_url: logout } : {}) },
      { headers: { "set-cookie": `${SESSION_COOKIE}=; ${cookieAttributes(req, 0)}` } });
  } catch (e) {
    if (e instanceof AuthError) return errorResponse(e);
    throw e;
  }
}
