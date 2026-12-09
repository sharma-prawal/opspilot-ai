// v0.17 OIDC sign-in, step 1: redirect to the identity provider (authorization code + PKCE). See lib/server/oidc.ts.
import { AuthError, authMode, cookieAttributes } from "@/lib/server/auth";
import { FLOW_COOKIE, beginLogin } from "@/lib/server/oidc";

export async function GET(req: Request): Promise<Response> {
  if (authMode() !== "oidc") return Response.redirect(new URL("/login", req.url), 302);
  try {
    const { location, flowCookie } = await beginLogin(req);
    // Lax (not Strict): the provider's redirect back to the callback is a cross-site navigation.
    const attrs = cookieAttributes(req, 600).replace("Path=/;", "Path=/api/auth/oidc;").replace("SameSite=Strict", "SameSite=Lax");
    return new Response(null, { status: 302, headers: { location, "set-cookie": `${FLOW_COOKIE}=${flowCookie}; ${attrs}`, "cache-control": "no-store" } });
  } catch (e) {
    if (e instanceof AuthError) return Response.redirect(new URL(`/login?error=${encodeURIComponent(e.klass)}`, req.url), 302);
    throw e;
  }
}
