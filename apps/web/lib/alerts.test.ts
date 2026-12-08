import { describe, expect, it } from "vitest";
import { ALERT_STATE, alertPrefill, alertWindow, canOpen, localMinute, openHref } from "./alerts";
import type { AlertRecord } from "./types";

const base: AlertRecord = {
  id: "0b9c3f8e-6a1d-4c2e-9f3a-2d4b5c6e7f80", source: "alertmanager", fingerprint: "a1b2c3d4e5f60718",
  starts_at: "2026-11-12T09:16:00+00:00", ends_at: null, status: "firing", alertname: "CheckoutErrors",
  severity: "SEV1", severity_label: "critical", service: "checkout-api",
  labels: { service: "checkout-api", alertname: "CheckoutErrors", severity: "critical" },
  annotations: { summary: "5xx ratio above 5%", description: "Checkout is failing" }, generator_url: null,
  state: "inbox", problem: null, incident_id: null, investigation_id: null, notifications: 1,
  received_at: "2026-11-12T09:17:00+00:00", last_seen_at: "2026-11-12T09:17:00+00:00", resolved_at: null,
};

describe("alert inbox helpers", () => {
  it("label every state", () => {
    for (const s of ["inbox", "unmapped", "pending", "processing", "incident", "investigating", "waiting", "failed", "dismissed"] as const) {
      expect(ALERT_STATE[s].label.length).toBeGreaterThan(2);
    }
  });

  it("let a person open an incident only when the intake is not handling the alert and it has none", () => {
    expect(canOpen(base)).toBe(true);
    expect(canOpen({ ...base, state: "unmapped" })).toBe(true);
    expect(canOpen({ ...base, state: "failed" })).toBe(true);
    for (const state of ["pending", "processing", "waiting"] as const) expect(canOpen({ ...base, state })).toBe(false);
    expect(canOpen({ ...base, state: "incident", incident_id: base.id })).toBe(false);
  });

  it("put only the alert ID in the form URL", () => {
    expect(openHref(base)).toBe(`/incidents/new?source=connected&alert=${base.id}`);
    expect(openHref(base)).not.toContain("5xx");
  });

  it("pre-fill the form with a window that never ends in the future", () => {
    expect(localMinute("2026-11-12T09:16:00+00:00")).toBe("2026-11-12T09:16");
    expect(localMinute("nope")).toBe("");
    const fired = Date.parse("2026-11-12T09:16:00Z");
    expect(alertWindow(base.starts_at, fired + 3_600_000)).toEqual({
      time: "2026-11-12T09:16", start: "2026-11-12T06:16", end: "2026-11-12T09:46",
    });
    expect(alertWindow(base.starts_at, fired + 5 * 60_000).end).toBe("2026-11-12T09:21");
    const f = alertPrefill(base, fired + 3_600_000);
    expect(f.title).toBe("CheckoutErrors: 5xx ratio above 5%");
    expect(f.service).toBe("checkout-api");
    expect(f.severity).toBe("SEV1");
    expect(f.description).toContain("not verified");
    expect(f.description).toContain("Labels: alertname=CheckoutErrors, service=checkout-api, severity=critical");
    expect(alertPrefill({ ...base, service: null, annotations: {}, alertname: "X" }).title).toBe("Alert X");
  });
});
