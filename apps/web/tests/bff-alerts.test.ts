// v0.16: the alert inbox is readable by any signed-in role and an operator may dismiss an alert. The Alertmanager
// webhook is never proxied: Alertmanager calls the API with its own token, and a browser must not be able to post alerts.
import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GET, POST } from "@/app/api/ops/[...path]/route";
import { issueSession } from "@/lib/server/auth";

const ORIGIN = "http://127.0.0.1:3000";
const TOKEN = "SENTINEL-BACKEND-OPERATOR-TOKEN-0123456789";
const ID = "0b9c3f8e-6a1d-4c2e-9f3a-2d4b5c6e7f80";
let upstream: { url: string; auth: string | undefined }[] = [];

beforeEach(() => {
  process.env.OPSPILOT_WEB_SESSION_SECRET = "s".repeat(48);
  process.env.OPSPILOT_WEB_OPERATOR_PASSPHRASE = "correct horse battery";
  process.env.OPERATOR_TOKEN = TOKEN;
  upstream = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    upstream.push({ url, auth: (init?.headers as Record<string, string> | undefined)?.authorization });
    return new Response("[]", { status: 200, headers: { "content-type": "application/json" } });
  }));
});
afterEach(() => vi.unstubAllGlobals());

const ctx = (path: string) => ({ params: Promise.resolve({ path: path.split("/") }) }) as never;

function req(path: string, role: "viewer" | "operator", method = "POST") {
  const { value, session } = issueSession("alice", role);
  return new NextRequest(`${ORIGIN}/api/ops/${path}`, {
    method,
    body: method === "POST" ? "{}" : undefined,
    headers: {
      origin: ORIGIN, host: "127.0.0.1:3000", "content-type": "application/json", "sec-fetch-site": "same-origin",
      cookie: `opspilot_session=${value}`, "x-opspilot-csrf": session.csrf,
    },
  });
}

describe("BFF alert routes", () => {
  it("let any signed-in role read the inbox and intake status, without the backend token", async () => {
    for (const path of ["api/v1/alerts", "api/v1/alerts/status", `api/v1/alerts/${ID}`]) {
      expect((await GET(req(path, "viewer", "GET"), ctx(path))).status, path).toBe(200);
    }
    expect(upstream.map((u) => u.auth)).toEqual([undefined, undefined, undefined]);
  });

  it("let only an operator dismiss an alert", async () => {
    const path = `api/v1/alerts/${ID}/dismiss`;
    expect((await POST(req(path, "viewer"), ctx(path))).status).toBe(403);
    expect(upstream).toHaveLength(0);
    expect((await POST(req(path, "operator"), ctx(path))).status).toBe(200);
    expect(upstream[0].auth).toBe(`Bearer ${TOKEN}`);
  });

  it("never proxy the Alertmanager webhook or other alert paths", async () => {
    const alert = `api/v1/alerts/${ID}`;
    expect((await POST(req(alert, "operator"), ctx(alert))).status).toBe(404);
    for (const path of ["api/v1/alerts/alertmanager", "api/v1/alerts/status/x", `api/v1/alerts/${ID}/x`, "api/v1/alerts/../system"]) {
      expect((await POST(req(path, "operator"), ctx(path))).status, path).toBe(404);
      expect((await GET(req(path, "operator", "GET"), ctx(path))).status, path).toBe(404);
    }
    expect(upstream).toHaveLength(0);
  });
});
