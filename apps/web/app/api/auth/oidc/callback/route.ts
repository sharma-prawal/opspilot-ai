// v0.17 OIDC sign-in, step 2: check state, exchange the code (PKCE), ask the API who the user is, set the session.
import { AuthError, SESSION_COOKIE, authMode, cookieAttributes, cookieValue } from "@/lib/server/auth";
import { FLOW_COOKIE, finishLogin, publicOrigin } from "@/lib/server/oidc";

export async function GET(req: Request): Promise<Response> {
  const origin = publicOrigin(req);
  const clearFlow = `${FLOW_COOKIE}=; ${cookieAttributes(req, 0).replace("Path=/;", "Path=/api/auth/oidc;").replace("SameSite=Strict", "SameSite=Lax")}`;
  if (authMode() !== "oidc") return Response.redirect(`${origin}/login`, 302);
  try {
    const { cookie, returnTo } = await finishLogin(req, cookieValue(req, FLOW_COOKIE));
    const headers = new Headers({ location: `${origin}${returnTo}`, "cache-control": "no-store" });
    headers.append("set-cookie", `${SESSION_COOKIE}=${cookie}; ${cookieAttributes(req)}`);
    headers.append("set-cookie", clearFlow);
    return new Response(null, { status: 302, headers });
  } catch (e) {
    if (!(e instanceof AuthError)) throw e;
    const headers = new Headers({ location: `${origin}/login?error=${encodeURIComponent(e.klass)}`, "cache-control": "no-store" });
    headers.append("set-cookie", clearFlow);
    return new Response(null, { status: 302, headers });
  }
}
