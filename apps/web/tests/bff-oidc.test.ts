// v0.17 OIDC sign-in in the BFF (D189-D191): PKCE + state, encrypted session cookie, token forwarding and refresh,
// the approver rule, and that tokens never reach the browser. The identity provider and the API are mocked fetches.
import { createHash } from "node:crypto";
import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GET as callback } from "@/app/api/auth/oidc/callback/route";
import { GET as login } from "@/app/api/auth/oidc/login/route";
import { GET as proxyGet, POST as proxyPost } from "@/app/api/ops/[...path]/route";
import { GET as sessionGet, POST as sessionPost } from "@/app/api/session/route";
import { issueOidcSession, issueSession, readSession, seal, unseal } from "@/lib/server/auth";

const ORIGIN = "http://127.0.0.1:3000";
const ISSUER = "http://127.0.0.1:8180/realms/opspilot";
const OP_TOKEN = "SENTINEL-BACKEND-OPERATOR-TOKEN-0123456789";
const ID = "0b9c3f8e-6a1d-4c2e-9f3a-2d4b5c6e7f80";

type Call = { url: string; init?: RequestInit };
let calls: Call[] = [];
let me: Record<string, unknown> = {};
let tokenStatus = 200;
let meStatus = 200;
let issued = 0;

beforeEach(() => {
  process.env.OPSPILOT_WEB_AUTH_MODE = "oidc";
  process.env.OPSPILOT_WEB_SESSION_SECRET = "s".repeat(48);
  process.env.OPSPILOT_WEB_OIDC_ISSUER = ISSUER;
  process.env.OPSPILOT_WEB_OIDC_CLIENT_ID = "opspilot-web";
  process.env.OPSPILOT_WEB_OIDC_CLIENT_SECRET = "client-secret-0123456789abcdef";
  process.env.OPSPILOT_WEB_ORIGIN = ORIGIN;
  process.env.OPERATOR_TOKEN = OP_TOKEN;
  calls = [];
  issued = 0;
  tokenStatus = 200;
  meStatus = 200;
  me = { auth_mode: "oidc", authenticated: true, username: "bob", subject: "u-bob", roles: ["viewer", "approver"] };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    if (url.endsWith("/.well-known/openid-configuration")) {
      return Response.json({
        issuer: ISSUER,
        authorization_endpoint: `${ISSUER}/protocol/openid-connect/auth`,
        token_endpoint: `${ISSUER}/protocol/openid-connect/token`,
        end_session_endpoint: `${ISSUER}/protocol/openid-connect/logout`,
      });
    }
    if (url.endsWith("/protocol/openid-connect/token")) {
      if (tokenStatus !== 200) return Response.json({ error: "invalid_grant" }, { status: tokenStatus });
      issued += 1;
      return Response.json({ access_token: `AT-SECRET-${issued}`, refresh_token: `RT-SECRET-${issued}`, expires_in: 300 });
    }
    if (url.endsWith("/api/v1/auth/me")) return Response.json(me, { status: meStatus });
    return Response.json([]);
  }));
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete process.env.OPSPILOT_WEB_AUTH_MODE;
});

const ctx = (path: string) => ({ params: Promise.resolve({ path: path.split("/") }) }) as never;
const setCookies = (res: Response) => res.headers.getSetCookie();
const cookieOf = (res: Response, name: string) =>
  setCookies(res).find((c) => c.startsWith(`${name}=`))?.split(";")[0].slice(name.length + 1);

async function signIn(): Promise<string> {
  const start = await login(new NextRequest(`${ORIGIN}/api/auth/oidc/login?returnTo=/approvals`));
  const auth = new URL(start.headers.get("location")!);
  const flow = cookieOf(start, "opspilot_oidc")!;
  const back = await callback(new NextRequest(
    `${ORIGIN}/api/auth/oidc/callback?code=abc&state=${auth.searchParams.get("state")}`,
    { headers: { cookie: `opspilot_oidc=${flow}` } },
  ));
  expect(back.headers.get("location")).toBe(`${ORIGIN}/approvals`);
  return cookieOf(back, "opspilot_session")!;
}

