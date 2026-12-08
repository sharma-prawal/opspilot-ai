import { SignalIcon } from "./brand";
import { Badge, Card } from "./ui";

/** Product capability catalog, not connection health. Planned rows have no implemented signals. */
export function IntegrationMatrix() {
  const rows = [
    {
      name: "Simulator",
      icon: "simulator",
      signals: "Logs · metrics · changes · dependencies",
      state: "Implemented",
      access: "Sandbox actions with approval",
      auth: "Operator session",
    },
    {
      name: "File uploads",
      icon: "upload",
      signals: "Logs · metrics · traces · events",
      state: "Implemented",
      access: "Read-only",
      auth: "Operator session",
    },
    {
      name: "Grafana Loki",
      icon: "logs",
      signals: "Logs",
      state: "Implemented",
      access: "Read-only GET",
      auth: "Bearer / basic / none",
    },
    {
      name: "Prometheus",
      icon: "metrics",
      signals: "Metrics",
      state: "Implemented",
      access: "Read-only GET",
      auth: "Bearer / basic / none",
    },
    {
      name: "Datadog",
      icon: "connector",
      signals: "Logs · metrics · APM spans",
      state: "Implemented",
      access: "Read-only (allowlisted query POSTs)",
      auth: "API key + application key",
    },
    {
      name: "Azure Monitor",
      icon: "connector",
      signals: "Traces · exceptions · requests/dependencies · KQL metrics",
      state: "Implemented",
      access: "Read-only (one workspace query POST)",
      auth: "Entra service principal / managed identity / Azure CLI",
    },
    {
      name: "AWS CloudWatch",
      icon: "connector",
      signals: "Logs Insights events · resource & custom metrics",
      state: "Implemented",
      access: "Read-only (Logs Insights queries, GetMetricData)",
      auth: "AWS profile / workload role / access keys",
    },
    {
      name: "Grafana Tempo · Jaeger",
      icon: "traces",
      signals: "Distributed traces (error and slow spans with their whole traces)",
      state: "Implemented",
      access: "Read-only GET (built-in TraceQL / api_v3 search, trace by ID)",
      auth: "Bearer / basic / none (Tempo tenant header)",
    },
    {
      name: "Grafana datasource proxy",
      icon: "metrics",
      signals: "Loki, Prometheus, Tempo and Jaeger through one Grafana",
      state: "Implemented",
      access: "Read-only GET below /api/datasources/proxy/uid/<configured UID>",
      auth: "Grafana service-account token (Viewer)",
    },
    {
      name: "GitHub · Argo CD",
      icon: "connector",
      signals: "Change history (deployments · workflow runs · syncs)",
      state: "Implemented",
      access: "Read-only GET (mapped repositories / applications)",
      auth: "Fine-grained token / Argo CD account token",
    },
    {
      name: "Custom adapters (plugin · declarative JSON)",
      icon: "connector",
      signals: "Logs · metrics · spans, as the adapter declares",
      state: "Custom · unverified",
      access: "Read-only, checked by OpsPilot's guard; a plugin runs in the API process",
      auth: "The adapter's own settings (variables with its prefix)",
    },
    {
      name: "Elasticsearch · OpenSearch (example plugin)",
      icon: "logs",
      signals: "Logs · log-derived error counts and volume",
      state: "Custom · unverified",
      access: "Read-only (_search; Elasticsearch privilege check)",
      auth: "API key (Elasticsearch) / basic / none",
    },
    {
      name: "Prometheus Alertmanager (inbound webhook)",
      icon: "connector",
      signals: "Alerts → inbox; optional snapshot incident and investigation",
      state: "Implemented",
      access: "Receives only; snapshots use the routing file's templates, never the alert's",
      auth: "Separate webhook bearer token",
    },
    {
      name: "PagerDuty · Opsgenie",
      icon: "connector",
      signals: "—",
      state: "Planned",
      access: "—",
      auth: "Signature (HMAC-SHA256) / header token",
    },
  ] as const;
  return (
    <Card title="Connector capabilities">
      <div
        className="overflow-x-auto"
        tabIndex={0}
        aria-label="Scrollable integration capability comparison"
      >
        <table className="capability-table">
          <caption className="sr-only">
            Implemented capabilities and planned providers. Connection health is
            tested separately below.
          </caption>
          <thead>
            <tr>
              <th scope="col">Source</th>
              <th scope="col">Signals</th>
              <th scope="col">Availability</th>
              <th scope="col">Access</th>
              <th scope="col">Authentication</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.name}>
                <td>
                  <span className="provider-name">
                    <span className="provider-icon">
                      <SignalIcon name={r.icon} />
                    </span>
                    {r.name}
                  </span>
                </td>
                <td>{r.signals}</td>
                <td>
                  <Badge
                    tone={r.state === "Implemented" ? "success" : r.state === "Custom · unverified" ? "warn" : "neutral"}
                  >
                    {r.state}
                  </Badge>
                </td>
                <td>{r.access}</td>
                <td>{r.auth}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-3 text-xs text-muted">
        Catalog availability is separate from connection health. Provider icons
        indicate capability, not official trademarks. Planned adapters cannot
        collect evidence.
      </p>
    </Card>
  );
}
