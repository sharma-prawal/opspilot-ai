import { existsSync, readFileSync } from "node:fs";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { signIn } from "./auth";
import { assertIsolated } from "./isolation";

// v0.16 alert intake with a real Prometheus Alertmanager 0.35.1 (`make alerts-up API_PORT=8100`, then E2E_ALERTS=1 and
// E2E_TELEMETRY=1 after `make telemetry-up`). Synthetic alerts posted to Alertmanager reach the E2E API through its
// webhook receiver (own bearer token). Snapshot mode: a mapped firing alert opens a read-only connected-telemetry
// incident, a second alert of the same service joins it, an unmapped alert waits in the inbox, a resolved notification
// is recorded as reported (never as verified recovery), and an operator opens an incident from an inbox alert through the
// pre-filled form. The webhook token never reaches the browser. Skipped without E2E_ALERTS.
const nav = { noWaitAfter: true } as const;
const AM = `http://127.0.0.1:${process.env.ALERTMANAGER_PORT ?? 9093}`;
const ENV_FILE = "../../var/alerts/alerts.env";

interface Alert {
  id: string; fingerprint: string; alertname: string; state: string; status: string; service: string | null;
  incident_id: string | null; labels: Record<string, string>;
}

function webhookToken(): string {
  if (!existsSync(ENV_FILE)) return "";
  const line = readFileSync(ENV_FILE, "utf-8").split("\n").find((l) => l.startsWith("ALERTMANAGER_WEBHOOK_TOKEN="));
  return line ? line.slice("ALERTMANAGER_WEBHOOK_TOKEN=".length).trim() : "";
}

function scenario(run: string) {
  const labels = (alertname: string, service: string, severity: string) => ({ alertname, service, severity, run });
  return {
    errors: {
      labels: labels("CheckoutErrors", "checkout-api", "critical"),
      annotations: { summary: "checkout-api 5xx ratio above 5%", description: "retry with password=hunter2 now" },
      startsAt: "2026-11-12T09:16:00Z",
    },
    latency: {
      labels: labels("CheckoutLatency", "checkout-api", "warning"),
      annotations: { summary: "checkout-api p95 latency above 1 s" },
      startsAt: "2026-11-12T09:21:00Z",
    },
    disk: {
      labels: labels("DiskFull", "billing-batch", "warning"),
      annotations: { summary: "billing-batch disk 92% full" },
      startsAt: "2026-11-12T09:30:00Z",
    },
  };
}

async function toAlertmanager(request: APIRequestContext, alerts: object[], resolve = false): Promise<void> {
  const endsAt = new Date(Date.now() + (resolve ? -1000 : 3_600_000)).toISOString();
  const res = await request.post(`${AM}/api/v2/alerts`, { data: alerts.map((a) => ({ ...a, endsAt })) });
  expect(res.status(), await res.text()).toBe(200);
}

async function ours(page: Page, run: string): Promise<Record<string, Alert>> {
  const rows = (await (await page.request.get("/api/ops/api/v1/alerts?limit=500")).json()) as Alert[];
  return Object.fromEntries(rows.filter((a) => a.labels.run === run).map((a) => [a.alertname, a]));
}