function opsReq(path: string, cookie: string, csrf: string, method = "POST") {
  return new NextRequest(`${ORIGIN}/api/ops/${path}`, {
    method,
    body: method === "POST" ? JSON.stringify({ decision: "approve", params_hash: "h", decided_by: "mallory" }) : undefined,
    headers: {
      origin: ORIGIN, host: "127.0.0.1:3000", "content-type": "application/json", "sec-fetch-site": "same-origin",
      cookie: `opspilot_session=${cookie}`, "x-opspilot-csrf": csrf,
    },
  });
}

describe("BFF OIDC sign-in", () => {
  it("starts an authorization code flow with PKCE and a sealed, Lax, path-scoped state cookie", async () => {
    const res = await login(new NextRequest(`${ORIGIN}/api/auth/oidc/login?returnTo=//evil.example`));
    expect(res.status).toBe(302);
    const loc = new URL(res.headers.get("location")!);
    expect(loc.origin + loc.pathname).toBe(`${ISSUER}/protocol/openid-connect/auth`);
    expect(loc.searchParams.get("code_challenge_method")).toBe("S256");
    expect(loc.searchParams.get("redirect_uri")).toBe(`${ORIGIN}/api/auth/oidc/callback`);
    expect(loc.searchParams.get("client_id")).toBe("opspilot-web");
    expect(loc.toString()).not.toContain("client-secret");
    const [cookie] = setCookies(res);
    expect(cookie).toMatch(/^opspilot_oidc=v2\./);
    expect(cookie).toContain("Path=/api/auth/oidc;");
    expect(cookie).toContain("SameSite=Lax");
    expect(cookie).toContain("HttpOnly");
    const flow = unseal<{ verifier: string; returnTo: string; state: string }>("flow", cookie.split(";")[0].slice(14))!;
    expect(flow.returnTo).toBe("/"); // open redirect refused
    expect(flow.state).toBe(loc.searchParams.get("state"));
    expect(createHash("sha256").update(flow.verifier).digest("base64url")).toBe(loc.searchParams.get("code_challenge"));
  });

  it("exchanges the code with the verifier, asks the API for roles, and sets an encrypted session", async () => {
    const cookie = await signIn();
    const exchange = calls.find((c) => c.url.endsWith("/token"))!;
    const body = new URLSearchParams(String(exchange.init?.body));
    expect(body.get("grant_type")).toBe("authorization_code");
    expect(body.get("code_verifier")).toBeTruthy();
    expect((exchange.init?.headers as Record<string, string>).authorization).toMatch(/^Basic /);
    const whoami = calls.find((c) => c.url.endsWith("/api/v1/auth/me"))!;
    expect((whoami.init?.headers as Record<string, string>).authorization).toBe("Bearer AT-SECRET-1");

    expect(cookie).toMatch(/^v2\./);
    expect(Buffer.from(cookie.slice(3), "base64url").toString("latin1")).not.toContain("AT-SECRET");
    const s = readSession(cookie)!;
    expect(s).toMatchObject({ sub: "bob", subject: "u-bob", roles: ["viewer", "approver"], mode: "oidc", at: "AT-SECRET-1" });

    // The browser sees roles and the CSRF token, never tokens.
    const info = await sessionGet(new NextRequest(`${ORIGIN}/api/session`, { headers: { cookie: `opspilot_session=${cookie}` } }));
    const text = await info.text();
    expect(JSON.parse(text)).toMatchObject({ authenticated: true, sub: "bob", mode: "oidc", roles: ["viewer", "approver"] });
    expect(text).not.toMatch(/SECRET/);
  });

  it("refuses a mismatched state, a missing flow cookie, and a user without OpsPilot roles", async () => {
    const start = await login(new NextRequest(`${ORIGIN}/api/auth/oidc/login`));
    const flow = cookieOf(start, "opspilot_oidc")!;
    const bad = await callback(new NextRequest(`${ORIGIN}/api/auth/oidc/callback?code=abc&state=forged`,
      { headers: { cookie: `opspilot_oidc=${flow}` } }));
    expect(bad.headers.get("location")).toBe(`${ORIGIN}/login?error=oidc_state_mismatch`);
    expect(cookieOf(bad, "opspilot_session")).toBeUndefined();

    const none = await callback(new NextRequest(`${ORIGIN}/api/auth/oidc/callback?code=abc&state=x`));
    expect(none.headers.get("location")).toBe(`${ORIGIN}/login?error=oidc_flow_expired`);

    meStatus = 403;
    me = { error: { class: "forbidden", message: "no role" } };
    const state = new URL(start.headers.get("location")!).searchParams.get("state");
    const noRole = await callback(new NextRequest(`${ORIGIN}/api/auth/oidc/callback?code=abc&state=${state}`,
      { headers: { cookie: `opspilot_oidc=${flow}` } }));
    expect(noRole.headers.get("location")).toBe(`${ORIGIN}/login?error=no_role`);
    expect(cookieOf(noRole, "opspilot_session")).toBeUndefined();
  });

  it("disables passphrase sign-in and ignores passphrase cookies", async () => {
    process.env.OPSPILOT_WEB_OPERATOR_PASSPHRASE = "correct horse battery";
    const res = await sessionPost(new NextRequest(`${ORIGIN}/api/session`, {
      method: "POST", body: JSON.stringify({ name: "x", passphrase: "correct horse battery" }),
      headers: { origin: ORIGIN, host: "127.0.0.1:3000", "content-type": "application/json" },
    }));
    expect(res.status).toBe(403);
    process.env.OPSPILOT_WEB_AUTH_MODE = "passphrase";
    const { value } = issueSession("alice", "operator");
    process.env.OPSPILOT_WEB_AUTH_MODE = "oidc";
    expect(readSession(value)).toBeNull();
    expect(readSession(seal("flow", { mode: "oidc", roles: ["operator"], exp: 2e9 }))).toBeNull(); // wrong purpose key
  });
});

