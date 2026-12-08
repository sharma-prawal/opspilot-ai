import { readFileSync, writeFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { signIn } from "./auth";
import { assertIsolated } from "./isolation";

// v0.15 custom adapters. With E2E_ADAPTERS=1 the E2E API loads the example declarative adapter (infra/adapters/
// example.yaml, rewritten to the fixture port) against the synthetic JSON log API on loopback: connection test →
// preview → read-only investigation by the real local model → report naming the custom adapter → deletion. With
// E2E_SEARCH=1 it also loads the example Elasticsearch/OpenSearch plugin against the local engine of `make search-up`.
// Without them, no custom adapter is loaded. No external system is contacted.
const nav = { noWaitAfter: true } as const;
const TOKEN = "orders-api-fixture-readonly";
const OTHERS = ["Grafana Loki", "Prometheus", "Datadog", "Azure Monitor", "AWS CloudWatch", "GitHub", "Argo CD",
  "Grafana Tempo", "Jaeger", "Orders log API", "Elasticsearch", "OpenSearch"];

interface Info { id: string; name: string; configured: boolean; custom?: { source: string; verified: boolean } }

async function connectorList(page: import("@playwright/test").Page) {
  return (await (await page.request.get("/api/ops/api/v1/connectors")).json()) as
    { connectors: Info[]; planned: string[]; custom_problems?: string[]; available_plugins?: string[] };
}

function card(page: import("@playwright/test").Page, name: string) {
  return page.locator("div.rounded-xl").filter({ has: page.getByRole("checkbox", { name: `Use ${name}` }) });
}

async function only(page: import("@playwright/test").Page, name: string) {
  for (const other of OTHERS) {
    const box = page.getByRole("checkbox", { name: `Use ${other}` });
    if ((await box.count()) && (await box.isEnabled())) await box.uncheck();
  }
  await page.getByRole("checkbox", { name: `Use ${name}` }).check();
}

test("custom adapters are implemented, and nothing is loaded unless it is enabled", async ({ page }) => {
  await signIn(page);
  const list = await connectorList(page);
  expect(list.planned).toEqual([]);
  const custom = list.connectors.filter((x) => x.custom);
  for (const c of custom) expect(c.custom?.verified).toBe(false);
  if (!process.env.E2E_ADAPTERS && !process.env.E2E_SEARCH) expect(custom).toEqual([]);
  await page.goto("/integrations");
  await expect(page.locator(".planned-provider-list").getByText(/custom/i)).toHaveCount(0);
  await page.getByText("Custom adapters", { exact: true }).click();
  await expect(page.getByText(/CONNECTOR_PLUGINS/).first()).toBeVisible();
  if (!process.env.E2E_SEARCH) {
    // The example plugin is installed in this environment but not enabled: listed, never imported.
    expect(list.available_plugins).toEqual(expect.arrayContaining(["elasticsearch", "opensearch"]));
    await expect(page.getByText(/Installed but not enabled/)).toBeVisible();
  }
});

test("operator investigates through the declarative JSON adapter and the report names it as unverified", async ({ page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await signIn(page);
  assertIsolated(await (await page.request.get("/api/ops/api/v1/system/identity")).json(), "browser session");
  const list = await connectorList(page);
  const orders = list.connectors.find((c) => c.id === "orders_api");
  test.skip(!orders?.configured, "run with E2E_ADAPTERS=1 (synthetic JSON log API)");
  expect(orders?.custom).toMatchObject({ source: "declarative", file: "adapters.yaml", verified: false });
  expect(JSON.stringify(list)).not.toContain(TOKEN);

  await page.goto("/integrations");
  const row = page.locator("details.connector-provider").filter({ hasText: "Orders log API" });
  await expect(row.getByText("Custom · unverified")).toBeVisible();

  await page.goto("/incidents/new?source=connected");
  const c = card(page, "Orders log API");
  await expect(c.getByText("custom · unverified")).toBeVisible();
  await expect(c.getByText(/declarative adapter from adapters\.yaml/)).toBeVisible();
  await c.getByRole("button", { name: "Test connection" }).click();
  await expect(c.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
  await expect(c.getByText(/Orders log API answered \(version 1\.4\.2\)/)).toBeVisible();
  await only(page, "Orders log API");

  await page.getByLabel("Title").fill("Checkout payments failing");
  await page.getByLabel("Affected service", { exact: true }).fill("checkout-api");
  await page.getByLabel("Other affected services").fill("payment-service");
  await page.getByLabel("Incident time (UTC)").fill("2026-11-12T09:16");
  await page.getByRole("button", { name: "Find services in this window" }).click();
  await expect(page.getByRole("button", { name: "search-api", exact: true }).first()).toBeVisible();

  await page.getByRole("button", { name: "Preview returned evidence" }).click();
  await expect(page.getByRole("heading", { name: "3. Returned evidence" })).toBeVisible({ timeout: 120_000 });
  const queries = page.getByRole("table", { name: "Queries" });
  await expect(queries.getByText("orders_api/errors_warnings/payment-service", { exact: true })).toBeVisible();
  await expect(queries.getByText("orders_api/error_ratio/checkout-api", { exact: true })).toBeVisible();
  await expect(queries.getByText(/GET \/logs\/search\?service=payment-service/).first()).toBeVisible();
  await page.screenshot({ path: "test-results/custom-preview.png", fullPage: true });

  await page.getByRole("button", { name: "Create incident & start analysis" }).click(nav);
  await page.waitForURL(/\/investigations\/[0-9a-f-]{36}$/, { timeout: 120_000 });
  const investigationId = page.url().split("/").pop()!;
  await expect(page.getByRole("heading", { name: "RCA Postmortem Report" })).toBeVisible({ timeout: 480_000 });
  await expect(page.getByRole("button", { name: /Approve/ })).toHaveCount(0);
  const actions = await (await page.request.get(`/api/ops/api/v1/investigations/${investigationId}/actions`)).json();
  expect(actions).toEqual([]);

  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download Markdown" }).click(),
  ]);
  const md = readFileSync(await download.path(), "utf-8");
  writeFileSync("test-results/custom-report.md", md); // the real model's RCA, for review
  expect(md).toContain("snapshot of Orders log API telemetry");
  expect(md).toContain("Orders log API was read through a custom adapter that OpsPilot has not verified.");
  expect(md).toContain("| Orders log API (custom adapter) |");
  expect(md).toContain("**Verified causal conclusions:** none");
  expect(md).not.toContain(TOKEN);

  const incidentHref = await page.getByRole("link", { name: "incident view", includeHidden: true }).getAttribute("href");
  const incidentId = incidentHref!.split("/").pop()!;
  const ds = await (await page.request.get(`/api/ops/api/v1/incidents/${incidentId}/dataset`)).text();
  expect(ds).toContain("orders_api/errors_warnings/");
  expect(ds).not.toContain(TOKEN);
  await page.goto(`/incidents/${incidentId}`);
  await page.getByRole("button", { name: "Delete snapshot" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click(nav);
  await page.waitForURL("**/incidents");
  expect((await page.request.get(`/api/ops/api/v1/incidents/${incidentId}`)).status()).toBe(404);
  expect(errors, `uncaught page errors: ${errors.join("; ")}`).toEqual([]);
});

test("operator previews logs from the Elasticsearch/OpenSearch example plugin", async ({ page }) => {
  test.setTimeout(300_000);
  await signIn(page);
  const list = await connectorList(page);
  const engine = list.connectors.find((c) => (c.id === "elasticsearch" || c.id === "opensearch") && c.configured);
  test.skip(!engine, "run with E2E_SEARCH=1 after make search-up");
  expect(engine?.custom).toMatchObject({ source: "plugin", entry_point: engine?.id, package: "opspilot-elasticsearch" });

  await page.goto("/incidents/new?source=connected");
  const c = card(page, engine!.name);
  await expect(c.getByText("custom · unverified")).toBeVisible();
  await expect(c.getByText(/plugin \w+ from opspilot-elasticsearch/)).toBeVisible();
  await c.getByRole("button", { name: "Test connection" }).click();
  await expect(c.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
  await expect(c.getByText(/is readable/)).toBeVisible();
  await only(page, engine!.name);

  await page.getByLabel("Title").fill("Checkout payments failing");
  await page.getByLabel("Affected service", { exact: true }).fill("checkout-api");
  await page.getByLabel("Incident time (UTC)").fill("2026-11-12T09:16");
  await page.getByRole("button", { name: "Preview returned evidence" }).click();
  await expect(page.getByRole("heading", { name: "3. Returned evidence" })).toBeVisible({ timeout: 120_000 });
  const queries = page.getByRole("table", { name: "Queries" });
  await expect(queries.getByText(`${engine!.id}/errors_warnings/checkout-api`, { exact: true })).toBeVisible();
  await expect(queries.getByText(`${engine!.id}/error_count/checkout-api`, { exact: true })).toBeVisible();
  await page.screenshot({ path: "test-results/custom-search-preview.png", fullPage: true });
});
