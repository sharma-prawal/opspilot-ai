"use client";

import Link from "next/link";
import { useState } from "react";
import { fillModels, useActiveModels } from "@/lib/models";
import { IntegrationMatrix } from "@/components/integration-matrix";
import { ConnectorsPanel } from "@/components/connectors-panel";
import { Badge, Button, Card, CodeBlock, PageHeader } from "@/components/ui";

type UsageMode = "all" | "demo" | "offline" | "connected";
type Category =
  | "all"
  | "metrics"
  | "logs"
  | "traces"
  | "changes"
  | "dependencies"
  | "knowledge"
  | "alerting";

type Status = "implemented" | "requires_adapter" | "planned";

interface IntegrationItem {
  id: string;
  name: string;
  category: Category;
  mode: "demo" | "offline" | "connected";
  status: Status;
  tagline: string;
  evidenceContributed: string[];
  prerequisites: string[];
  configuration: string;
  exampleQuery: {
    language: string;
    code: string;
  };
  normalization: string;
  troubleshooting: string[];
  targetNode: string;
}

const INTEGRATIONS: IntegrationItem[] = [
  // Demo Mode
  {
    id: "demo-simulator",
    name: "Synthetic Incident Simulator",
    category: "metrics",
    mode: "demo",
    status: "implemented",
    tagline:
      "Deterministic fault generation across 6 published production-like scenarios.",
    evidenceContributed: [
      "Time-series metrics (HTTP 5xx ratios, p95 latency, queue depths, pool utilization)",
      "Structured application error logs and exception stack traces",
      "Git deployment commits, author signatures, and configuration changes",
      "Dependency topology graphs and datastore connection saturation",
    ],
    prerequisites: [
      "PostgreSQL 17 + pgvector container running on port 5433",
      "Local Ollama running the configured {LLM_MODEL} and {EMBEDDING_MODEL}",
      "Database migrations applied to head (0011)",
    ],
    configuration:
      "Built-in: POST /api/v1/incidents/simulate with scenario key (INC-001..003, NEG-001..003) or CLI uv run opspilot simulate.",
    exampleQuery: {
      language: "python",
      code: `# Invoked by MCP read server during investigation:
query_metrics(service="transaction-api", metric="http_requests_5xx_ratio", window="2026-11-03T13:45Z/14:15Z")
search_logs(service="transaction-api", limit=50)
list_recent_deployments(service="ledger-service")`,
    },
    normalization:
      "Persisted directly to ops.evidence with kind: telemetry, deployment, or config. Evaluates bidirectional excursion against baseline mean; computes temporal correlation score Δt against onset timestamp.",
    troubleshooting: [
      "Run make doctor to ensure sim schema and seed data are initialized.",
      "Verify container health with docker inspect -f '{{.State.Health.Status}}' opspilot-postgres.",
    ],
    targetNode: "Telemetry & Changes Agents",
  },

  // Offline / File Mode
  {
    id: "offline-runbooks",
    name: "Markdown & JSON Runbook Corpus",
    category: "knowledge",
    mode: "offline",
    status: "implemented",
    tagline:
      "Operational knowledge base ingested via pgvector hybrid reciprocal rank fusion.",
    evidenceContributed: [
      "Standard Operating Procedures (SOPs) and disaster recovery runbooks",
      "Historical postmortem documents and previous root-cause analyses",
      "Service architecture constraints and database capacity guidelines",
    ],
    prerequisites: [
      "Local Markdown (.md) or JSON (.json) documents in docs/ or knowledge/ directory",
      "YAML front-matter with title, doc_type (runbook, postmortem), services, and lifecycle_status",
    ],
    configuration:
      "Run uv run opspilot ingest (or make bootstrap). Incremental ingestion automatically hashes content via SHA-256 and skips unchanged files.",
    exampleQuery: {
      language: "markdown",
      code: `---
title: Schema Migration Rollback Procedure
doc_type: runbook
services: [ledger-service, transaction-api]
lifecycle_status: current
tags: [database, migration, postgres]
---
# Schema Migration Rollback
## Symptoms
UndefinedColumn errors on transaction-api following deployment.
## Verification
Confirm 5xx error ratio returns below baseline 0.1%.`,
    },
    normalization:
      "Chunked using heading-aware boundaries (220 words / 40 word overlap). Embedded via the configured local {EMBEDDING_MODEL}. Stored in kb.documents and kb.chunks with composite foreign key guards preventing revision drift.",
    troubleshooting: [
      "Re-index the corpus with uv run opspilot ingest --reindex.",
      "Verify chunk count on the /knowledge dashboard page.",
    ],
    targetNode: "Knowledge Agent (Hybrid RAG)",
  },
  {
    id: "offline-telemetry-dumps",
    name: "Uploaded Log, Metric & Event Files",
    category: "metrics",
    mode: "offline",
    status: "implemented",
    tagline:
      "Read-only analysis of your own sanitized .log/.txt, .json and .csv exports (v0.5, Analyze files page).",
    evidenceContributed: [
      "Application logs: timestamped text lines, JSON lines or JSON arrays (level, message, key=value attributes)",
      "Metric samples: CSV (one column per metric, or metric/value rows) and JSON objects with a metric name and value",
      "Change events: deployments, rollbacks, schema migrations, config changes and alerts (JSON or CSV)",
    ],
    prerequisites: [
      "Up to 5 files per incident, 5 MB each, 8 MB total, 50,000 records",
      "A timestamp on every record (ISO-8601 with or without offset, epoch, or web-server log format)",
      "A service per record, or a service declared for the file in the upload form",
    ],
    configuration:
      "Web: Analyze files (/incidents/new) → preview → create & analyze. API: POST /api/v1/incidents/upload/preview and /api/v1/incidents/upload (operator). Files are stored under UPLOAD_DIR; make uploads-purge removes old uploads.",
    exampleQuery: {
      language: "csv",
      code: `timestamp,service,http_5xx_ratio,p95_latency_ms,http_requests_per_min
2026-11-12T09:14:00.000Z,checkout-api,0.0035,182,431
2026-11-12T09:15:00.000Z,checkout-api,0.0491,654,409
# Each cell becomes a MetricRecord with source "service-metrics.csv:row N"`,
    },
    normalization:
      "Parsed by opspilot_shared.uploads into LogRecord / MetricRecord / EventRecord with source file:line, original timestamp and timezone, and service provenance. The file-backed evidence provider (server opspilot-uploaded-evidence) answers search_logs, query_metrics, list_recent_deployments and get_config_changes from them; live health, config, datastore and queue tools report 'not available'. Nothing is invented: rows without a timestamp or service are rejected and listed in the preview.",
    troubleshooting: [
      "Check the preview: rejected rows and their reasons are listed per file.",
      "Timestamps without an offset are read in the timezone chosen on the form and shown as 'assumed <zone>'.",
      "If the analysis finds nothing, the incident time may be outside the data: the window is 3 h before to 30 min after it.",
    ],
    targetNode: "Telemetry & Changes Agents (file-backed provider)",
  },
  {
    id: "offline-traces",
    name: "Uploaded Trace Exports (OTLP/JSON)",
    category: "traces",
    mode: "offline",
    status: "implemented",
    tagline:
      "Failing spans and observed service-to-service calls from OTLP/JSON or simple span JSON (v0.5).",
    evidenceContributed: [
      "Error spans as log-like evidence, naming the downstream service where the failure surfaced",
      "Observed caller → callee edges between services",
    ],
    prerequisites: [
      "OTLP/JSON (resourceSpans) or objects with trace_id, span_id, start time and duration or end time",
    ],
    configuration:
      "Upload the trace export with the other files on the Analyze files page; spans are normalized with their trace, span and parent IDs.",
    exampleQuery: {
      language: "json",
      code: `// OTLP/JSON span (inside resourceSpans[].scopeSpans[].spans[]):
{
  "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
  "spanId": "00f067aa0ba902b7",
  "name": "POST /v1/charges",
  "kind": 2,
  "startTimeUnixNano": "1794474900000000000",
  "endTimeUnixNano": "1794474902040000000",
  "status": {"code": 2, "message": "connection pool exhausted"}
}`,
    },
    normalization:
      "Error spans are served through search_logs with attributes upstream=<failing downstream service>, span_id and source_ref; get_service_dependencies returns edges observed in the traces (kind observed_call).",
    troubleshooting: [
      "Upload the spans of every service in the trace so parent/child links across services can be resolved.",
    ],
    targetNode: "Telemetry & Dependencies Agents (file-backed provider)",
  },

  // Connected Mode
  {
    id: "prometheus-connector",
    name: "Prometheus",
    category: "metrics",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only PromQL range queries from approved templates over the official HTTP API (v0.6).",
    evidenceContributed: [
      "Error ratio, p95 latency and request rate per service (built-in templates for http_requests_total / http_request_duration_seconds)",
      "Any gauge or rate an operator adds as a template (e.g. database pool in use)",
      "Every point keeps its Unix timestamp, unit, series labels and the query that returned it",
    ],
    prerequisites: [
      "Prometheus HTTP API reachable from the OpsPilot API (tested only with a local prom/prometheus:v3.5.0; remote, cloud and Mimir/Thanos endpoints not verified)",
      "Read-only access; a bearer token or basic auth if the API is protected (https unless loopback)",
      "A service label on your series (PROMETHEUS_SERVICE_LABEL, default service)",
    ],
    configuration:
      "Apply migration 0011 (make migrate). Set PROMETHEUS_URL (and optionally PROMETHEUS_BEARER_TOKEN or PROMETHEUS_USERNAME/PROMETHEUS_PASSWORD, PROMETHEUS_SERVICE_LABEL, TELEMETRY_TEMPLATES_FILE) in the API environment and restart it. Or, through Grafana (v0.14): GRAFANA_URL, GRAFANA_TOKEN (a Viewer service-account token) and GRAFANA_PROMETHEUS_UID instead of PROMETHEUS_URL and its credentials. Then Incidents → Connected telemetry. Local test setup with synthetic data: make telemetry-up (stop with make telemetry-down).",
    exampleQuery: {
      language: "promql",
      code: `# Built-in template http_5xx_ratio, rendered for one service ($selector, $rate):
sum(rate(http_requests_total{service="checkout-api",status=~"5.."}[5m]))
  / sum(rate(http_requests_total{service="checkout-api"}[5m]))
# GET /api/v1/query_range?query=...&start=<unix s>&end=<unix s>&step=45`,
    },
    normalization:
      "Each matrix point becomes a MetricRecord (metric name and unit from the template, ts_original as returned, labels kept) with source prometheus/<template>/<service>:point N. NaN/Inf points are skipped and counted, never filled in. The snapshot is stored with the incident and served by opspilot-connected-telemetry.",
    troubleshooting: [
      "Use Test connection on this page: it distinguishes authentication errors, unavailable backends and wrong URLs (404).",
      "A template that returns no data stays 'no data' in the preview: your metric names may differ; add a template in TELEMETRY_TEMPLATES_FILE.",
      "Redirects are refused: point PROMETHEUS_URL at the API itself (not a login page or a UI path).",
    ],
    targetNode: "Telemetry Agent (connected-telemetry snapshot)",
  },
  {
    id: "loki-connector",
    name: "Grafana Loki",
    category: "logs",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only LogQL log queries from approved templates over the official HTTP API (v0.6).",
    evidenceContributed: [
      "Error, warning and exception lines of each service in the window",
      "Start-up, shutdown, version and configuration lines (to spot changes)",
      "Every line keeps its nanosecond timestamp, stream labels, level and key=value attributes",
    ],
    prerequisites: [
      "Loki query API reachable from the OpsPilot API (tested only with a local grafana/loki:3.5.0; Grafana Cloud and remote endpoints not verified)",
      "LOKI_TENANT_ID (X-Scope-OrgID) for a multi-tenant Loki; read-only credentials if protected",
      "A service label on your streams (LOKI_SERVICE_LABEL, default service_name)",
    ],
    configuration:
      "Apply migration 0011 (make migrate). Set LOKI_URL (and optionally LOKI_TENANT_ID, LOKI_BEARER_TOKEN or LOKI_USERNAME/LOKI_PASSWORD, LOKI_SERVICE_LABEL) in the API environment and restart it. Or, through Grafana (v0.14): GRAFANA_URL, GRAFANA_TOKEN (a Viewer service-account token) and GRAFANA_LOKI_UID instead of LOKI_URL, LOKI_TENANT_ID and Loki credentials. Lines per query: TELEMETRY_MAX_LOG_LINES (default 2000). Local test setup: make telemetry-up / make telemetry-down.",
    exampleQuery: {
      language: "text",
      code: `// Built-in template errors_warnings, rendered for one service:
{service_name="payment-service"} |~ "(?i)(error|warn|exception|fail|timeout|refused|unavailable|panic|fatal)"
// GET /loki/api/v1/query_range?query=...&start=<ns>&end=<ns>&limit=2000&direction=backward`,
    },
    normalization:
      "Each line becomes a LogRecord (level from the line or stream labels, else inferred and flagged; credential-like values redacted) with source loki/<template>/<service>:entry N. When the line limit is reached the query is marked truncated.",
    troubleshooting: [
      "'no org id' (401) means the Loki is multi-tenant: set LOKI_TENANT_ID.",
      "Use 'Find services in this window' on the incident form to see the values of the service label.",
    ],
    targetNode: "Telemetry Agent (connected-telemetry snapshot)",
  },
  {
    id: "datadog-adapter",
    name: "Datadog",
    category: "metrics",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only logs, metrics and APM spans from approved templates over the official Datadog API (v0.9).",
    evidenceContributed: [
      "Error/warning and lifecycle logs per service (Log Management search, cursor-paginated with hard limits)",
      "APM trace metrics: 5xx ratio, trace error ratio, p95 latency and request rate (metrics timeseries query); every returned point, nulls left out",
      "Indexed APM error spans plus the other indexed spans of up to 10 of their traces: real parent/child links and dependencies, flagged partial when a parent was not indexed",
    ],
    prerequisites: [
      "A Datadog API key and an application key scoped to logs_read_data, timeseries_query and apm_read",
      "DATADOG_SITE set to one of the documented sites (datadoghq.com, us3/us5.datadoghq.com, datadoghq.eu, ap1/ap2/uk1.datadoghq.com, ddog-gov.com, us2.ddog-gov.com)",
      "Services tagged with service: (unified service tagging); names must be lower-case slugs to be queried",
    ],
    configuration:
      "Set DATADOG_ENABLED=true, DATADOG_SITE, DATADOG_API_KEY and DATADOG_APP_KEY in the API environment (backend only; never NEXT_PUBLIC_*), optionally DATADOG_ENV and DATADOG_LOG_INDEXES, and restart the API. Requests go only to https://api.<site>. Without an account, make datadog-fixture serves synthetic Datadog responses on 127.0.0.1 (DATADOG_LOCAL_API_URL, loopback only). Verified only against that synthetic fixture so far, not a live organization.",
    exampleQuery: {
      language: "bash",
      code: `# Built-in template http_5xx_ratio, rendered for one service:
a = sum:trace.http.request.hits.by_http_status{service:orders-api,http.status_class:5xx}.as_count()
b = sum:trace.http.request.hits{service:orders-api}.as_count()
formula: a / b
# POST /api/v2/query/timeseries  {"data": {"type": "timeseries_request", ...}}
# Logs: POST /api/v2/logs/events/search  ·  Spans: POST /api/v2/spans/events/search`,
    },
    normalization:
      "Logs become LogRecords (status → level, dd.trace_id kept, credential-like values redacted, source datadog/<template>/<service>:entry N); metric points become MetricRecords with the template's unit (null intervals skipped and counted); spans become SpanRecords with trace, span and parent IDs, duration, and status error only when Datadog flags it (otherwise unset). Change history is not collected (Datadog events are not queried) and stays unknown.",
    troubleshooting: [
      "Test connection validates the API key (GET /api/v1/validate), then probes logs, metrics and spans: 'permission missing' names the permission the application key needs.",
      "HTTP 429: OpsPilot retries at most twice when Datadog's X-RateLimit-Reset is 10 s or less, otherwise reports rate_limited. Span search allows 50 requests per minute per organization.",
      "APM metrics are named after the span of your integration (trace.flask.request, trace.express.request, …): override the templates in TELEMETRY_TEMPLATES_FILE.",
    ],
    targetNode: "Telemetry & Dependencies Agents (connected-telemetry snapshot)",
  },
  {
    id: "aws-cloudwatch",
    name: "AWS CloudWatch Logs & Metrics",
    category: "metrics",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only CloudWatch Logs Insights events and GetMetricData metrics for explicitly mapped log groups and resources in one commercial-partition region (v0.11).",
    evidenceContributed: [
      "Errors, warnings, timeouts/dependency failures, start-up/version/configuration lines and correlated failures from approved log groups (Logs Insights QL templates; JSON and plain-text logs)",
      "Log-based error counts per time bin (bins without matching events are absent, not zero)",
      "ALB target 5xx, request count, target response time p95 and unhealthy targets; ECS service CPU/memory; Lambda errors, invocations, duration p95 and throttles; up to 10 configured custom metrics per service — with the statistic, period, dimensions and AWS-documented unit",
    ],
    prerequisites: [
      "A read-only identity with logs:StartQuery, logs:GetQueryResults, logs:StopQuery (cleanup of OpsPilot's own queries), logs:DescribeLogGroups and cloudwatch:GetMetricData; no write, alarm, dashboard or infrastructure permission",
      "A resource mapping file (CLOUDWATCH_RESOURCES_FILE): each OpsPilot service's exact log groups and metric dimensions; nothing else can be queried",
      "One region of the AWS commercial partition (GovCloud, China and ISO partitions are not supported)",
    ],
    configuration:
      "Set CLOUDWATCH_ENABLED=true, CLOUDWATCH_REGION, CLOUDWATCH_RESOURCES_FILE and CLOUDWATCH_AUTH_MODE in the API environment (backend only; never NEXT_PUBLIC_*): profile with CLOUDWATCH_AWS_PROFILE (shared credentials, IAM Identity Center/SSO, credential_process or a profile role), instance_role (ECS task role, EKS Pod Identity/IRSA, EC2 instance profile) or access_keys (temporary keys preferred). Optional CLOUDWATCH_ROLE_ARN assumes one read-only role; optional CLOUDWATCH_ACCOUNT_ID blocks queries from another account. Restart the API. Requests go only to the regional logs/monitoring/sts endpoints; endpoint overrides are ignored. Without an AWS account, make cloudwatch-fixture serves synthetic API responses on 127.0.0.1. Verified only against that synthetic fixture so far, not a real AWS account.",
    exampleQuery: {
      language: "text",
      code: `// Built-in template cw_timeouts (Logs Insights QL), for one service's approved log groups:
fields @timestamp, @message, @logStream, @log, @requestId, requestId, traceId, correlationId
| filter @message like /(?i)(timeout|timed out|connection refused|pool exhausted|unavailable)/
| sort @timestamp desc
| limit 501
// StartQuery → GetQueryResults (bounded polling) → StopQuery only if OpsPilot's own query did not finish`,
    },
    normalization:
      "Log events become LogRecords (UTC timestamp as returned, level from structured fields or inferred and flagged, credential-like values redacted, log group, log stream, @ptr and correlation IDs kept, source cloudwatch/<template>/<service>:entry N). The service comes from the log-group mapping (or a recorded service_field), never from resource-name similarity. GetMetricData values become MetricRecords with namespace, metric, statistic, period and dimensions; periods without a datapoint stay absent. Queries record the query ID, final status, polls and scan statistics. Change history (CloudTrail, AWS Config) is not collected and stays unknown.",
    troubleshooting: [
      "Test connection checks the account (sts:GetCallerIdentity), whether each configured log group exists, runs one Logs Insights query over the last minute of each group and one GetMetricData probe: 'not found' and 'access denied' show per log group.",
      "AccessDeniedException: grant the action shown to the read-only role. LimitExceededException: the account's concurrent Logs Insights quota (shared with other users) is exhausted.",
      "An expired IAM Identity Center session is reported, never refreshed: run aws sso login --profile <profile> yourself.",
      "Logs Insights is billed by scanned volume: keep windows short and mappings narrow.",
    ],
    targetNode: "Telemetry & Dependencies Agents (connected-telemetry snapshot)",
  },
  {
    id: "azure-monitor",
    name: "Azure Monitor & Application Insights",
    category: "metrics",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only Application Insights traces, exceptions, requests and dependencies from one Log Analytics workspace, with KQL-derived metrics (v0.10).",
    evidenceContributed: [
      "Warning/error and lifecycle traces (AppTraces) and exceptions with type, message, problem ID and up to 10 stack frames (AppExceptions)",
      "KQL-derived series per time bin: request rate, failed-request ratio, HTTP 5xx ratio, p95 request duration, dependency failure ratio and p95 dependency duration (ItemCount-weighted; empty bins left out)",
      "Failed requests plus the requests and dependency calls of up to 10 of their operations (OperationId/ParentId): observed caller → callee links, flagged partial when a parent record is missing",
    ],
    prerequisites: [
      "Workspace-based Application Insights (data in a Log Analytics workspace) and that workspace's ID (a GUID)",
      "An identity with Log Analytics Data Reader (or Log Analytics Reader) on the workspace only; no Contributor or Owner role",
      "Services identified by their cloud role name (AppRoleName); names with spaces, ':' or '/' cannot be queried",
    ],
    configuration:
      "Set AZURE_MONITOR_ENABLED=true, AZURE_MONITOR_WORKSPACE_ID and AZURE_MONITOR_AUTH_MODE in the API environment (backend only; never NEXT_PUBLIC_*): service_principal with AZURE_TENANT_ID, AZURE_CLIENT_ID and AZURE_CLIENT_SECRET; managed_identity (optional AZURE_CLIENT_ID for a user-assigned identity); or azure_cli for development. Restart the API. Requests go only to https://api.loganalytics.azure.com (Azure public cloud). Without a subscription, make azure-fixture serves synthetic Logs API responses on 127.0.0.1. Verified only against that synthetic fixture so far, not a real workspace.",
    exampleQuery: {
      language: "text",
      code: `// Built-in template request_failure_ratio, rendered for one service:
AppRequests
| where AppRoleName =~ "orders-api"
| summarize value = todouble(sumif(ItemCount, Success == false)) / todouble(sum(ItemCount)),
    records = count(), items = sum(ItemCount) by bin(TimeGenerated, 60s)
| order by TimeGenerated asc
// POST /v1/workspaces/<workspace ID>/query  {"query": ..., "timespan": "<start>/<end>"}`,
    },
    normalization:
      "Traces and exceptions become LogRecords (SeverityLevel → level, OperationId kept, credential-like values redacted, exact AppRoleName kept, source azure_monitor/<template>/<service>:entry N); bins become MetricRecords with the template's unit; requests and dependencies become SpanRecords whose status is error/ok only as Success says (otherwise unset). Partial results (PartialError) are kept and marked incomplete. Change history is not collected (activity log and release annotations are not queried) and stays unknown.",
    troubleshooting: [
      "Test connection obtains a Microsoft Entra token, runs one workspace query and probes AppTraces, AppExceptions, AppRequests and AppDependencies separately: 'not in workspace' means that table holds no data of that type.",
      "HTTP 403 InsufficientAccessError: assign Log Analytics Data Reader on the workspace; new role assignments can take several minutes.",
      "HTTP 429: OpsPilot retries at most twice when Retry-After is 10 s or less, otherwise reports rate_limited (the service allows 200 requests per 30 s and 5 concurrent queries per user).",
    ],
    targetNode: "Telemetry & Dependencies Agents (connected-telemetry snapshot)",
  },
  {
    id: "tempo-jaeger-tracing",
    name: "Grafana Tempo & Jaeger traces",
    category: "traces",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only distributed traces from built-in templates over Tempo's HTTP API and Jaeger's api_v3, to tell a failing service from a failing dependency (v0.14).",
    evidenceContributed: [
      "Error spans of the affected services, with the whole traces they belong to (the caller, the failing call and what it waited for)",
      "Slow spans over the TRACES_SLOW_SPAN_MS threshold, with their traces",
      "Observed service-to-service calls from parent/child spans, flagged partial when a parent span is missing",
    ],
    prerequisites: [
      "A Grafana Tempo HTTP API (port 3200) or a Jaeger v2 query service (api_v3, port 16686) reachable from the API, or a Grafana with a Tempo or Jaeger datasource (proxy mode, v0.14)",
      "Services instrumented with OpenTelemetry (resource.service.name); names must be lower-case slugs to be queried",
      "The OpenTelemetry Collector is a pipeline, not a store: point OpsPilot at the backend it exports to, or upload an OTLP/JSON trace export",
    ],
    configuration:
      "Set TEMPO_URL (optional TEMPO_TENANT_ID, TEMPO_BEARER_TOKEN or TEMPO_USERNAME/TEMPO_PASSWORD) and/or JAEGER_URL (optional JAEGER_BEARER_TOKEN or JAEGER_USERNAME/JAEGER_PASSWORD) in the API environment (backend only; never NEXT_PUBLIC_*) and restart the API. Or, through Grafana: GRAFANA_URL, GRAFANA_TOKEN (a Viewer service-account token) and GRAFANA_TEMPO_UID / GRAFANA_JAEGER_UID instead. TRACES_MAX_TRACES (default 20) and TRACES_MAX_SPANS (default 500) bound each query; TRACES_SLOW_SPAN_MS (default 1000) sets the slow-span threshold. Local test setup: make telemetry-up starts Tempo 2.10.10 and Jaeger 2.23.0 with the synthetic incident; make trace-fixture serves both APIs without Docker. Verified only against those local containers and the fixture, not Grafana Cloud or a production Jaeger.",
    exampleQuery: {
      language: "text",
      code: `// Built-in template error_spans, rendered for one service:
{ resource.service.name = "payment-service" && status = error }
// Tempo:  GET /api/search?q=...&start=<s>&end=<s>&limit=20, then GET /api/v2/traces/<trace ID> per match
// Jaeger: GET /api/v3/traces?query.serviceName=payment-service&query.attributes={"error":"true"}
//         &query.startTimeMin=<RFC 3339>&query.startTimeMax=<RFC 3339>&query.searchDepth=20`,
    },
    normalization:
      "Spans become SpanRecords, the same record that Datadog APM and OTLP uploads produce: trace, span and parent IDs (Tempo's base64 decoded to hex), kind, duration, status and message, service.version and a few semantic-convention attributes (route, status code, peer.service, db.system), credential-like values redacted, cited as tempo|jaeger/<template>/<service>:span N. Spans that matched the template are marked matched. Failing spans appear in log searches and parent/child spans across services become observed dependencies. Connected investigations stay read-only.",
    troubleshooting: [
      "Test connection reads Tempo's build info and tags (or Jaeger's service list), so a wrong URL or rejected credentials show separately.",
      "Tempo 404: TEMPO_URL must be Tempo's own API, not Grafana (to go through Grafana, set GRAFANA_TEMPO_UID instead). Jaeger 404 on every query: JAEGER_URL must be the v2 query service, not a collector's OTLP port.",
      "'no matching trace' means no sampled request matched in the window; it is not evidence that nothing failed.",
      "'the 20-trace limit was reached': the snapshot holds a sample; raise TRACES_MAX_TRACES or narrow the window.",
    ],
    targetNode: "Telemetry & Dependencies Agents (connected-telemetry snapshot)",
  },
  {
    id: "github-actions-deployments",
    name: "GitHub & Argo CD change history",
    category: "changes",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only deployments, deployment workflow runs and Argo CD syncs of explicitly mapped services, collected into the incident snapshot next to telemetry (v0.13).",
    evidenceContributed: [
      "GitHub deployments of the mapped environments: version (ref), previous version, creator, the latest status and when it first succeeded",
      "GitHub Actions runs of the mapped deployment workflows: run number, head commit, conclusion, branch and actor",
      "Argo CD sync history of the mapped applications: revision, deploy time and initiator; a rollback is inferred only when a revision deployed earlier returns; failed or running sync operations",
    ],
    prerequisites: [
      "GitHub: a fine-grained token with read-only Metadata, Deployments and Actions access to the mapped repositories (a classic token works but is flagged, since it can write)",
      "Argo CD: a token of an account whose role allows only applications, get on the mapped applications",
      "A mapping file (CHANGE_SOURCES_FILE) from each service to its repository with environments and workflow files, or to Argo CD applications; nothing else is queried",
      "At least one log, metric or trace source in the same snapshot: change history says what changed, not the impact",
    ],
    configuration:
      "GitHub: set GITHUB_CHANGES_ENABLED=true, GITHUB_CHANGES_TOKEN and CHANGE_SOURCES_FILE (optional GITHUB_CHANGES_API_URL for GitHub Enterprise Server). Argo CD: set ARGOCD_URL, ARGOCD_TOKEN and the same CHANGE_SOURCES_FILE. CHANGE_LOOKBACK_HOURS (default 24, at most 72) sets how far before the incident window ends changes are read. Backend only; never NEXT_PUBLIC_*. Restart the API. Without GitHub or Argo CD, make change-fixture serves synthetic responses on 127.0.0.1 (see infra/changes/sources.fixture.yaml). Verified only against that synthetic fixture so far, not a real GitHub organization or Argo CD.",
    exampleQuery: {
      language: "bash",
      code: `# The only requests sent (GET; mapped repository, environment, workflow or application only):
GET /repos/<owner>/<repo>/deployments?environment=production&per_page=100
GET /repos/<owner>/<repo>/deployments/<id>/statuses?per_page=30
GET /repos/<owner>/<repo>/actions/workflows/deploy.yml/runs?created=<start>..<end>&per_page=100
GET /api/v1/applications/<app>            # Argo CD: status.history and operationState`,
    },
    normalization:
      "Records become deployment events (source github/<template>/<service>:event N or argocd/argocd_history/<service>:event N) that the agent reads with list_recent_deployments and scores against the anomaly onset exactly as uploaded events. A change near the onset is a suspect to examine, not a proven cause; a hypothesis that claims a change without citing a collected record is flagged. Configuration-change records are not collected (get_config_changes reports them as not available), and services without a mapping stay unknown. Connected investigations stay read-only: nothing is rolled back.",
    troubleshooting: [
      "Test connection reads each mapped repository's deployments (or each mapped application) and reports partial when one is denied or missing.",
      "GitHub 404 for a private repository usually means the fine-grained token was not granted access to it; 403 means a missing Deployments/Actions permission or the rate limit.",
      "A query shown as 'not queried (no mapping)' was never sent: add the service, environment or workflow to CHANGE_SOURCES_FILE.",
      "'no change recorded' means nothing in that source during the look-back; changes made elsewhere (consoles, other pipelines) are not covered.",
    ],
    targetNode: "Changes Agent (connected-telemetry snapshot)",
  },
  {
    id: "kubernetes",
    name: "Kubernetes",
    category: "changes",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read-only rollout history, Warning events and container restarts of explicitly mapped Deployments, collected into the incident snapshot (v0.21).",
    evidenceContributed: [
      "Rollouts: each ReplicaSet revision created in the look-back, with its images and the previous revision's; a rollback inferred from a reused revision; a rollout that exceeded its progress deadline",
      "Warning events about the mapped Deployments, their ReplicaSets and pods (probe failures, back-offs, OOM kills, scheduling failures), as WARN log records with their count",
      "Container restarts in the window with the last termination reason and exit code (OOMKilled, Error 137) and a crash-loop or image-pull wait, as ERROR log records",
    ],
    prerequisites: [
      "A service account bound to a Role in each mapped namespace allowing only get on deployments and list on replicasets, events and pods (no Secrets, ConfigMaps or pod logs)",
      "Its token, and the cluster CA bundle when the API server uses a private CA",
      "A kubernetes entry per service in CHANGE_SOURCES_FILE: one namespace and up to five Deployments; nothing else is queried",
    ],
    configuration:
      "Set KUBERNETES_URL (the API server), KUBERNETES_TOKEN and CHANGE_SOURCES_FILE; KUBERNETES_CA_FILE for a private CA. A kubeconfig or KUBECONFIG is never read. CHANGE_LOOKBACK_HOURS sets how far back rollouts are read. Backend only; never NEXT_PUBLIC_*. Restart the API. Without a cluster, make k8s-fixture serves synthetic responses on 127.0.0.1:8147 (see infra/changes/sources.fixture.yaml). Verified only against that synthetic fixture so far, not a real cluster.",
    exampleQuery: {
      language: "bash",
      code: `# The only requests sent (GET; mapped namespace and Deployments only):
GET /apis/apps/v1/namespaces/shop/deployments/inventory-service
GET /apis/apps/v1/namespaces/shop/replicasets?labelSelector=app=inventory-service&limit=500
GET /api/v1/namespaces/shop/events?fieldSelector=type=Warning&limit=500
GET /api/v1/namespaces/shop/pods?labelSelector=app=inventory-service&limit=500`,
    },
    normalization:
      "Rollouts become deployment events (kubernetes/k8s_rollouts/<service>:event N) read by list_recent_deployments like GitHub and Argo CD records; Warning events and restarts become log records (logger kubernetes) read by search_logs. Objects not owned by a mapped Deployment are dropped. Kubernetes keeps events for about an hour by default and only pods that still exist are read, so an empty result is not evidence that nothing happened. Connected investigations stay read-only: nothing is restarted, scaled or rolled back.",
    troubleshooting: [
      "Test connection reads /version and each mapped Deployment, and reports partial when one is forbidden or missing.",
      "403: the Role is missing a verb or is bound in another namespace. 404: the namespace or Deployment name in CHANGE_SOURCES_FILE is wrong.",
      "A TLS error: set KUBERNETES_CA_FILE to the cluster CA bundle (the certificate-authority-data of your kubeconfig, decoded).",
      "No Warning events for an incident more than an hour old: the API server has already expired them (--event-ttl); export events to your log backend to keep them.",
    ],
    targetNode: "Changes & Telemetry Agents (connected-telemetry snapshot)",
  },
  {
    id: "grafana-proxy",
    name: "Grafana datasource proxy",
    category: "logs",
    mode: "connected",
    status: "implemented",
    tagline:
      "Reach Loki, Prometheus, Tempo and Jaeger through the Grafana you already run, with one read-only service-account token (v0.14).",
    evidenceContributed: [
      "The same logs, metrics and traces as the direct connectors, queried through Grafana's datasource proxy",
      "Provenance that names the Grafana datasource each query went through",
    ],
    prerequisites: [
      "A Grafana service account with the Viewer role and a token for it (Administration → Users and access → Service accounts)",
      "The UID of each datasource to use (Connections → Data sources → the datasource; the UID is in its URL)",
      "Grafana reachable from the OpsPilot API over https (http only for a loopback address)",
    ],
    configuration:
      "Set GRAFANA_URL and GRAFANA_TOKEN, and GRAFANA_LOKI_UID, GRAFANA_PROMETHEUS_UID, GRAFANA_TEMPO_UID and/or GRAFANA_JAEGER_UID, in the API environment (backend only; never NEXT_PUBLIC_*), and restart the API. A backend is configured either directly or through Grafana, never both: unset its own URL, tenant and credentials, which stay in the Grafana datasource. UIDs are configured, never discovered. Local test setup: make telemetry-up starts Grafana 13.3.2 with the four synthetic backends as datasources and writes a Viewer token's settings to var/telemetry/grafana.env.",
    exampleQuery: {
      language: "text",
      code: `// Loki's errors_warnings template, through Grafana:
GET <GRAFANA_URL>/api/datasources/proxy/uid/<GRAFANA_LOKI_UID>/loki/api/v1/query_range?query=...
Authorization: Bearer <GRAFANA_TOKEN>`,
    },
    normalization:
      "Records are exactly those of the direct connectors (same templates, limits and citations); only the base URL and the credential change. Test connection also checks that Grafana answers, that the UID names a datasource of the expected type, and whether the token can change Grafana (flagged, never used).",
    troubleshooting: [
      "'no datasource with UID … is visible to this token': check the UID, and that the service account's organization owns the datasource.",
      "'is a prometheus datasource, not loki': the UID belongs to another datasource type.",
      "'set together with LOKI_URL': remove the direct settings of a backend you reach through Grafana.",
      "'The token can change Grafana': OpsPilot only reads, but give the service account the Viewer role.",
    ],
    targetNode: "Telemetry Agent (connected-telemetry snapshot)",
  },
  {
    id: "custom-adapter",
    name: "Custom adapters (plugins and declarative JSON)",
    category: "logs",
    mode: "connected",
    status: "implemented",
    tagline:
      "Add your own log, metric or trace store without changing OpsPilot: a Python plugin package or a YAML description of a JSON API (v0.15).",
    evidenceContributed: [
      "Log, metric and span records with provenance, cited like the built-in connectors",
      "Every query, record and report line marked as coming from a custom adapter that OpsPilot has not verified",
    ],
    prerequisites: [
      "A read-only HTTP API for the store that can be scoped to one service and time window",
      "Plugin: a Python package that declares an opspilot.connectors entry point and passes the conformance kit",
      "Declarative: a JSON API whose requests need only the service, start, end and limit values",
    ],
    configuration:
      "Plugin: install the package into the API environment and name its entry point in CONNECTOR_PLUGINS (comma-separated; nothing that is not listed is imported). Its settings use its own prefix, for example ELASTICSEARCH_URL; a plugin is handed only the variables with that prefix. Declarative: point JSON_ADAPTERS_FILE at a YAML file (example: infra/adapters/example.yaml); its token is read from an environment variable with the adapter's prefix, never written in the file. Restart the API. At most 8 custom adapters, never with a built-in connector's name. Guide: docs/integrations/CUSTOM_ADAPTERS.md.",
    exampleQuery: {
      language: "yaml",
      code: `# JSON_ADAPTERS_FILE: a declarative adapter (GET only, fixed paths, JSONPath field mappings)
adapters:
  - kind: orders_api
    name: Orders API logs
    base_url: http://127.0.0.1:8143
    auth: {type: bearer, token_env: ORDERS_API_TOKEN}
    test: {path: /api/health}
    templates:
      - id: errors_warnings
        signal: log
        path: /api/logs/search
        params: {service: "\${service}", from: "\${start}", to: "\${end}", limit: "\${limit}"}
        fields: {items: "$.hits[*]", time: "$.ts", message: "$.msg", level: "$.level", service: "$.svc"}`,
    },
    normalization:
      "OpsPilot wraps every custom adapter in a guard: it checks the window and service before the call, applies a deadline, turns any failure into a typed error, and refuses results whose ids, window, service, signal or counts do not match the request. It scrubs declared secrets from records and messages. A plugin runs inside the API process, so install only packages you trust; the guard limits what it returns, not what its code can do.",
    troubleshooting: [
      "Check a plugin before enabling it: subclass ConformanceSuite (opspilot_shared.connectors.conformance) in its tests and run pytest.",
      "'listed in CONNECTOR_PLUGINS but not installed': install the package into the same environment as the API.",
      "An installed plugin that is not listed is shown under Custom adapters as available and is never imported.",
      "A declarative template that names a placeholder other than service, start, end or limit is refused when the file loads.",
    ],
    targetNode: "Telemetry Agent (connected-telemetry snapshot)",
  },
  {
    id: "elasticsearch",
    name: "Elasticsearch & OpenSearch (example plugin)",
    category: "logs",
    mode: "connected",
    status: "implemented",
    tagline:
      "Read application logs and log-derived error counts from Elasticsearch or OpenSearch, through the example plugin package (v0.15).",
    evidenceContributed: [
      "Error and warning log lines, and service lifecycle lines, for the incident service",
      "Per-minute error counts and log volume from a date histogram",
    ],
    prerequisites: [
      "The opspilot-elasticsearch package (plugins/opspilot-elasticsearch) installed in the API environment",
      "A read-only Elasticsearch API key (read and view_index_metadata on the log indices), or an OpenSearch user with read access",
      "Logs with a timestamp, a message and a service field (ECS names by default; each can be changed)",
    ],
    configuration:
      "Set CONNECTOR_PLUGINS=elasticsearch (or opensearch), ELASTICSEARCH_URL, ELASTICSEARCH_INDEX and ELASTICSEARCH_API_KEY (or OPENSEARCH_URL, OPENSEARCH_INDEX and OPENSEARCH_USERNAME / OPENSEARCH_PASSWORD) in the API environment (backend only; never NEXT_PUBLIC_*), and restart the API. Local test setup: make search-up ENGINE=elasticsearch (or opensearch) starts one engine with synthetic logs and writes its settings to var/telemetry/<engine>.env. Verified against Elasticsearch 9.5.7 and OpenSearch 3.10.1 containers with synthetic data only; shown as a custom adapter OpsPilot has not verified.",
    exampleQuery: {
      language: "json",
      code: `// POST /<index>/_search (a read-only search; the service and window are filters, never query text)
{"size": 201, "sort": [{"@timestamp": "asc"}],
 "query": {"bool": {"filter": [
   {"term": {"service.name": "checkout-api"}},
   {"range": {"@timestamp": {"gte": "<start>", "lte": "<end>"}}},
   {"query_string": {"query": "log.level:(error OR warn*)", "allow_leading_wildcard": false}}]}}}`,
    },
    normalization:
      "Hits become log records (source elasticsearch/<template>/<service>:entry N); a date histogram becomes one metric series per template. Requests are only GET /, POST /<index>/_search and, on Elasticsearch, POST /_security/user/_has_privileges, which the connection test uses to warn when the key can write.",
    troubleshooting: [
      "401: the API key or password is wrong; 403 on search: the key cannot read the index pattern.",
      "'the key can write': create a key with only read and view_index_metadata.",
      "No records: check ELASTICSEARCH_SERVICE_FIELD and that the index pattern matches the log indices or data streams.",
    ],
    targetNode: "Telemetry Agent (connected-telemetry snapshot)",
  },
  {
    id: "alertmanager",
    name: "Prometheus Alertmanager webhook",
    category: "alerting",
    mode: "connected",
    status: "implemented",
    tagline:
      "Receive firing alerts into an alert inbox; optionally open a read-only snapshot incident and start the investigation automatically (v0.16).",
    evidenceContributed: [
      "Alert name, severity, service and firing time, which pre-fill the incident and its window",
      "Alert labels and annotations, cleaned, stored as reported and treated as data, never as instructions",
      "Resolved notifications, recorded on the incident and never treated as verified recovery",
    ],
    prerequisites: [
      "Alertmanager on the same machine or a network you control: the OpsPilot API must not be exposed to the internet",
      "A separate webhook token (ALERTMANAGER_WEBHOOK_TOKEN, 32+ characters), read by Alertmanager from a credentials file",
      "A routing file that maps alert labels to OpsPilot services through an allowlist",
    ],
    configuration:
      "Set ALERTS_ENABLED=true, ALERTMANAGER_WEBHOOK_TOKEN, ALERT_SOURCES_FILE (example: infra/alerts/sources.example.yaml) and ALERT_INTAKE_MODE (inbox, snapshot or investigate; default inbox) in the API environment (backend only; never NEXT_PUBLIC_*), restart the API, and add a webhook receiver for POST /api/v1/alerts/alertmanager with send_resolved: true. Local test setup: make alerts-up starts prom/alertmanager:v0.35.1 and writes the settings to var/alerts/alerts.env; make alerts-send posts synthetic alerts. Guide: docs/integrations/ALERTS.md.",
    exampleQuery: {
      language: "yaml",
      code: `# Alertmanager receiver (the token file holds ALERTMANAGER_WEBHOOK_TOKEN)
receivers:
  - name: opspilot
    webhook_configs:
      - url: http://127.0.0.1:8000/api/v1/alerts/alertmanager
        send_resolved: true
        max_alerts: 100
        http_config:
          authorization: {type: Bearer, credentials_file: /etc/alertmanager/secrets/opspilot-token}`,
    },
    normalization:
      "Every call is authenticated, size- and rate-limited, checked against the v4 schema and an age window, and de-duplicated by fingerprint and start time. A mapped firing alert can open a connected-telemetry incident with the sources and window of the routing file, never anything chosen by the alert; alerts of one service close together share an incident. Unmapped alerts wait in the inbox, where Investigate opens the pre-filled form.",
    troubleshooting: [
      "404 from the webhook: ALERTS_ENABLED is not true in the API's environment.",
      "401: the token in Alertmanager's credentials file differs from ALERTMANAGER_WEBHOOK_TOKEN (the operator token is never accepted).",
      "Counted as too_old: the alert started more than ALERT_MAX_AGE_HOURS ago (replays and backfills create nothing).",
      "Every alert unmapped: check service_label and the services allowlist; the Alerts page shows routing problems.",
    ],
    targetNode: "Alert intake (webhook and inbox)",
  },
  {
    id: "pagerduty-opsgenie",
    name: "PagerDuty & Opsgenie webhooks",
    category: "alerting",
    mode: "connected",
    status: "planned",
    tagline:
      "Start from a page raised by a hosted pager, with its service and time already filled in.",
    evidenceContributed: [
      "Incident title, urgency, service and trigger time",
      "Alert details, treated as data, never as instructions",
    ],
    prerequisites: [
      "An OpsPilot API that the hosted service can reach, with sign-in and network hardening (roadmap Track C)",
      "A shared secret: the PagerDuty signature (HMAC-SHA256), or a header token for Opsgenie",
      "The same routing file as Alertmanager",
    ],
    configuration:
      "Planned (docs/ROADMAP.md) — not implemented; no webhook route exists for these providers. They would reuse the alert inbox, routing and modes of the Alertmanager intake.",
    exampleQuery: {
      language: "json",
      code: `// Illustrative PagerDuty v3 webhook payload (abridged):
{
  "event": {
    "id": "01BZ82Z",
    "event_type": "incident.triggered",
    "data": {
      "title": "High 5xx rate on transaction-api",
      "service": {"summary": "transaction-api"},
      "urgency": "high"
    }
  }
}`,
    },
    normalization:
      "Would store the page in the alert inbox and follow the same modes. A resolved notification would be recorded, never reported as verified recovery. Outbound notifications such as Slack would be a separate, opt-in follow-up.",
    troubleshooting: [
      "Once implemented: a 401 means the signature or token did not match; check the shared secret on both sides.",
    ],
    targetNode: "Alert intake (webhook and inbox)",
  },
];