describe("BFF OIDC proxy", () => {
  it("forwards the user's access token (never the operator token) and requires the approver role to decide", async () => {
    const path = `api/v1/approvals/${ID}/decision`;
    const viewer = issueOidcSession({ sub: "carol", subject: "u-carol", roles: ["viewer", "operator"], at: "AT-carol", atExp: 2e9 });
    expect((await proxyPost(opsReq(path, viewer.value, viewer.session.csrf), ctx(path))).status).toBe(403);
    expect(calls).toHaveLength(0);

    const bob = issueOidcSession({ sub: "bob", subject: "u-bob", roles: ["viewer", "approver"], at: "AT-bob", atExp: 2e9 });
    expect((await proxyPost(opsReq(path, bob.value, bob.session.csrf), ctx(path))).status).toBe(200);
    expect((await proxyGet(opsReq("api/v1/incidents", bob.value, bob.session.csrf, "GET"), ctx("api/v1/incidents"))).status).toBe(200);
    const auths = calls.map((c) => (c.init?.headers as Record<string, string>).authorization);
    expect(auths).toEqual(["Bearer AT-bob", "Bearer AT-bob"]);
    expect(JSON.stringify(calls)).not.toContain(OP_TOKEN);
    expect(JSON.parse(String(calls[0].init?.body)).decided_by).toBe("bob"); // identity from the session, not the body
  });

  it("refreshes an access token that is about to expire and re-seals the cookie", async () => {
    const s = issueOidcSession({ sub: "bob", subject: "u-bob", roles: ["viewer"], at: "AT-old", rt: "RT-old", atExp: Math.floor(Date.now() / 1000) + 5 });
    const res = await proxyGet(opsReq("api/v1/incidents", s.value, s.session.csrf, "GET"), ctx("api/v1/incidents"));
    expect(res.status).toBe(200);
    const refresh = calls.find((c) => c.url.endsWith("/token"))!;
    expect(new URLSearchParams(String(refresh.init?.body)).get("refresh_token")).toBe("RT-old");
    const upstream = calls.find((c) => c.url.endsWith("/api/v1/incidents"))!;
    expect((upstream.init?.headers as Record<string, string>).authorization).toBe("Bearer AT-SECRET-1");
    const renewed = readSession(cookieOf(res, "opspilot_session"))!;
    expect(renewed).toMatchObject({ at: "AT-SECRET-1", rt: "RT-SECRET-1", csrf: s.session.csrf, exp: s.session.exp, roles: ["viewer", "approver"] });

    tokenStatus = 400;
    const stale = issueOidcSession({ sub: "bob", subject: "u-bob", roles: ["viewer"], at: "AT-old", rt: "RT-old", atExp: 1 });
    expect((await proxyGet(opsReq("api/v1/incidents", stale.value, stale.session.csrf, "GET"), ctx("api/v1/incidents"))).status).toBe(401);
  });
});
