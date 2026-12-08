import { readFileSync, writeFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { signIn } from "./auth";
import { assertIsolated } from "./isolation";

// v0.13 change-history journeys. With E2E_CHANGES=1 the E2E API reads the synthetic GitHub / Argo CD fixture on
// loopback (scripts/change_history_fixture.py; synthetic tokens, fictional acme-shop repositories), and with
// E2E_CLOUDWATCH=1 too the CloudWatch fixture story gets its deployments: connection tests → preview of telemetry and
// change records → read-only investigation by the real local model → report with change-history coverage → deletion.
// Without E2E_CHANGES both connectors must show as not configured. No GitHub or Argo CD endpoint is contacted.
const nav = { noWaitAfter: true } as const;
const TOKENS = ["github_pat_fixture_readonly", "ghp_fixture_classic_token", "argocd-fixture-readonly"];

async function connectors(page: import("@playwright/test").Page) {
  return (await (await page.request.get("/api/ops/api/v1/connectors")).json()).connectors as
    { id: string; configured: boolean; fixture?: boolean }[];
}

function card(page: import("@playwright/test").Page, name: string) {
  return page.locator("div.rounded-xl").filter({ has: page.getByRole("checkbox", { name: `Use ${name}` }) });
}

test("GitHub and Argo CD are listed as implemented and explain how to configure them when they are not", async ({ page }) => {
  await signIn(page);
  const list = await connectors(page);
  const gh = list.find((c) => c.id === "github");
  expect(gh, "GitHub is part of the connector list").toBeTruthy();
  expect(list.find((c) => c.id === "argocd"), "Argo CD is part of the connector list").toBeTruthy();
  test.skip(!!gh?.configured, "change history is configured in this run (E2E_CHANGES=1)");
  await page.goto("/incidents/new?source=connected");
  const c = card(page, "GitHub");
  if (await c.count()) {
    await expect(c.getByText("Not configured")).toBeVisible();
    await expect(c.getByText(/GITHUB_CHANGES_ENABLED=true/)).toBeVisible();
  }
  await page.goto("/integrations");
  await expect(page.locator(".planned-provider-list").getByText(/Argo CD/)).toHaveCount(0);
  const row = page.locator("details.connector-provider").filter({ hasText: "Argo CD" });
  await expect(row.getByText("Not configured", { exact: true })).toBeVisible();
});

test("operator previews CloudWatch telemetry with GitHub and Argo CD change history and gets a read-only RCA", async ({ page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await signIn(page);
  assertIsolated(await (await page.request.get("/api/ops/api/v1/system/identity")).json(), "browser session");
  const list = await connectors(page);
  const configured = (id: string) => list.find((c) => c.id === id)?.configured;
  test.skip(!configured("github") || !configured("argocd") || !list.find((c) => c.id === "cloudwatch")?.fixture,
    "run with E2E_CHANGES=1 E2E_CLOUDWATCH=1 (synthetic fixtures)");

  await page.goto("/incidents/new?source=connected");
  const gh = card(page, "GitHub");
  await expect(gh.getByText(/acme-shop\/inventory-service/)).toBeVisible();
  await expect(gh.getByText(/look-back 24 h/)).toBeVisible();
  await gh.getByRole("button", { name: "Test connection" }).click();
  await expect(gh.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
  const argo = card(page, "Argo CD");
  await argo.getByRole("button", { name: "Test connection" }).click();
  await expect(argo.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
  for (const name of ["Grafana Loki", "Prometheus", "Datadog", "Azure Monitor", "Grafana Tempo", "Jaeger"]) {
    const other = page.getByRole("checkbox", { name: `Use ${name}` });
    if ((await other.count()) && (await other.isEnabled())) await other.uncheck();
  }
  await gh.evaluate((el) => el.scrollIntoView({ block: "start" }));
  await page.screenshot({ path: "test-results/changes-connection.png", fullPage: false });

  await page.getByRole("button", { name: "Use the CloudWatch fixture incident" }).click();
  await expect(page.getByRole("checkbox", { name: "Use GitHub" })).toBeChecked();
  await expect(page.getByRole("checkbox", { name: "Use Argo CD" })).toBeChecked();
  await page.getByRole("button", { name: "Preview returned evidence" }).click();
  await expect(page.getByRole("heading", { name: "3. Returned evidence" })).toBeVisible({ timeout: 120_000 });
  const queries = page.getByRole("table", { name: "Queries" });
  await expect(queries.getByText("github/gh_deployments/inventory-service", { exact: true })).toBeVisible();
  await expect(queries.getByText(/acme-shop\/inventory-service · production · look-back 24 h/)).toBeVisible();
  await expect(queries.getByText("argocd/argocd_history/api-gateway", { exact: true })).toBeVisible();
  await expect(queries.getByText(/\d+ change records?/).first()).toBeVisible();
  await expect(queries.getByText("not queried (no mapping)").first()).toBeVisible();
  await expect(page.getByText("Change history read for")).toBeVisible();
  await page.getByRole("tab", { name: /^Change history/ }).click();
  await expect(page.getByText(/v3\.8\.0/).first()).toBeVisible();
  await expect(page.getByText(/^github\/gh_deployments\/inventory-service:event \d+$/).first()).toBeVisible();
  await page.screenshot({ path: "test-results/changes-preview.png", fullPage: true });

  await page.getByRole("button", { name: "Create incident & start analysis" }).click(nav);
  await page.waitForURL(/\/investigations\/[0-9a-f-]{36}$/, { timeout: 120_000 });
  const investigationId = page.url().split("/").pop()!;
  await expect(page.getByRole("heading", { name: "RCA Postmortem Report" })).toBeVisible({ timeout: 480_000 });
  await expect(page.getByRole("button", { name: /Approve/ })).toHaveCount(0);
  const actions = await (await page.request.get(`/api/ops/api/v1/investigations/${investigationId}/actions`)).json();
  expect(actions).toEqual([]);
  const evidence = await (await page.request.get(`/api/ops/api/v1/investigations/${investigationId}/evidence`)).json();
  expect(evidence.some((e: { kind: string; data: { version?: string } }) =>
    e.kind === "deployment" && e.data.version === "v3.8.0")).toBe(true);

  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download Markdown" }).click(),
  ]);
  const md = readFileSync(await download.path(), "utf-8");
  writeFileSync("test-results/changes-report.md", md); // the real model's RCA, for review
  expect(md).toContain("| Change history | collected from GitHub and Argo CD");
  expect(md).toContain("recorded changes, not proof of cause");
  expect(md).toContain("(change history, acme-shop/inventory-service, production, look-back 24 h)");
  expect(md).toContain("**Verified causal conclusions:** none");
  for (const t of TOKENS) expect(md).not.toContain(t);

  const incidentHref = await page.getByRole("link", { name: "incident view", includeHidden: true }).getAttribute("href");
  const incidentId = incidentHref!.split("/").pop()!;
  await page.goto(`/incidents/${incidentId}`);
  await expect(page.getByText(/change history · acme-shop\/inventory-service/).first()).toBeVisible();
  const ds = await (await page.request.get(`/api/ops/api/v1/incidents/${incidentId}/dataset`)).text();
  for (const t of TOKENS) expect(ds).not.toContain(t);
  await page.getByRole("button", { name: "Delete snapshot" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click(nav);
  await page.waitForURL("**/incidents");
  expect((await page.request.get(`/api/ops/api/v1/incidents/${incidentId}`)).status()).toBe(404);
  expect(errors, `uncaught page errors: ${errors.join("; ")}`).toEqual([]);
});
