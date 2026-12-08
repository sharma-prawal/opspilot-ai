import { describe, expect, it } from "vitest";
import { AZURE_EMPTY_LABEL, customOrigin, defaultWindow, queryStatusLabel, shiftLocal, utcIso, windowProblem } from "./connectors";

describe("connected telemetry helpers", () => {
  it("reads datetime-local values as UTC", () => {
    expect(utcIso("2026-11-12T09:16")).toBe("2026-11-12T09:16:00Z");
    expect(utcIso("soon")).toBeNull();
    expect(shiftLocal("2026-11-12T00:10", -30)).toBe("2026-11-11T23:40");
  });

  it("defaults the window to what the investigation examines", () => {
    expect(defaultWindow("2026-11-12T09:16")).toEqual({ start: "2026-11-12T06:16", end: "2026-11-12T09:46" });
  });

  it("checks the window", () => {
    expect(windowProblem("2026-11-12T06:16", "2026-11-12T09:46", 6)).toBeNull();
    expect(windowProblem("2026-11-12T01:00", "2026-11-12T09:46", 6)).toMatch(/at most 6 h/);
    expect(windowProblem("2026-11-12T09:46", "2026-11-12T06:16", 6)).toMatch(/after its start/);
    expect(windowProblem("", "2026-11-12T06:16", 6)).toMatch(/Enter/);
  });
});

describe("v0.9 Datadog helpers", () => {
  it("breaks a series where the provider returned no value, never bridging the gap", async () => {
    const { seriesRuns } = await import("./connectors");
    const s = {
      service: "orders-api", metric: "http_5xx_ratio", unit: "ratio", query: "datadog/http_5xx_ratio/orders-api",
      step_seconds: 60, count: 4, omitted: null,
      points: [["2026-11-15T13:18:00Z", 0.01], ["2026-11-15T13:19:00Z", 0.02], ["2026-11-15T13:23:00Z", 0.01],
        ["2026-11-15T13:24:00Z", 0.03]] as [string, number][],
    };
    const runs = seriesRuns(s);
    expect(runs).toHaveLength(2);
    expect(runs.flat()).toHaveLength(4); // every returned point, none added
  });

  it("reads the signals of a connector and template", async () => {
    const { signalsOf, templateSignal } = await import("./connectors");
    expect(signalsOf({ id: "loki", kind: "loki", name: "Loki", signal: "log", configured: true })).toEqual(["log"]);
    expect(signalsOf({ id: "datadog", kind: "datadog", name: "Datadog", signal: "log", signals: ["log", "metric", "span"], configured: true }))
      .toEqual(["log", "metric", "span"]);
    const base = { id: "x", label: "x", description: "", query: "", metric: null, unit: "", default: true, source: "built-in" as const };
    expect(templateSignal({ ...base, connector: "prometheus" })).toBe("metric");
    expect(templateSignal({ ...base, connector: "datadog", signal: "span" })).toBe("span");
  });
});

describe("v0.9 connected service names", () => {
  it("keeps Datadog service names exactly instead of rewriting them", async () => {
    const { connectedService, parseConnectedServices } = await import("./connectors");
    expect(connectedService(" Billing.Worker_v2 ")).toBe("billing.worker_v2");
    expect(connectedService("orders-api")).toBe("orders-api");
    for (const bad of ["orders-api OR service:*", "svc*", "svc:prod", "a b", "svc/1", "-x", "1x", "a".repeat(64)]) {
      expect(connectedService(bad), bad).toBeNull();
    }
    expect(parseConnectedServices("web_store, api.v2-internal, bad*name")).toEqual({
      services: ["web_store", "api.v2-internal"], invalid: ["bad*name"],
    });
  });
});

