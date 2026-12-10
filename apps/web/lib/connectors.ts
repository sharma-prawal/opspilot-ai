// Client helpers for connected observability (v0.6; Datadog v0.9; Azure Monitor v0.10; AWS CloudWatch v0.11; GitHub and
// Argo CD change history v0.13; Tempo and Jaeger traces v0.14). The API validates everything again.
import type {
  ChartSeries, ConnectionState, ConnectorId, ConnectorInfo, CustomOrigin, QueryProvenance, QueryTemplate, SignalState, TelemetrySignal,
} from "./types";

/** The synthetic incident served by `make telemetry-up` (scripts/generate_telemetry.py). */
export const DEMO_CONNECTED = {
  title: "Checkout payments failing",
  description:
    "Checkout error-rate alert fired at 09:16 UTC; customers report payment errors. (Synthetic telemetry from the local Loki/Prometheus/Tempo/Jaeger test setup.)",
  service: "checkout-api",
  affected: "payment-service",
  severity: "SEV2",
  time: "2026-11-12T09:16",
  /** The only source(s) holding this incident: loading it selects just these. v0.14: Tempo and Jaeger hold the same
   * story as traces (the same trace IDs as the log lines); unconfigured ones are skipped. */
  sources: ["loki", "prometheus", "tempo", "jaeger"] as ConnectorId[],
};

/** The incident of the synthetic Datadog fixture (scripts/datadog_fixture.py, `make datadog-fixture`). */
export const DEMO_DATADOG = {
  title: "Orders failing with 504s",
  description:
    "orders-api 5xx alert fired at 14:05 UTC; customers cannot place orders. (Synthetic Datadog fixture data, not a real organization.)",
  service: "orders-api",
  affected: "inventory-service",
  severity: "SEV2",
  time: "2026-11-15T14:05",
  /** The only source(s) holding this incident: loading it selects just these. */
  sources: ["datadog"] as ConnectorId[],
};

/** The incident of the synthetic Azure Monitor fixture (scripts/azure_monitor_fixture.py, `make azure-fixture`). */
export const DEMO_AZURE = {
  title: "Orders failing with 502s",
  description:
    "orders-api failed-request alert fired at 10:35 UTC; checkout cannot complete payments. (Synthetic Azure Monitor fixture data, not a real workspace.)",
  service: "orders-api",
  affected: "payment-service, inventory-service",
  severity: "SEV2",
  time: "2026-11-16T10:35",
  /** The only source(s) holding this incident: loading it selects just these. */
  sources: ["azure_monitor"] as ConnectorId[],
};

/** The incident of the synthetic AWS CloudWatch fixture (scripts/cloudwatch_fixture.py, `make cloudwatch-fixture`). */
export const DEMO_CLOUDWATCH = {
  title: "Checkout failing: inventory timeouts",
  description:
    "api-gateway 5xx alarm fired at 14:12 UTC; checkout cannot reserve stock. (Synthetic AWS CloudWatch fixture data, not a real AWS account.)",
  service: "inventory-service",
  affected: "checkout-service, api-gateway",
  severity: "SEV2",
  time: "2026-11-18T14:12",
  /** The only source(s) holding this incident: loading it selects just these. v0.13: the synthetic GitHub and Argo CD
   * fixture (`make change-fixture`) holds the change history of the same story; unconfigured ones are skipped. */
  sources: ["cloudwatch", "github", "argocd", "kubernetes"] as ConnectorId[],
};

/** Loki tenant of the local demo setup (`make telemetry-up`, TELEMETRY_DEMO_TENANT). */
export const LOCAL_DEMO_TENANT = "opspilot-demo";

/**
 * True only for the local demo setup: Loki on a loopback address with the demo tenant. Its incident exists nowhere
 * else, so the "Use the local demo incident" shortcut is not offered against a real Loki or Prometheus.
 */
/** v0.14: the Loki datasource UID provisioned by infra/telemetry/grafana/datasources.yaml. */
export const LOCAL_DEMO_GRAFANA_LOKI_UID = "opspilot-loki";

export function isLocalDemoSetup(
  connectors: Pick<ConnectorInfo, "id" | "configured" | "endpoint" | "tenant" | "via">[],
): boolean {
  return connectors.some(
    (c) => c.id === "loki" && c.configured && isLoopbackUrl(c.endpoint)
      // direct: the demo tenant; v0.14 through the local Grafana of `make telemetry-up`: its provisioned datasource
      && (c.tenant === LOCAL_DEMO_TENANT || c.via?.datasource_uid === LOCAL_DEMO_GRAFANA_LOKI_UID),
  );
}

