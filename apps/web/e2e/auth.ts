import { expect, type Page } from "@playwright/test";
import { E2E_WEB_URL } from "./isolation";
import { oidcPassword, type TestUser } from "./oidc-env";

/** Sign in through the real login form using the operator passphrase from the environment (.env). */
export async function signIn(page: Page, name = "e2e-operator"): Promise<void> {
  const passphrase = process.env.OPSPILOT_WEB_OPERATOR_PASSPHRASE;
  if (!passphrase) throw new Error("OPSPILOT_WEB_OPERATOR_PASSPHRASE not set (run via `make e2e`, which loads .env)");
  await page.goto("/login");
  await page.getByLabel("Name").fill(name);
  await page.getByLabel("Passphrase").fill(passphrase);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL((u) => !u.pathname.startsWith("/login"));
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
}

/** v0.17: sign in through single sign-on on the local test Keycloak (E2E_OIDC=1, make oidc-up). */
export async function oidcSignIn(page: Page, user: TestUser): Promise<void> {
  await page.goto("/login");
  await page.getByRole("link", { name: "Sign in with single sign-on" }).click();
  await page.waitForURL(/\/realms\/opspilot\//);
  await page.locator("#username").fill(user);
  await page.locator("#password").fill(oidcPassword(user));
  await page.locator("#kc-login").click();
  await page.waitForURL((u) => u.origin === E2E_WEB_URL && !u.pathname.startsWith("/login") && !u.pathname.startsWith("/api/"));
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
}
