// Session roles shown to the browser (v0.17). Kept apart from lib/api.ts so components can check roles without the
// API client (and tests that mock the client keep working).
export type SessionRole = "viewer" | "operator" | "approver";
export interface SessionInfo {
  authenticated: boolean; sub?: string; role?: SessionRole; roles?: SessionRole[]; csrf?: string;
  mode?: "passphrase" | "oidc"; // OIDC sessions need the approver role to decide
}

/** Whether the signed-in user holds a role (passphrase operators hold all three). */
export function hasRole(s: SessionInfo | undefined, role: SessionRole): boolean {
  return !!s?.roles?.includes(role) || (!s?.roles && s?.role === "operator");
}