/** True for a loopback URL (a local fixture or container), never for a real service. */
export function isLoopbackUrl(endpoint: string | undefined | null): boolean {
  if (!endpoint) return false;
  try {
    const host = new URL(endpoint).hostname;
    return host === "127.0.0.1" || host === "localhost" || host === "[::1]" || host === "::1";
  } catch {
    return false;
  }
}

/**
 * Sources a synthetic demo incident may query: change-history and trace connectors only when they point at a local
 * fixture or container, so a demo incident never sends its fictional services to a real GitHub, Argo CD, Tempo or
 * Jaeger.
 */
export function demoSources(connectors: Pick<ConnectorInfo, "id" | "endpoint">[]): ConnectorId[] {
  return connectors
    .filter((c) => !(CHANGE_CONNECTORS.includes(c.id) || TRACE_CONNECTORS.includes(c.id)) || isLoopbackUrl(c.endpoint))
    .map((c) => c.id);
}

/**
 * Which configured sources a demo incident should query: only the ones that hold it. Each local setup tells its own
 * incident on its own date, so querying the others adds only empty or unrelated results (and, with every default
 * template ticked, exceeds the per-snapshot query limit).
 */
export function demoSelection(
  demo: { sources: ConnectorId[] }, configured: ConnectorId[],
): Partial<Record<ConnectorId, boolean>> {
  return Object.fromEntries(configured.map((id) => [id, demo.sources.includes(id)]));
}

/**
 * v0.9: service names for connected telemetry are kept exactly (trimmed, lower-cased), never rewritten into another
 * name: Datadog service tags may contain '.' and '_' (billing.worker_v2). Loki/Prometheus still accept slugs only and
 * the API says so. The API validates and escapes again.
 */
export const CONNECTED_SERVICE_PATTERN = /^[a-z][a-z0-9._-]{1,62}$/;

export function connectedService(raw: string): string | null {
  const s = raw.trim().toLowerCase();
  return CONNECTED_SERVICE_PATTERN.test(s) ? s : null;
}

export function parseConnectedServices(raw: string): { services: string[]; invalid: string[] } {
  const services: string[] = [];
  const invalid: string[] = [];
  for (const p of raw.split(/[,\s]+/).map((x) => x.trim()).filter(Boolean)) {
    const s = connectedService(p);
    if (!s) invalid.push(p);
    else if (!services.includes(s)) services.push(s);
  }
  return { services, invalid };
}

export const SIGNAL_LABEL: Record<TelemetrySignal, string> = {
  log: "Logs", metric: "Metrics", span: "APM spans", event: "Change history",
};

/** v0.13: connectors that return change history (what changed). v0.21: Kubernetes also returns the cluster's state
 * (Warning events, container restarts) as log records. */
export const CHANGE_CONNECTORS: ConnectorId[] = ["github", "argocd", "kubernetes"];

export function isChangeSource(c: Pick<ConnectorInfo, "id">): boolean {
  return CHANGE_CONNECTORS.includes(c.id);
}

/** What a change source is mapped to: [label, names] (repositories, Argo CD applications or Kubernetes Deployments). */
export function changeTargets(
  c: Pick<ConnectorInfo, "id" | "repositories" | "applications" | "deployments">,
): [string, string[]] {
  if (c.id === "github") return ["repositories", c.repositories ?? []];
  if (c.id === "kubernetes") return ["Deployments", c.deployments ?? []];
  return ["applications", c.applications ?? []];
}

/** v0.14: connectors that read distributed traces (whole traces of the requests that matched a template). */
export const TRACE_CONNECTORS: ConnectorId[] = ["tempo", "jaeger"];

export function isTraceSource(c: Pick<ConnectorInfo, "id">): boolean {
  return TRACE_CONNECTORS.includes(c.id);
}

/** Signal names per provider: Azure Monitor's span signal is Application Insights requests and dependencies. */
export function signalLabel(sig: TelemetrySignal, connector?: ConnectorId | string): string {
  if (connector === "azure_monitor" && sig !== "event") {
    return { log: "Traces & exceptions", metric: "KQL metrics", span: "Requests & dependencies" }[sig];
  }
  if (connector === "cloudwatch" && sig !== "event") {
    return { log: "Logs Insights events", metric: "CloudWatch metrics", span: "Traces" }[sig];
  }
  if ((connector === "tempo" || connector === "jaeger") && sig === "span") return "Traces";
  if (connector === "github" && sig === "event") return "Deployments & workflow runs";
  if (connector === "argocd" && sig === "event") return "Sync history";
  if (connector === "kubernetes") return sig === "event" ? "Rollout history" : "Warning events & restarts";
  return SIGNAL_LABEL[sig];
}