async function deleteSnapshot(page: Page, incidentId: string): Promise<void> {
  await page.goto(`/incidents/${incidentId}`);
  await page.getByRole("button", { name: "Delete snapshot" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click(nav);
  await page.waitForURL("**/incidents");
  expect((await page.request.get(`/api/ops/api/v1/incidents/${incidentId}`)).status()).toBe(404);
}

test("Alertmanager alerts open read-only incidents, wait in the inbox and pre-fill the connected form", async ({ page }) => {
  test.setTimeout(600_000);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await signIn(page);
  assertIsolated(await (await page.request.get("/api/ops/api/v1/system/identity")).json(), "browser session");
  const statusText = await (await page.request.get("/api/ops/api/v1/alerts/status")).text();
  const status = JSON.parse(statusText);
  test.skip(!status.enabled || status.mode !== "snapshot", "run with E2E_ALERTS=1 E2E_TELEMETRY=1 after make alerts-up API_PORT=8100");
  const token = webhookToken();
  expect(token.length).toBeGreaterThanOrEqual(32);
  expect(statusText).not.toContain(token);
  expect(status.problems).toEqual([]);

  const run = Math.random().toString(16).slice(2, 10); // new labels → new fingerprints on every run
  const s = scenario(run);
  const created: string[] = []; // incidents to delete, so a later run cannot merge into them
  try {
    await toAlertmanager(page.request, [s.errors, s.latency, s.disk]);

    // Alertmanager groups by alertname and service (group_wait 5 s), calls the webhook, and the intake takes one snapshot
    await expect.poll(async () => {
      const a = await ours(page, run);
      return [a.CheckoutErrors?.state, a.CheckoutLatency?.state, a.DiskFull?.state];
    }, { timeout: 120_000, intervals: [2000] }).toEqual(["incident", "incident", "unmapped"]);
    const a = await ours(page, run);
    const incidentId = a.CheckoutErrors.incident_id!;
    created.push(incidentId);
    expect(a.CheckoutLatency.incident_id).toBe(incidentId); // same service within merge_minutes: one incident
    expect(a.DiskFull.incident_id).toBeNull();

    await page.goto("/alerts");
    await expect(page.getByRole("heading", { name: "Alerts", exact: true })).toBeVisible();
    await expect(page.getByText("Receiving", { exact: true })).toBeVisible();
    await expect(page.getByText(/Snapshot — a read-only snapshot and incident/)).toBeVisible();
    const row = (alert: Alert) => page.getByRole("row").filter({ hasText: alert.fingerprint });
    await expect(row(a.CheckoutErrors).getByText("Incident opened", { exact: true })).toBeVisible();
    await expect(row(a.DiskFull).getByText("Unmapped", { exact: true })).toBeVisible();
    await expect(row(a.DiskFull).getByRole("link", { name: "Investigate DiskFull" })).toBeVisible();
    await expect(row(a.CheckoutErrors).getByRole("link", { name: "Investigate CheckoutErrors" })).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("hunter2"); // credential-like alert text is removed on intake
    await page.screenshot({ path: "test-results/alerts-inbox.png", fullPage: true });

    await row(a.CheckoutErrors).getByRole("link", { name: "Incident", exact: true }).click();
    await page.waitForURL(`**/incidents/${incidentId}`);
    // whichever checkout alert Alertmanager delivered first opened the incident; the other joined it
    await expect(page.getByRole("heading", { level: 1, name: /^Checkout(Errors|Latency): checkout-api / })).toBeVisible();
    await expect(page.getByText("Opened from 2 Alertmanager alerts.")).toBeVisible();
    await expect(page.getByText("Connected telemetry — read-only analysis.")).toBeVisible();
    await expect(page.getByText("Connected telemetry snapshot")).toBeVisible();

    // a resolved notification is recorded, never treated as verified recovery
    await toAlertmanager(page.request, [s.errors], true);
    await expect.poll(async () => (await ours(page, run)).CheckoutErrors.status, { timeout: 120_000, intervals: [2000] })
      .toBe("resolved");
    await page.reload();
    await expect(page.getByText(/resolved .* — reported by Alertmanager; recovery not verified by OpsPilot/)).toBeVisible();
    expect((await (await page.request.get(`/api/ops/api/v1/incidents/${incidentId}`)).json()).status).toBe("open");
    await page.screenshot({ path: "test-results/alerts-incident.png", fullPage: true });

    // an operator opens an incident from the unmapped alert: only its ID travels in the URL; the form is pre-filled
    await page.goto("/alerts");
    await row(a.DiskFull).getByRole("link", { name: "Investigate DiskFull" }).click();
    await page.waitForURL(`**/incidents/new?source=connected&alert=${a.DiskFull.id}`);
    await expect(page.getByText("From Alertmanager alert DiskFull")).toBeVisible();
    await expect(page.getByText(/Its labels name no mapped service/)).toBeVisible();
    await expect(page.getByLabel("Title")).toHaveValue("DiskFull: billing-batch disk 92% full");
    await expect(page.getByLabel("Description")).toHaveValue(/reported by Alertmanager and is not verified/);
    await expect(page.getByLabel("Incident time (UTC)")).toHaveValue("2026-11-12T09:30");
    await expect(page.getByLabel("Window start (UTC)")).toHaveValue("2026-11-12T06:30");
    await expect(page.getByLabel("Window end (UTC)")).toHaveValue("2026-11-12T10:00");
    await expect(page.getByLabel("Severity")).toHaveValue("SEV3");
    await page.getByLabel("Affected service", { exact: true }).fill("checkout-api"); // the person decides the service
    for (const name of ["Datadog", "Azure Monitor", "AWS CloudWatch", "Grafana Tempo", "Jaeger"]) {
      const box = page.getByRole("checkbox", { name: `Use ${name}` });
      if ((await box.count()) && (await box.isEnabled())) await box.uncheck();
    }
    await page.getByRole("button", { name: "Preview returned evidence" }).click();
    await expect(page.getByRole("heading", { name: "3. Returned evidence" })).toBeVisible();
    await page.getByRole("button", { name: "Create incident & start analysis" }).click(nav);
    await page.waitForURL(/\/investigations\/[0-9a-f-]{36}$/);
    const linked = (await ours(page, run)).DiskFull;
    expect(linked.state).toBe("incident");
    expect(linked.incident_id).not.toBeNull();
    created.push(linked.incident_id!);
    await page.getByRole("button", { name: "Cancel", exact: true }).click(); // the analysis itself is covered elsewhere
    await expect(page.getByText(/Cancelled/i).first()).toBeVisible({ timeout: 120_000 });

    expect(await page.content()).not.toContain(token);
    for (const path of ["/api/ops/api/v1/alerts", `/api/ops/api/v1/incidents/${incidentId}/dataset`]) {
      expect(await (await page.request.get(path)).text(), path).not.toContain(token);
    }
    for (const id of [...created]) {
      await deleteSnapshot(page, id);
      created.splice(created.indexOf(id), 1);
    }
  } finally {
    // resolve everything this run sent (Alertmanager would otherwise repeat it in a later run's group notifications)
    await toAlertmanager(page.request, [s.errors, s.latency, s.disk], true).catch(() => undefined);
    for (const id of created) await deleteSnapshot(page, id).catch(() => undefined);
  }
  expect(errors, `uncaught page errors: ${errors.join("; ")}`).toEqual([]);
});
