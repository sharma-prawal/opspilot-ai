import { expect, test, type Browser, type Page } from "@playwright/test";
import { oidcSignIn } from "./auth";
import { E2E_WEB_URL, assertIsolated } from "./isolation";
import type { TestUser } from "./oidc-env";

// v0.17 (D189-D191): single sign-on through the local test Keycloak and per-user approvals. Run with
//   make oidc-up && E2E_OIDC=1 pnpm exec playwright test oidc.spec.ts
// carol is a viewer; alice is an operator and approver; bob is an approver.
test.skip(!process.env.E2E_OIDC, "needs E2E_OIDC=1 and the local test Keycloak (make oidc-up)");

const nav = { noWaitAfter: true } as const;

async function as(browser: Browser, user: TestUser): Promise<Page> {
  const page = await (await browser.newContext({ baseURL: E2E_WEB_URL })).newPage();
  await oidcSignIn(page, user);
  return page;
}

test("viewer reads only, and the operator who started an investigation cannot approve its action", async ({ browser }) => {
  // carol: a viewer. Sees her roles, never a token, and cannot create incidents.
  const carol = await as(browser, "carol");
  assertIsolated(await (await carol.request.get("/api/ops/api/v1/system/identity")).json(), "carol's session");
  const session = await (await carol.request.get("/api/session")).json();
  expect(session).toMatchObject({ authenticated: true, sub: "carol", mode: "oidc", roles: ["viewer"] });
  expect(JSON.stringify(session)).not.toMatch(/eyJ/); // no JWT reaches the browser
  const [cookie] = (await carol.context().cookies()).filter((c) => c.name === "opspilot_session");
  expect(cookie.httpOnly).toBe(true);
  expect(cookie.value.length).toBeLessThan(4000);
  await expect(carol.getByText("carol · viewer")).toBeVisible();
  const refused = await carol.request.post("/api/ops/api/v1/incidents/simulate", {
    data: { scenario: "INC-001" }, headers: { origin: E2E_WEB_URL, "x-opspilot-csrf": session.csrf },
  });
  expect(refused.status()).toBe(403);

  // alice: operator and approver. Starts the investigation, then is refused as its approver (separation of duties).
  const alice = await as(browser, "alice");
  await expect(alice.getByText("alice · approver, operator, viewer")).toBeVisible();
  await alice.goto("/incidents");
  await alice.getByLabel("Scenario").filter({ visible: true }).selectOption("INC-001");
  await alice.getByRole("button", { name: "Simulate", exact: true }).click(nav);
  await alice.waitForURL(/\/incidents\/[0-9a-f-]{36}$/);
  await alice.getByRole("button", { name: "Start investigation" }).first().click(nav);
  await alice.waitForURL(/\/investigations\/[0-9a-f-]{36}$/);
  const investigation = alice.url();
  const aliceApprove = alice.getByRole("button", { name: /Approve & execute in sandbox/ });
  await expect(aliceApprove).toBeVisible({ timeout: 180_000 });
  await expect(alice.getByText("rollback_deployment").first()).toBeVisible();
  await aliceApprove.click();
  await expect(alice.getByText(/separation of duties/)).toBeVisible();

  // carol sees the pending action but cannot decide it.
  await carol.goto(investigation);
  await expect(carol.getByText("Approver role required.")).toBeVisible();
  await expect(carol.getByRole("button", { name: /Approve & execute in sandbox/ })).toBeDisabled();

  // bob: another approver. His approval executes the rollback in the sandbox.
  const bob = await as(browser, "bob");
  await bob.goto(investigation);
  await expect(bob.getByText("Deciding as")).toContainText("bob");
  await bob.getByLabel("Comment (optional)").fill("approved by bob (Playwright, OIDC)");
  await bob.getByRole("button", { name: /Approve & execute in sandbox/ }).click();
  await expect(bob.getByRole("heading", { name: "RCA Postmortem Report" })).toBeVisible({ timeout: 120_000 });
  const id = investigation.split("/").pop();
  const run = await (await bob.request.get(`/api/ops/api/v1/investigations/${id}`)).json();
  expect(run.status).toBe("completed");
  const [action] = await (await bob.request.get(`/api/ops/api/v1/investigations/${id}/actions`)).json();
  expect(action).toMatchObject({ status: "succeeded", decided_by: "bob" });
  await bob.screenshot({ path: "test-results/oidc-approved-by-bob.png", fullPage: true });

  // Sign-out ends the OpsPilot session and the identity provider's session.
  await carol.getByRole("button", { name: "Sign out" }).click();
  await carol.waitForURL(/\/realms\/opspilot\/protocol\/openid-connect\/logout/);
  await carol.locator("#kc-logout").click();
  await carol.waitForURL(`${E2E_WEB_URL}/login`);
  expect((await carol.request.get("/api/session")).status()).toBe(401);
});