export default function IntegrationsPage() {
  const models = useActiveModels();
  const [selectedMode, setSelectedMode] = useState<UsageMode>("all");
  const [selectedCategory, setSelectedCategory] = useState<Category>("all");
  const [selectedItemId, setSelectedItemId] = useState<string>(
    INTEGRATIONS[0].id,
  );

  const filtered = INTEGRATIONS.filter((item) => {
    if (selectedMode !== "all" && item.mode !== selectedMode) return false;
    if (selectedCategory !== "all" && item.category !== selectedCategory)
      return false;
    return true;
  });

  // Always derive activeItem from filtered list; never show an item excluded by the active filter
  const activeItem =
    filtered.find((i) => i.id === selectedItemId) ?? filtered[0] ?? null;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Data Sources & Integrations"
        subtitle="Choose a source. Check its capabilities. Inspect its configuration."
        actions={
          <div className="flex items-center gap-2">
            <Link href="/architecture">
              <Button variant="secondary" size="md">
                Interactive Architecture →
              </Button>
            </Link>
            <Link href="/guide">
              <Button variant="primary" size="md">
                Developer Guide
              </Button>
            </Link>
          </div>
        }
      />

      <ConnectorsPanel />
      <section
        aria-labelledby="planned-adapters-title"
        className="planned-adapters"
      >
        <h2
          id="planned-adapters-title"
          className="font-serif-heading text-lg font-bold"
        >
          Planned adapters
        </h2>
        <p className="mt-1 mb-3 text-xs text-muted">
          Not implemented. These providers cannot collect evidence yet.
        </p>
        <ul className="planned-provider-list">
          {INTEGRATIONS.filter((item) => item.status === "planned").map((item) => (
            <li key={item.id}>
              <span>{item.name}</span>
              <Badge>Planned</Badge>
            </li>
          ))}
        </ul>
      </section>
      <details className="compact-disclosure secondary-catalog">
        <summary>Compare source capabilities</summary>
        <div className="mt-4">
          <IntegrationMatrix />
        </div>
      </details>
      <details className="compact-disclosure">
        <summary>How sources become investigation evidence</summary>
        <div className="rounded-2xl border border-border bg-gradient-to-br from-panel via-panel to-panel-2 p-6 shadow-sm">
          <div className="max-w-3xl space-y-3">
            <div className="flex items-center gap-2">
              <span className="rounded-md bg-accent-soft px-2.5 py-0.5 text-xs font-bold text-accent">
                Platform Independence
              </span>
              <span className="text-xs text-muted">
                Model Context Protocol (MCP) · Pluggable Seams
              </span>
            </div>
            <h2 className="text-lg font-bold text-text sm:text-xl">
              Decoupled Evidence Gathering Across Three Usage Modes
            </h2>
            <p className="text-xs text-muted leading-relaxed">
              OpsPilot AI is not coupled to any single observability provider or
              logging tool. The agent core interacts exclusively with typed port
              interfaces (
              <code className="font-mono text-text">ToolGateway</code>,{" "}
              <code className="font-mono text-text">ChatModel</code>). Whether
              evidence arrives from our deterministic local simulator, uploaded
              export files, or a read-only snapshot from Grafana Loki,
              Prometheus (v0.6), Datadog (v0.9), Azure Monitor (v0.10), AWS CloudWatch (v0.11) or Grafana Tempo and
              Jaeger traces (v0.14), with GitHub or Argo CD change history (v0.13), or through a custom adapter (v0.15),
              it is normalized
              into persisted, source-attributed{" "}
              <code className="font-mono text-text">ops.evidence</code> items
              before reasoning occurs.
            </p>
          </div>
        </div>
      </details>

      <details className="compact-disclosure secondary-catalog">
        <summary>Technical adapter contracts and examples</summary>
        <div className="mt-4 space-y-5">
          {/* Mode Selector & Category Filters */}
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between rounded-xl border border-border bg-panel p-3">
            <div
              className="flex flex-wrap items-center gap-1.5"
              role="tablist"
              aria-label="Usage Modes"
            >
              <button
                role="tab"
                aria-selected={selectedMode === "all"}
                onClick={() => setSelectedMode("all")}
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-all cursor-pointer ${
                  selectedMode === "all"
                    ? "bg-accent text-white shadow-xs"
                    : "bg-panel-2 text-muted hover:text-text"
                }`}
              >
                All Modes ({INTEGRATIONS.length})
              </button>
              <button
                role="tab"
                aria-selected={selectedMode === "demo"}
                onClick={() => setSelectedMode("demo")}
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-all cursor-pointer ${
                  selectedMode === "demo"
                    ? "bg-accent text-white shadow-xs"
                    : "bg-panel-2 text-muted hover:text-text"
                }`}
              >
                1. Demo Mode (Simulator)
              </button>
              <button
                role="tab"
                aria-selected={selectedMode === "offline"}
                onClick={() => setSelectedMode("offline")}
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-all cursor-pointer ${
                  selectedMode === "offline"
                    ? "bg-accent text-white shadow-xs"
                    : "bg-panel-2 text-muted hover:text-text"
                }`}
              >
                2. Offline / File Mode
              </button>
              <button
                role="tab"
                aria-selected={selectedMode === "connected"}
                onClick={() => setSelectedMode("connected")}
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-all cursor-pointer ${
                  selectedMode === "connected"
                    ? "bg-accent text-white shadow-xs"
                    : "bg-panel-2 text-muted hover:text-text"
                }`}
              >
                3. Connected Mode (APIs &amp; MCP)
              </button>
            </div>

            <div className="flex items-center gap-2">
              <select
                aria-label="Signal category"
                value={selectedCategory}
                onChange={(e) =>
                  setSelectedCategory(e.target.value as Category)
                }
                className="h-8.5 rounded-lg border border-border bg-panel-2 px-3 text-xs font-medium text-text capitalize focus:outline-hidden"
              >
                <option value="all">All Telemetry Types</option>
                <option value="metrics">Metrics</option>
                <option value="logs">Logs</option>
                <option value="traces">Traces</option>
                <option value="changes">Changes &amp; CI/CD</option>
                <option value="dependencies">Dependencies</option>
                <option value="knowledge">Runbooks &amp; Knowledge</option>
                <option value="alerting">Alerting Webhooks</option>
              </select>
            </div>
          </div>
          {/* Main Two-Column View: Catalog List & Detail Inspector */}
          <div className="grid gap-6 lg:grid-cols-12">
            {/* Left: Integration Cards (5 cols) */}
            <div className="space-y-3 lg:col-span-5">
              {filtered.length === 0 ? (
                <Card>
                  <div className="py-8 text-center text-xs text-muted">
                    No integrations match the selected filter combination (Mode:{" "}
                    {selectedMode}, Category: {selectedCategory}).
                  </div>
                </Card>
              ) : (
                filtered.map((item) => {
                  const isSelected = activeItem?.id === item.id;
                  const isImplemented = item.status === "implemented";
                  const isAdapter = item.status === "requires_adapter";

                  return (
                    <button
                      type="button"
                      aria-pressed={isSelected}
                      key={item.id}
                      onClick={() => setSelectedItemId(item.id)}
                      className={`flex w-full text-left flex-col justify-between rounded-xl border p-4 transition-all cursor-pointer ${
                        isSelected
                          ? "border-accent bg-accent-soft/20 shadow-sm ring-1 ring-accent"
                          : "border-border bg-panel hover:border-border-strong hover:bg-panel-2"
                      }`}
                    >
                      <div>
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-bold text-sm text-text">
                            {item.name}
                          </span>
                          <Badge
                            tone={
                              isImplemented
                                ? "success"
                                : isAdapter
                                  ? "cyan"
                                  : "warn"
                            }
                          >
                            {isImplemented
                              ? "Implemented"
                              : isAdapter
                                ? "Requires Adapter"
                                : "Planned"}
                          </Badge>
                        </div>
                        <p className="mt-1 text-xs text-muted leading-relaxed line-clamp-2">
                          {item.tagline}
                        </p>
                      </div>

                      <div className="mt-3 flex items-center justify-between border-t border-border/60 pt-2 text-[11px] text-muted">
                        <span className="capitalize">{item.category}</span>
                        <span className="font-mono text-accent">
                          Inspect Details →
                        </span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>

            {/* Right: Selected Integration Detail (7 cols) */}
            <div className="space-y-6 lg:col-span-7">
              {activeItem ? (
                <Card
                  title={activeItem.name}
                  subtitle={activeItem.tagline}
                  actions={
                    <Badge
                      tone={
                        activeItem.status === "implemented"
                          ? "success"
                          : activeItem.status === "requires_adapter"
                            ? "cyan"
                            : "warn"
                      }
                    >
                      {activeItem.status === "implemented"
                        ? "Verified Implemented in Repo"
                        : activeItem.status === "requires_adapter"
                          ? "Seam Available · Requires Adapter"
                          : "Planned · not implemented"}
                    </Badge>
                  }
                >
                  <div className="space-y-5 text-xs leading-relaxed">
                    {/* Evidence Contributed */}
                    <div>
                      <h4 className="font-semibold uppercase tracking-wider text-muted text-[10px]">
                        Evidence Contributed to Investigation
                      </h4>
                      <ul className="mt-1.5 list-disc pl-4 space-y-1 text-text-muted">
                        {activeItem.evidenceContributed.map((e, i) => (
                          <li key={i}>{e}</li>
                        ))}
                      </ul>
                    </div>

                    {/* Prerequisites & Authentication */}
                    <div className="rounded-lg border border-border bg-panel-2/40 p-3.5 space-y-1">
                      <h4 className="font-semibold uppercase tracking-wider text-text text-[10px]">
                        Prerequisites &amp; Authentication Requirements
                      </h4>
                      <ul className="mt-1 list-disc pl-4 space-y-0.5 text-text-muted">
                        {activeItem.prerequisites.map((p, i) => (
                          <li key={i}>{fillModels(p, models)}</li>
                        ))}
                      </ul>
                    </div>

                    {/* Configuration Seam */}
                    <div>
                      <h4 className="font-semibold uppercase tracking-wider text-muted text-[10px]">
                        Configuration &amp; Code Seam
                      </h4>
                      <p className="mt-1 text-text-muted">
                        {activeItem.configuration}
                      </p>
                    </div>

                    {/* Example Query / File Structure */}
                    <div>
                      <h4 className="font-semibold uppercase tracking-wider text-muted text-[10px]">
                        Example Query / File Schema
                      </h4>
                      <CodeBlock
                        language={activeItem.exampleQuery.language}
                        code={activeItem.exampleQuery.code}
                      />
                    </div>

                    {/* Normalization & Agent Use */}
                    <div className="rounded-lg border border-info/30 bg-info-soft/30 p-3.5">
                      <h4 className="font-bold uppercase tracking-wider text-info text-[10px]">
                        Normalization &amp; Reasoning Pipeline
                      </h4>
                      <p className="mt-1 text-text leading-relaxed">
                        {fillModels(activeItem.normalization, models)}
                      </p>
                      <div className="mt-2 text-[11px] text-muted">
                        <strong>Primary Consuming Agent: </strong>
                        <span className="text-text font-medium">
                          {activeItem.targetNode}
                        </span>
                      </div>
                    </div>

                    {/* Testing & Troubleshooting */}
                    <div>
                      <h4 className="font-semibold uppercase tracking-wider text-muted text-[10px]">
                        Testing &amp; Troubleshooting Guide
                      </h4>
                      <ul className="mt-1 list-disc pl-4 space-y-1 text-text-muted">
                        {activeItem.troubleshooting.map((t, i) => (
                          <li key={i}>{t}</li>
                        ))}
                      </ul>
                    </div>
                  </div>
                </Card>
              ) : (
                <Card title="No Integration Selected">
                  <div className="py-12 text-center text-xs text-muted">
                    No integration blueprint matches the active mode and
                    category filters. Choose another filter combination to view
                    architecture and configuration specifications.
                  </div>
                </Card>
              )}
            </div>
          </div>{" "}
        </div>
      </details>
    </div>
  );
}