/** Table availability from a connection test (v0.10 Azure Monitor). */
export const TABLE_STATE: Record<SignalState, { label: string; tone: "success" | "danger" | "warn" | "neutral" }> = {
  ok: { label: "present", tone: "success" },
  permission_denied: { label: "access denied", tone: "danger" },
  unsupported: { label: "not in workspace", tone: "neutral" },
  rate_limited: { label: "throttled", tone: "warn" },
  unavailable: { label: "unavailable", tone: "warn" },
  error: { label: "error", tone: "danger" },
};

/** Signals a connector can return (v0.6 connectors have exactly one). */
export function signalsOf(c: ConnectorInfo): TelemetrySignal[] {
  return c.signals?.length ? c.signals : [c.signal];
}

/** The signal a template returns. */
export function templateSignal(t: QueryTemplate): TelemetrySignal {
  return t.signal ?? (t.connector === "loki" ? "log" : "metric");
}

export const SIGNAL_STATE: Record<SignalState, { label: string; tone: "success" | "danger" | "warn" | "neutral" }> = {
  ok: { label: "readable", tone: "success" },
  permission_denied: { label: "permission missing", tone: "danger" },
  unsupported: { label: "not available", tone: "neutral" },
  rate_limited: { label: "rate-limited", tone: "warn" },
  unavailable: { label: "unavailable", tone: "warn" },
  error: { label: "error", tone: "danger" },
};

/**
 * Splits a series into runs of consecutive points: a gap longer than 1.5 steps (a missing value the provider did not
 * return) ends a run, so a chart draws a break there instead of a line across missing data.
 */
export function seriesRuns(s: ChartSeries): [number, number][][] {
  const step = (s.step_seconds ?? 60) * 1000;
  const runs: [number, number][][] = [];
  let last = -Infinity;
  for (const [ts, v] of s.points) {
    const t = Date.parse(ts);
    if (!Number.isFinite(t) || !Number.isFinite(v)) continue;
    if (t - last > step * 1.5 || !runs.length) runs.push([]);
    runs[runs.length - 1].push([t, v]);
    last = t;
  }
  return runs;
}

/** A datetime-local value (read as UTC) as an ISO timestamp, or null. */
export function utcIso(local: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(local)) return null;
  return `${local.length === 16 ? `${local}:00` : local}Z`;
}

/** datetime-local value (UTC) shifted by minutes. */
export function shiftLocal(local: string, minutes: number): string {
  const iso = utcIso(local);
  if (!iso) return "";
  return new Date(Date.parse(iso) + minutes * 60_000).toISOString().slice(0, 16);
}

/** The analysis window for an incident time: 3 h before to 30 min after (what the investigation examines). */
export function defaultWindow(local: string): { start: string; end: string } {
  return { start: shiftLocal(local, -180), end: shiftLocal(local, 30) };
}

export function windowProblem(start: string, end: string, maxHours: number): string | null {
  const s = utcIso(start), e = utcIso(end);
  if (!s || !e) return "Enter the window start and end.";
  const hours = (Date.parse(e) - Date.parse(s)) / 3_600_000;
  if (hours <= 0) return "The window end must be after its start.";
  if (hours > maxHours) return `The window is ${hours.toFixed(1)} h; at most ${maxHours} h.`;
  if (Date.parse(e) > Date.now() + 5 * 60_000) return "The window ends in the future.";
  return null;
}

export const STATE_LABEL: Record<ConnectionState, { label: string; tone: "success" | "danger" | "warn" | "neutral" }> = {
  ok: { label: "Connected", tone: "success" },
  partial: { label: "Partly readable", tone: "warn" },
  auth_error: { label: "Authentication failed", tone: "danger" },
  permission_denied: { label: "Permission missing", tone: "danger" },
  rate_limited: { label: "Rate-limited", tone: "warn" },
  unavailable: { label: "Unavailable", tone: "warn" },
  error: { label: "Error", tone: "danger" },
  not_configured: { label: "Not configured", tone: "neutral" },
};

/** User-facing explanation for a failed query, by error kind. */
/** v0.10: an empty Azure Monitor answer cannot be told apart from data the identity may not read (restricted tables
 * answer with zero rows), so it is never shown as "no data". */
