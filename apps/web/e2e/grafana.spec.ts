import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { signIn } from "./auth";
import { assertIsolated } from "./isolation";

// v0.14 Grafana proxy mode: with E2E_GRAFANA=1 (after `make telemetry-up`) the E2E API reaches the local Loki,
// Prometheus, Tempo and Jaeger only through the local Grafana 13.3.2's datasource proxy, with the Viewer token of
// var/telemetry/grafana.env. Connection tests (Grafana checks + backend) → preview of the local demo incident → read-only
// investigation by the real local model → report naming the Grafana route → deletion. The token never reaches the
// browser, the snapshot or the report. Skipped without E2E_GRAFANA.
const nav = { noWaitAfter: true } as const;
const ENV_FILE = "../../var/telemetry/grafana.env";
const SOURCES = [
  { name: "Grafana Loki", uid: "opspilot-loki", version: /Grafana Loki answered \(version 3\.5\.0\)/ },
  { name: "Prometheus", uid: "opspilot-prometheus", version: /Prometheus answered \(version 3\.5\.0\)/ },
  { name: "Grafana Tempo", uid: "opspilot-tempo", version: /Grafana Tempo answered \(version v2\.10\.10\)/ },
  { name: "Jaeger", uid: "opspilot-jaeger", version: /Jaeger answered \(api_v3\)/ },
];

function grafanaToken(): string {
  if (!existsSync(ENV_FILE)) return "";
  const line = readFileSync(ENV_FILE, "utf-8").split("\n").find((l) => l.startsWith("GRAFANA_TOKEN="));
  return line ? line.slice("GRAFANA_TOKEN=".length).trim() : "";
}

function card(page: import("@playwright/test").Page, name: string) {
  return page.locator("div.rounded-xl").filter({ has: page.getByRole("checkbox", { name: `Use ${name}` }) });
}

test("operator reaches Loki, Prometheus, Tempo and Jaeger through Grafana and gets a read-only RCA", async ({ page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await signIn(page);
  assertIsolated(await (await page.request.get("/api/ops/api/v1/system/identity")).json(), "browser session");
  const listText = await (await page.request.get("/api/ops/api/v1/connectors")).text();
  const list = JSON.parse(listText).connectors as { id: string; configured: boolean; via?: { kind: string } }[];
  const proxied = ["loki", "prometheus", "tempo", "jaeger"].map((id) => list.find((c) => c.id === id));
  test.skip(!proxied.every((c) => c?.configured && c.via?.kind === "grafana"), "run with E2E_GRAFANA=1 after make telemetry-up");
  const token = grafanaToken();
  expect(token.length, "the Grafana token of var/telemetry/grafana.env").toBeGreaterThan(20);
  expect(listText).not.toContain(token);

  await page.goto("/incidents/new?source=connected");
  for (const s of SOURCES) {
    const c = card(page, s.name);
    await expect(c.getByText(`through Grafana · datasource ${s.uid}`)).toBeVisible();
    await c.getByRole("button", { name: "Test connection" }).click();
    await expect(c.getByText("Connected", { exact: true })).toBeVisible({ timeout: 60_000 });
    await expect(c.getByText(new RegExp(`through Grafana 13\\.3\\.2, datasource ${s.uid}: ${s.version.source}`))).toBeVisible();
  }
  for (const name of ["Datadog", "Azure Monitor", "AWS CloudWatch", "GitHub", "Argo CD"]) {
    const other = page.getByRole("checkbox", { name: `Use ${name}` });
    if ((await other.count()) && (await other.isEnabled())) await other.uncheck();
  }
  await page.getByRole("button", { name: "Use the local demo incident" }).click();
  for (const s of SOURCES) await expect(page.getByRole("checkbox", { name: `Use ${s.name}` })).toBeChecked();
  await expect(page.getByLabel("Window start (UTC)")).toHaveValue("2026-11-12T06:16");
  await page.getByRole("button", { name: "Find services in this window" }).click();
  await expect(page.getByRole("button", { name: "search-api", exact: true }).first()).toBeVisible();

  await page.getByRole("button", { name: "Preview returned evidence" }).click();
  await expect(page.getByRole("heading", { name: "3. Returned evidence" })).toBeVisible({ timeout: 180_000 });
  const queries = page.getByRole("table", { name: "Queries" });
  await expect(queries.getByText("loki/errors_warnings/payment-service", { exact: true })).toBeVisible();
  await expect(queries.getByText("prometheus/http_5xx_ratio/checkout-api", { exact: true })).toBeVisible();
  await expect(queries.getByText("tempo/error_spans/payment-service", { exact: true })).toBeVisible();
  await expect(queries.getByText("jaeger/error_spans/payment-service", { exact: true })).toBeVisible();
  for (const s of SOURCES) await expect(queries.getByText(`through Grafana · datasource ${s.uid}`).first()).toBeVisible();
  await expect(page.getByText(/^loki\/(errors_warnings|lifecycle)\/[a-z-]+:entry \d+$/).first()).toBeVisible();
  await page.screenshot({ path: "test-results/grafana-preview.png", fullPage: true });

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
  writeFileSync("test-results/grafana-report.md", md); // the real model's RCA, for review
  expect(md).toContain("were queried through Grafana's datasource proxy with a service-account token.");
  expect(md).toContain("through Grafana (datasource `opspilot-loki`)");
  expect(md).toContain("through Grafana (datasource `opspilot-tempo`)");
  expect(md).toContain("**Verified causal conclusions:** none");
  expect(md).not.toContain(token);

  const incidentHref = await page.getByRole("link", { name: "incident view", includeHidden: true }).getAttribute("href");
  const incidentId = incidentHref!.split("/").pop()!;
  await page.goto(`/incidents/${incidentId}`);
  await expect(page.getByText("through Grafana · datasource opspilot-prometheus").first()).toBeVisible();
  const ds = await (await page.request.get(`/api/ops/api/v1/incidents/${incidentId}/dataset`)).text();
  expect(ds).not.toContain(token);
  await page.getByRole("button", { name: "Delete snapshot" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click(nav);
  await page.waitForURL("**/incidents");
  expect((await page.request.get(`/api/ops/api/v1/incidents/${incidentId}`)).status()).toBe(404);

  await page.goto("/integrations");
  const matrix = page.locator("details.secondary-catalog").filter({ hasText: "Compare source capabilities" });
  await matrix.locator("summary").click();
  await expect(matrix.getByText("Grafana datasource proxy", { exact: true })).toBeVisible();
  expect(errors, `uncaught page errors: ${errors.join("; ")}`).toEqual([]);
});