describe("v0.10 Azure Monitor helpers", () => {
  it("names Azure signals after Application Insights and keeps other providers unchanged", async () => {
    const { signalLabel, TABLE_STATE, STATE_LABEL, queryErrorHint } = await import("./connectors");
    expect(signalLabel("span", "azure_monitor")).toBe("Requests & dependencies");
    expect(signalLabel("log", "azure_monitor")).toBe("Traces & exceptions");
    expect(signalLabel("span", "datadog")).toBe("APM spans");
    expect(signalLabel("metric", "prometheus")).toBe("Metrics");
    expect(TABLE_STATE.unsupported.label).toBe("not in workspace");
    expect(STATE_LABEL.permission_denied.tone).toBe("danger");
    const q = { connector: "azure_monitor", error: { kind: "permission_denied", message: "HTTP 403" } } as never;
    expect(queryErrorHint(q)).toContain("Log Analytics Data Reader");
    const dd = { connector: "datadog", error: { kind: "permission_denied", message: "HTTP 403" } } as never;
    expect(queryErrorHint(dd)).toContain("read permission shown");
  });

  it("keeps Application Insights role names exactly (lower-cased), refusing names that cannot be queried", async () => {
    const { connectedService, parseConnectedServices } = await import("./connectors");
    expect(connectedService("Billing.Worker")).toBe("billing.worker");
    expect(connectedService("Notification Worker")).toBeNull();
    expect(parseConnectedServices("payment-service, inventory-service").services).toEqual(["payment-service", "inventory-service"]);
  });
});

describe("query status labels (v0.10)", () => {
  const base = { returned: 0, error: null } as const;
  it("never shows an empty Azure Monitor answer as 'no data'", () => {
    expect(queryStatusLabel({ ...base, status: "empty", connector: "azure_monitor" })).toBe(AZURE_EMPTY_LABEL);
    expect(AZURE_EMPTY_LABEL).toBe("no accessible records");
  });
  it("keeps the other providers' labels", () => {
    for (const connector of ["loki", "prometheus", "datadog"] as const)
      expect(queryStatusLabel({ ...base, status: "empty", connector })).toBe("no data");
    expect(queryStatusLabel({ status: "ok", connector: "azure_monitor", returned: 3, error: null })).toBe("3 records");
    expect(queryStatusLabel({ status: "error", connector: "azure_monitor", returned: 0,
      error: { kind: "permission_denied", message: "" } })).toBe("permission denied");
  });
});

describe("v0.11 AWS CloudWatch helpers", () => {
  it("names CloudWatch signals and labels unqueried and partial queries truthfully", async () => {
    const { signalLabel, queryErrorHint, NOT_QUERIED_LABEL } = await import("./connectors");
    expect(signalLabel("log", "cloudwatch")).toBe("Logs Insights events");
    expect(signalLabel("metric", "cloudwatch")).toBe("CloudWatch metrics");
    const notQueried = { status: "error", connector: "cloudwatch", returned: 0,
      error: { kind: "not_configured", message: "not queried" }, aws: { not_queried: true } } as const;
    expect(queryStatusLabel(notQueried)).toBe(NOT_QUERIED_LABEL);
    expect(queryErrorHint({ ...notQueried } as never)).toContain("CLOUDWATCH_RESOURCES_FILE");
    expect(queryStatusLabel({ status: "ok", connector: "cloudwatch", returned: 4, error: null,
      aws: { partial: true } })).toBe("4 records (partial)");
    expect(queryStatusLabel({ status: "empty", connector: "cloudwatch", returned: 0, error: null })).toBe("no data");
    const denied = { connector: "cloudwatch", error: { kind: "permission_denied", message: "x" } } as never;
    expect(queryErrorHint(denied)).toContain("logs:StartQuery");
  });
});

describe("demo incidents select only their own sources", () => {
  it("ticks the demo's sources and unticks every other configured one", async () => {
    const { demoSelection, DEMO_CONNECTED, DEMO_DATADOG, DEMO_AZURE, DEMO_CLOUDWATCH } = await import("./connectors");
    const all = ["loki", "prometheus", "datadog", "azure_monitor", "cloudwatch"] as const;
    expect(demoSelection(DEMO_DATADOG, [...all])).toEqual({
      loki: false, prometheus: false, datadog: true, azure_monitor: false, cloudwatch: false,
    });
    expect(demoSelection(DEMO_CONNECTED, [...all])).toEqual({
      loki: true, prometheus: true, datadog: false, azure_monitor: false, cloudwatch: false,
    });
    expect(demoSelection(DEMO_AZURE, ["azure_monitor", "loki"])).toEqual({ azure_monitor: true, loki: false });
    expect(demoSelection(DEMO_CLOUDWATCH, ["cloudwatch"])).toEqual({ cloudwatch: true });
    // v0.14: the local Nov 12 story is also told as traces in Tempo and Jaeger
    expect(demoSelection(DEMO_CONNECTED, ["loki", "prometheus", "tempo", "jaeger", "datadog"])).toEqual({
      loki: true, prometheus: true, tempo: true, jaeger: true, datadog: false,
    });
    // v0.13: the CloudWatch story also selects the synthetic change history, when configured
    expect(demoSelection(DEMO_CLOUDWATCH, ["cloudwatch", "github", "argocd", "loki"])).toEqual({
      cloudwatch: true, github: true, argocd: true, loki: false,
    });
  });
});