export const AZURE_EMPTY_LABEL = "no accessible records";

/** v0.11: a CloudWatch template selected for a service without that resource mapped is never sent to AWS. */
export const NOT_QUERIED_LABEL = "not queried (no mapping)";

/** v0.13: an empty change-history query means nothing was recorded in that source, not that nothing changed. */
export const NO_CHANGE_RECORDED_LABEL = "no change recorded";

/** True when nothing was sent for this query (its service or resource has no mapping). */
export function notQueried(q: Partial<Pick<QueryProvenance, "aws" | "changes">>): boolean {
  return Boolean(q.aws?.not_queried || q.changes?.not_queried);
}

/** v0.14: an empty trace query means no request matched the template in the window, not that nothing failed. */
export const NO_MATCHING_TRACE_LABEL = "no matching trace";

export function queryStatusLabel(
  q: Pick<QueryProvenance, "status" | "connector" | "returned" | "error">
    & Partial<Pick<QueryProvenance, "aws" | "truncated" | "changes" | "traces" | "signal">>,
): string {
  if (q.status === "error" && notQueried(q)) return NOT_QUERIED_LABEL;
  if (q.status === "error") return q.error?.kind.replace("_", " ") ?? "error";
  if (q.connector === "cloudwatch" && q.aws?.partial) return `${q.returned} records (partial)`;
  if (TRACE_CONNECTORS.includes(q.connector)) {
    if (q.status === "empty") return NO_MATCHING_TRACE_LABEL;
    const n = q.traces?.traces_read;
    return `${q.returned} span${q.returned === 1 ? "" : "s"}${typeof n === "number" ? ` in ${n} trace${n === 1 ? "" : "s"}` : ""}`;
  }
  const change = CHANGE_CONNECTORS.includes(q.connector) && (q.signal ?? "event") === "event";
  if (q.status === "empty") {
    return q.connector === "azure_monitor" ? AZURE_EMPTY_LABEL : change ? NO_CHANGE_RECORDED_LABEL : "no data";
  }
  return change ? `${q.returned} change record${q.returned === 1 ? "" : "s"}${q.truncated ? " (truncated)" : ""}` : `${q.returned} records`;
}

/** v0.13: where a change-history query looked: repository with environments or workflows, or Argo CD applications. */
export function changeScope(q: Pick<QueryProvenance, "changes">): string {
  const c = q.changes;
  if (!c) return "";
  const parts = [
    c.repository, ...(c.environments ?? []), ...(c.workflows ?? []), ...(c.applications ?? []),
    ...(c.namespace ? (c.deployments ?? []).map((d) => `${c.namespace}/${d}`) : []),
  ];
  const scope = parts.filter(Boolean).join(" · ");
  return `${scope || "not mapped"}${typeof c.lookback_hours === "number" ? ` · look-back ${c.lookback_hours} h` : ""}`;
}

/** v0.14: how much of the matching traffic a trace query read, and the limits that bounded it. */
/** v0.14 Grafana proxy mode: "through Grafana · datasource <uid>", or "" for a direct connection. */
export function viaLabel(x: { via?: { kind: string; datasource_uid: string } | null }): string {
  return x.via?.kind === "grafana" ? `through Grafana · datasource ${x.via.datasource_uid}` : "";
}

export function traceScope(q: Pick<QueryProvenance, "traces">): string {
  const t = q.traces;
  if (!t) return "";
  const read = `${t.traces_read ?? 0} of ${t.matching_traces ?? 0} matching trace${t.matching_traces === 1 ? "" : "s"} read`;
  const limits = `≤ ${t.max_traces ?? "?"} traces, ${t.max_spans ?? "?"} spans`;
  const slow = typeof t.slow_span_ms === "number" ? ` · slow ≥ ${t.slow_span_ms} ms` : "";
  const partial = t.partial_spans ? ` · ${t.partial_spans} span${t.partial_spans === 1 ? "" : "s"} with a missing parent` : "";
  const hhmm = (iso: string) => iso.slice(11, 16);
  const span = t.sample_from && t.sample_to ? ` · traces from ${hhmm(t.sample_from)} to ${hhmm(t.sample_to)} UTC` : "";
  const anchor = t.anchored_at ? ` · ${t.read_before_incident ?? 0} up to the incident time` : "";
  return `${read} · ${limits}${slow}${partial}${span}${anchor}`;
}

