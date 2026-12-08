import { readFileSync, writeFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { signIn } from "./auth";
import { assertIsolated } from "./isolation";

// v0.14 trace journeys. With E2E_TRACES=1 the E2E API reads the synthetic Tempo / Jaeger fixture on loopback
// (scripts/trace_fixture.py: the 2026-11-12 checkout incident as traces): connection tests → preview of error and slow
// spans with their whole traces → read-only investigation by the real local model → report with trace coverage →
// deletion. Without E2E_TRACES both connectors must show as not configured. No tracing backend is contacted.
const nav = { noWaitAfter: true } as const;
const TOKENS = ["tempo-fixture-readonly", "jaeger-fixture-readonly"];

async function connectors(page: import("@playwright/test").Page) {
  return (await (await page.request.get("/api/ops/api/v1/connectors")).json()).connectors as
    { id: string; configured: boolean }[];
}

function card(page: import("@playwright/test").Page, name: string) {
  return page.locator("div.rounded-xl").filter({ has: page.getByRole("checkbox", { name: `Use ${name}` }) });
}

test("Tempo and Jaeger are listed as implemented and explain how to configure them when they are not", async ({ page }) => {
  await signIn(page);
  const list = await connectors(page);
  const tempo = list.find((c) => c.id === "tempo");
  expect(tempo, "Tempo is part of the connector list").toBeTruthy();
  expect(list.find((c) => c.id === "jaeger"), "Jaeger is part of the connector list").toBeTruthy();
  test.skip(!!tempo?.configured, "traces are configured in this run (E2E_TRACES=1)");
  await page.goto("/incidents/new?source=connected");
  const c = card(page, "Grafana Tempo");
  if (await c.count()) {
    await expect(c.getByText("Not configured")).toBeVisible();
    await expect(c.getByText(/TEMPO_URL/)).toBeVisible();
  }
  await page.goto("/integrations");
  await expect(page.locator(".planned-provider-list").getByText(/Tempo/)).toHaveCount(0);
  const row = page.locator("details.connector-provider").filter({ hasText: "Jaeger" });
  await expect(row.getByText("Not configured", { exact: true })).toBeVisible();
});

test("operator previews Tempo and Jaeger traces of the checkout incident and gets a read-only RCA", async ({ page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await signIn(page);
  assertIsolated(await (await page.request.get("/api/ops/api/v1/system/identity")).json(), "browser session");
  const list = await connectors(page);
  const configured = (id: string) => list.find((c) => c.id === id)?.configured;
  test.skip(!configured("tempo") || !configured("jaeger"), "run with E2E_TRACES=1 (synthetic trace fixture)");

  await page.goto("/incidents/new?source=connected");
  const tempo = card(page, "Grafana Tempo");
  await expect(tempo.getByText(/resource\.service\.name/)).toBeVisible();
  await expect(tempo.getByText(/up to 20 traces and 500 spans/)).toBeVisible();
  await tempo.getByRole("button", { name: "Test connection" }).click();
  await expect(tempo.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
  await expect(tempo.getByText(/answered \(version v2\.10\.10\)/)).toBeVisible();
  const jaeger = card(page, "Jaeger");
  await jaeger.getByRole("button", { name: "Test connection" }).click();
  await expect(jaeger.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
  for (const name of ["Grafana Loki", "Prometheus", "Datadog", "Azure Monitor", "AWS CloudWatch", "GitHub", "Argo CD"]) {
    const other = page.getByRole("checkbox", { name: `Use ${name}` });
    if ((await other.count()) && (await other.isEnabled())) await other.uncheck();
  }
  await page.getByRole("checkbox", { name: "Use Grafana Tempo" }).check();
  await page.getByRole("checkbox", { name: "Use Jaeger" }).check();
  await tempo.evaluate((el) => el.scrollIntoView({ block: "start" }));
  await page.screenshot({ path: "test-results/traces-connection.png", fullPage: false });

  await page.getByLabel("Title").fill("Checkout payments failing");
  await page.getByLabel("Affected service", { exact: true }).fill("checkout-api");
  await page.getByLabel("Other affected services").fill("payment-service");
  await page.getByLabel("Incident time (UTC)").fill("2026-11-12T09:16");
  await expect(page.getByLabel("Window start (UTC)")).toHaveValue("2026-11-12T06:16");
  await page.getByRole("button", { name: "Find services in this window" }).click();
  await expect(page.getByRole("button", { name: "search-api", exact: true }).first()).toBeVisible();

  await page.getByRole("button", { name: "Preview returned evidence" }).click();
  await expect(page.getByRole("heading", { name: "3. Returned evidence" })).toBeVisible({ timeout: 120_000 });
  const queries = page.getByRole("table", { name: "Queries" });
  await expect(queries.getByText("tempo/error_spans/payment-service", { exact: true })).toBeVisible();
  await expect(queries.getByText("jaeger/slow_spans/checkout-api", { exact: true })).toBeVisible();
  await expect(queries.getByText(/traces · 20 of 20 matching traces read · ≤ 20 traces, 500 spans/).first()).toBeVisible();
  await expect(queries.getByText(/\d+ spans in 20 traces/).first()).toBeVisible();
  await expect(queries.getByText(/resource\.service\.name = "payment-service" && status = error/)).toBeVisible();
  await page.getByRole("tab", { name: /^Spans \/ requests/ }).click();
  await expect(page.getByText(/^(tempo|jaeger)\/(error|slow)_spans\/[a-z-]+:span \d+$/).first()).toBeVisible();
  await expect(page.getByText(/acquire connection payments-db/).first()).toBeVisible();
  await page.screenshot({ path: "test-results/traces-preview.png", fullPage: true });

  await page.getByRole("button", { name: "Create incident & start analysis" }).click(nav);
  await page.waitForURL(/\/investigations\/[0-9a-f-]{36}$/, { timeout: 120_000 });
  const investigationId = page.url().split("/").pop()!;
  await expect(page.getByRole("heading", { name: "RCA Postmortem Report" })).toBeVisible({ timeout: 480_000 });
  await expect(page.getByRole("button", { name: /Approve/ })).toHaveCount(0);
  const actions = await (await page.request.get(`/api/ops/api/v1/investigations/${investigationId}/actions`)).json();
  expect(actions).toEqual([]);
  const evidence = await (await page.request.get(`/api/ops/api/v1/investigations/${investigationId}/evidence`)).json();
  expect(evidence.some((e: { data: { attributes?: { source_ref?: string } } }) =>
    /^(tempo|jaeger)\//.test(e.data?.attributes?.source_ref ?? ""))).toBe(true);

  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download Markdown" }).click(),
  ]);
  const md = readFileSync(await download.path(), "utf-8");
  writeFileSync("test-results/traces-report.md", md); // the real model's RCA, for review
  expect(md).toContain("snapshot of Grafana Tempo and Jaeger telemetry (trace spans)");
  expect(md).toContain("| Traces | read from Grafana Tempo and Jaeger for checkout-api, payment-service");
  expect(md).toContain("matching trace(s) read");
  expect(md).toContain("**Verified causal conclusions:** none");
  for (const t of TOKENS) expect(md).not.toContain(t);

  const incidentHref = await page.getByRole("link", { name: "incident view", includeHidden: true }).getAttribute("href");
  const incidentId = incidentHref!.split("/").pop()!;
  await page.goto(`/incidents/${incidentId}`);
  await expect(page.getByText(/traces · \d+ of \d+ matching traces read/).first()).toBeVisible();
  const ds = await (await page.request.get(`/api/ops/api/v1/incidents/${incidentId}/dataset`)).text();
  for (const t of TOKENS) expect(ds).not.toContain(t);
  await page.getByRole("button", { name: "Delete snapshot" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click(nav);
  await page.waitForURL("**/incidents");
  expect((await page.request.get(`/api/ops/api/v1/incidents/${incidentId}`)).status()).toBe(404);
  expect(errors, `uncaught page errors: ${errors.join("; ")}`).toEqual([]);
});