describe("v0.13 change-history helpers", () => {
  it("labels change queries as change records, never as 'no change' or as collected when unmapped", async () => {
    const { NOT_QUERIED_LABEL, NO_CHANGE_RECORDED_LABEL, changeScope, isChangeSource, queryErrorHint, signalLabel } =
      await import("./connectors");
    expect(isChangeSource({ id: "github" })).toBe(true);
    expect(isChangeSource({ id: "cloudwatch" })).toBe(false);
    expect(signalLabel("event", "github")).toBe("Deployments & workflow runs");
    expect(signalLabel("event", "argocd")).toBe("Sync history");
    expect(signalLabel("event", "cloudwatch")).toBe("Change history");
    expect(queryStatusLabel({ status: "ok", connector: "github", returned: 1, error: null })).toBe("1 change record");
    expect(queryStatusLabel({ status: "empty", connector: "argocd", returned: 0, error: null }))
      .toBe(NO_CHANGE_RECORDED_LABEL);
    const unmapped = { status: "error", connector: "github", returned: 0,
      error: { kind: "not_configured", message: "audit-worker is not mapped" }, changes: { not_queried: true } } as const;
    expect(queryStatusLabel(unmapped)).toBe(NOT_QUERIED_LABEL);
    expect(queryErrorHint(unmapped as never)).toContain("stays unknown");
    expect(changeScope({ changes: { repository: "acme/inv", environments: ["production"], lookback_hours: 24 } }))
      .toBe("acme/inv · production · look-back 24 h");
    expect(changeScope({ changes: { applications: ["shop-api-prod"] } })).toBe("shop-api-prod");
    expect(changeScope({ changes: { not_queried: true } })).toBe("not mapped");
    const denied = { connector: "github", error: { kind: "permission_denied", message: "x" } } as never;
    expect(queryErrorHint(denied)).toContain("Deployments and Actions read");
  });

  it("lets a demo incident query change history only on the local fixture", async () => {
    const { demoSources } = await import("./connectors");
    expect(demoSources([
      { id: "cloudwatch", endpoint: "http://127.0.0.1:8131" },
      { id: "github", endpoint: "http://127.0.0.1:8135" },
      { id: "argocd", endpoint: "https://argocd.example.com" },
    ])).toEqual(["cloudwatch", "github"]);
  });
});

describe("v0.14 trace helpers", () => {
  it("labels trace queries by spans and traces read, and an empty one as no matching trace", async () => {
    const { NO_MATCHING_TRACE_LABEL, isTraceSource, queryErrorHint, signalLabel, traceScope } = await import("./connectors");
    expect(isTraceSource({ id: "tempo" })).toBe(true);
    expect(isTraceSource({ id: "jaeger" })).toBe(true);
    expect(isTraceSource({ id: "datadog" })).toBe(false);
    expect(signalLabel("span", "tempo")).toBe("Traces");
    expect(signalLabel("span", "datadog")).toBe("APM spans");
    expect(queryStatusLabel({ status: "ok", connector: "tempo", returned: 92, error: null,
      traces: { traces_read: 20 } })).toBe("92 spans in 20 traces");
    expect(queryStatusLabel({ status: "ok", connector: "jaeger", returned: 1, error: null })).toBe("1 span");
    expect(queryStatusLabel({ status: "empty", connector: "jaeger", returned: 0, error: null }))
      .toBe(NO_MATCHING_TRACE_LABEL);
    expect(traceScope({ traces: { matching_traces: 20, traces_read: 20, max_traces: 20, max_spans: 500,
      slow_span_ms: 1000, partial_spans: 2 } }))
      .toBe("20 of 20 matching traces read · ≤ 20 traces, 500 spans · slow ≥ 1000 ms · 2 spans with a missing parent");
    expect(traceScope({ traces: { matching_traces: 20, traces_read: 20, max_traces: 20, max_spans: 500,
      sample_from: "2026-11-12T09:14:01.25Z", sample_to: "2026-11-12T09:45:59.954Z", anchored_at: "2026-11-12T09:16:00Z",
      read_before_incident: 9 } }))
      .toBe("20 of 20 matching traces read · ≤ 20 traces, 500 spans · traces from 09:14 to 09:45 UTC · 9 up to the incident time");
    expect(traceScope({ traces: null })).toBe("");
    expect(queryErrorHint({ connector: "tempo", error: { kind: "auth_error", message: "x" } } as never))
      .toContain("TEMPO_TENANT_ID");
    expect(queryErrorHint({ connector: "jaeger", error: { kind: "not_found", message: "x" } } as never))
      .toContain("api_v3");
  });

  it("lets a demo incident query traces only on a local container or fixture", async () => {
    const { demoSources } = await import("./connectors");
    expect(demoSources([
      { id: "loki", endpoint: "http://127.0.0.1:3310" },
      { id: "tempo", endpoint: "http://127.0.0.1:3320" },
      { id: "jaeger", endpoint: "https://jaeger.example.com" },
    ])).toEqual(["loki", "tempo"]);
  });
});