export function queryErrorHint(q: QueryProvenance): string {
  switch (q.error?.kind) {
    case "auth_error": return q.connector === "tempo"
      ? "Tempo rejected the request: check TEMPO_BEARER_TOKEN or TEMPO_USERNAME/TEMPO_PASSWORD, and TEMPO_TENANT_ID for a multi-tenant Tempo."
      : q.connector === "jaeger"
        ? "Jaeger rejected the request: check JAEGER_BEARER_TOKEN or JAEGER_USERNAME/JAEGER_PASSWORD (the proxy in front of the query service)."
        : q.connector === "github"
      ? "GitHub rejected the token: check GITHUB_CHANGES_TOKEN (a fine-grained, read-only token) in the API settings."
      : q.connector === "argocd"
        ? "Argo CD rejected the token: check ARGOCD_TOKEN (an account limited to applications, get) in the API settings."
        : q.connector === "kubernetes"
          ? "The Kubernetes API rejected the token: check KUBERNETES_TOKEN (a read-only service account) in the API settings."
        : "Authentication failed: check the read-only credentials or tenant in the API settings.";
    case "permission_denied": return q.connector === "azure_monitor"
      ? "The identity may not query this workspace: assign Log Analytics Data Reader on it."
      : q.connector === "cloudwatch"
        ? "AWS denied the read: grant the action shown (logs:StartQuery/GetQueryResults on the log group, or cloudwatch:GetMetricData) to the read-only role."
        : q.connector === "github"
          ? "GitHub refused the read: give the token Deployments and Actions read access to this repository (or wait for the rate limit)."
          : q.connector === "argocd"
            ? "Argo CD refused the read: allow the token's role applications, get on this application."
            : q.connector === "kubernetes"
              ? "Kubernetes refused the read: bind the service account to a Role in this namespace with get on deployments and list on replicasets, events and pods."
            : "The credentials were accepted but may not read this product: grant the read permission shown.";
    case "not_configured": return q.connector === "cloudwatch"
      ? "Not sent to AWS: map this resource for the service in CLOUDWATCH_RESOURCES_FILE to collect it."
      : CHANGE_CONNECTORS.includes(q.connector)
        ? `Not queried: ${q.error?.message ?? "map this service in CHANGE_SOURCES_FILE"}. Its ${(q.signal ?? "event") === "event" ? "change history" : "Kubernetes state"} stays unknown.`
        : q.error?.message ?? "";
    case "unsupported": return q.connector === "azure_monitor"
      ? "This table is not in the workspace, so this signal stays unknown for the service."
      : "This product is not available for the account or site.";
    case "not_found": return q.connector === "tempo"
      ? "Tempo's API was not found: TEMPO_URL must point at Tempo's HTTP API (port 3200 by default), not at Grafana."
      : q.connector === "jaeger"
        ? "Jaeger's api_v3 was not found: JAEGER_URL must point at the Jaeger v2 query service (port 16686), not at a collector."
        : q.connector === "cloudwatch"
      ? "The log group does not exist in this region and account: check the mapping and CLOUDWATCH_REGION."
      : q.connector === "github"
        ? "The repository or workflow was not found (or the token cannot see it): check CHANGE_SOURCES_FILE."
        : q.connector === "argocd"
          ? "The application was not found (or the token's project cannot see it): check CHANGE_SOURCES_FILE."
          : q.connector === "kubernetes"
            ? "The namespace or Deployment was not found: check the kubernetes mapping in CHANGE_SOURCES_FILE."
      : "The workspace or API path was not found: check the configured identifier.";
    case "rate_limited": return "The provider rate-limited the query; retry later or select fewer templates or services.";
    case "unavailable": case "timeout": return q.connector === "cloudwatch"
      ? "The Logs Insights query did not complete (timed out, cancelled or AWS unavailable); OpsPilot stopped its own query. Narrow the window."
      : "The backend is unavailable or did not answer in time.";
    case "query_error": return "The backend rejected the template's query: it may not fit this backend's metric names.";
    case "redirect_refused": return "The backend redirected; point the URL at the API itself.";
    case "response_too_large": return "The answer was too large: narrow the window.";
    default: return q.error?.message ?? "";
  }
}

/** Where a custom adapter comes from: package and entry point for a plugin, the file for a declarative adapter. */
export function customOrigin(o: CustomOrigin): string {
  if (o.source === "declarative") return `declarative adapter from ${o.file ?? "the adapters file"}`;
  const pkg = o.package ? `${o.package}${o.version ? ` ${o.version}` : ""}` : "an installed package";
  return o.entry_point ? `plugin ${o.entry_point} from ${pkg}` : `plugin from ${pkg}`;
}
