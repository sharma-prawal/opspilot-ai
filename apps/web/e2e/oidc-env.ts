// v0.17: settings and test users of the local test Keycloak, read from the files `make oidc-up` writes under var/oidc/
// (0600, git-ignored, regenerated on every run). Values are never logged.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

const DIR = resolve(__dirname, "../../../var/oidc");

function parse(file: string): Record<string, string> {
  let text: string;
  try { text = readFileSync(resolve(DIR, file), "utf8"); } catch {
    throw new Error(`E2E_OIDC=1 needs the local test Keycloak: run make oidc-up (missing var/oidc/${file})`);
  }
  const out: Record<string, string> = {};
  for (const line of text.split("\n")) {
    const m = /^([A-Z][A-Z0-9_]*)=(.*)$/.exec(line.trim());
    if (m) out[m[1]] = m[2];
  }
  return out;
}

/** The web server's OIDC settings (only the OPSPILOT_WEB_* lines). */
export function oidcWebSettings(): Record<string, string> {
  return Object.fromEntries(Object.entries(parse("oidc.env")).filter(([k]) => k.startsWith("OPSPILOT_WEB_")));
}

export type TestUser = "alice" | "bob" | "carol";

export function oidcPassword(user: TestUser): string {
  const pw = parse("users.env")[`OIDC_USER_${user.toUpperCase()}_PASSWORD`];
  if (!pw) throw new Error(`no password for ${user} in var/oidc/users.env (re-run make oidc-up)`);
  return pw;
}