describe("local demo incident shortcut", () => {
  it("is offered only for the local Loki demo setup, never for a real Loki or Prometheus", async () => {
    const { isLocalDemoSetup } = await import("./connectors");
    const loki = { id: "loki", configured: true, endpoint: "http://127.0.0.1:3310", tenant: "opspilot-demo" } as const;
    expect(isLocalDemoSetup([loki])).toBe(true);
    expect(isLocalDemoSetup([{ ...loki, endpoint: "http://localhost:3310" }])).toBe(true);
    expect(isLocalDemoSetup([{ ...loki, endpoint: "https://loki.client.example" }])).toBe(false);
    expect(isLocalDemoSetup([{ ...loki, tenant: "client-prod" }])).toBe(false);
    expect(isLocalDemoSetup([{ ...loki, tenant: null }])).toBe(false);
    expect(isLocalDemoSetup([{ ...loki, configured: false }])).toBe(false);
    expect(isLocalDemoSetup([{ id: "prometheus", configured: true, endpoint: "http://127.0.0.1:9390", tenant: null }])).toBe(false);
  });

  it("v0.14: is offered through the local Grafana's provisioned Loki datasource, never a remote Grafana", async () => {
    const { isLocalDemoSetup } = await import("./connectors");
    const via = { kind: "grafana", grafana: "http://127.0.0.1:3330", datasource_uid: "opspilot-loki", datasource_type: "loki" } as const;
    const loki = { id: "loki", configured: true, endpoint: "http://127.0.0.1:3330/api/datasources/proxy/uid/opspilot-loki", tenant: null, via } as const;
    expect(isLocalDemoSetup([loki])).toBe(true);
    expect(isLocalDemoSetup([{ ...loki, endpoint: "https://grafana.example.com/api/datasources/proxy/uid/opspilot-loki" }])).toBe(false);
    expect(isLocalDemoSetup([{ ...loki, via: { ...via, datasource_uid: "prod-loki" } }])).toBe(false);
  });
});

describe("Grafana proxy mode (v0.14)", () => {
  it("labels the route of a connector or a query, and nothing for a direct connection", async () => {
    const { viaLabel } = await import("./connectors");
    expect(viaLabel({ via: { kind: "grafana", datasource_uid: "opspilot-tempo" } })).toBe("through Grafana · datasource opspilot-tempo");
    expect(viaLabel({ via: null })).toBe("");
    expect(viaLabel({})).toBe("");
  });
});

describe("customOrigin (v0.15)", () => {
  it("names a plugin's entry point and package", () => {
    expect(customOrigin({ source: "plugin", verified: false, entry_point: "elasticsearch", package: "opspilot-elasticsearch", version: "0.1.0" }))
      .toBe("plugin elasticsearch from opspilot-elasticsearch 0.1.0");
    expect(customOrigin({ source: "plugin", verified: false })).toBe("plugin from an installed package");
  });
  it("names a declarative adapter's file", () => {
    expect(customOrigin({ source: "declarative", verified: false, file: "example.yaml" }))
      .toBe("declarative adapter from example.yaml");
  });
});
