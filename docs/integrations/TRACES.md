# Distributed traces: Grafana Tempo and Jaeger (v0.14)

OpsPilot can read distributed traces from a self-hosted **Grafana Tempo** or **Jaeger** and use them as evidence in a
connected investigation. Traces separate "this service fails" from "a call this service makes fails": a failing
checkout request shows which downstream span returned the error, and how long each hop took.

Like every connector it is **read-only**: GET requests only, built-in query templates only, results frozen in a
snapshot. Nothing is executed, and recovery is never claimed from historical data.

> **Status.** Verified against `grafana/tempo:2.10.10` and `jaegertracing/jaeger:2.23.0` in `make telemetry-up`, and
> against a synthetic fixture (`make trace-fixture`). Not tested against Grafana Cloud Traces, a multi-tenant Tempo
> behind a gateway, or Jaeger v1. Connecting through Grafana's datasource proxy is planned as a follow-up
> ([roadmap](../ROADMAP.md#v014--distributed-traces-and-grafana-as-a-gateway)).

## What it collects, and what it does not

For each selected service and the incident window, each enabled template returns **whole traces**: every span of up
to `TRACES_MAX_TRACES` (default 20) matching traces, capped at `TRACES_MAX_SPANS` (default 500) spans per query.

**Which traces.** An incident usually has far more failing requests than the trace limit, and the backend picks which
matches a bounded search returns, mostly recent ones. A single search over a three-hour window would then hold only
the last few minutes, and miss the onset. So when the incident time lies inside the window, each query makes two
searches: half of the trace limit (rounded up) up to the incident time, which finds the requests nearest the alert, and
the rest after it. Budget the first search does not use (nothing matched before the incident time) goes to the second.
The provenance records the incident time used, how many traces were read before it, and the time span the traces read
cover (`traces from 09:14 to 09:45 UTC · 10 up to the incident time`).

| Template | Default | Tempo (TraceQL) | Jaeger (`/api/v3/traces`) |
|---|---|---|---|
| `error_spans` — error spans and their traces | on | `{ resource.service.name = "<svc>" && status = error }` | `query.serviceName=<svc>`, `query.attributes={"error":"true"}` |
| `slow_spans` — slow spans and their traces | on | `{ resource.service.name = "<svc>" && duration >= <N>ms }` | `query.serviceName=<svc>`, `query.durationMin=<N>ms` |
| `service_traces` — recent traces | off | `{ resource.service.name = "<svc>" }` | `query.serviceName=<svc>` |

`<N>` is `TRACES_SLOW_SPAN_MS` (default 1000). Templates are built in: `TELEMETRY_TEMPLATES_FILE` cannot add TraceQL
or Jaeger searches, so an operator never writes a trace query.

Each span becomes a `SpanRecord`, the same record Datadog APM spans and uploaded OTLP files produce:

- trace and span ID, parent span ID, service (`service.name` of the span's resource), name, kind, status, duration;
- an allowlist of attributes (HTTP method, route and status code, RPC and database system, peer service, server
  address, exception type) plus `service.version`, `deployment.environment` and `k8s.namespace.name` from the
  resource. Everything else, including request bodies and headers, is dropped;
- the message of an exception event, when the span has one;
- `matched` when the span itself matched the template, and `parent_missing` when its parent is not in the snapshot.

Citations look like `tempo/error_spans/payment-service:span 12`.

**What stays unknown:**

- **Sampling.** A tracing backend usually keeps a sample of requests. The snapshot is a sample of a sample: at most
  20 traces per query. The report says so, gives the time span the traces cover, and says when a trace or span limit
  was reached. An error seen only in trace spans is listed in the timeline as the *earliest error in the sampled
  traces*, never as the first error.
- **Partial traces.** A span whose parent was not stored (another sampling decision, a service that does not
  export traces, or the span cap) is marked `parent_missing` and reported.
- **Services without traces.** A service with no span in the window is reported as unknown, never as healthy.
- **Metrics and change history.** Traces show the failing call, not why it began. Combine them with a log or metric
  source and, where you have it, change history.

## How spans reach the agent

No new agent or graph step. Spans join the evidence the existing tools already serve:

- `search_logs` returns matching spans as entries derived from a trace span (error status, the exception message),
  for a service that has spans even when it has no logs;
- `get_service_dependencies` derives caller → callee edges from parent and child spans across services (the
  dependency step runs when a metric anomaly is found);
- the read-only prompt note says which trace sources were read, that they are a sample, and what `parent_missing`
  means;
- the report adds a **Traces** coverage row (traces read, queries, services with spans, the time span covered, limits,
  partial traces) and each trace query's provenance (`N of M matching trace(s) read, ≤ 20 traces and 500 spans per
  query, slow ≥ 1000 ms, traces starting … to …, K read up to the incident time`).

Without a trace source, the agent prompts and the report are unchanged.

## Requests

Grafana Tempo (all GET; `X-Scope-OrgID` when `TEMPO_TENANT_ID` is set):

| Request | Used for |
|---|---|
| `/api/status/buildinfo`, `/api/search/tags` | connection test (version, authentication and tenant) |
| `/api/v2/search/tag/resource.service.name/values` | services seen in the window |
| `/api/search?q=<TraceQL>&start=&end=&limit=<trace budget>&spss=3` | matching trace IDs (twice when anchored at the incident time) |
| `/api/v2/traces/<32 hex>?start=&end=` | each matching trace, whole (OTLP JSON) |

A Tempo query therefore makes one or two searches plus one request per trace read: at most 22 with the defaults.

Jaeger v2 query service, `api_v3` (all GET):

| Request | Used for |
|---|---|
| `/api/v3/services` | connection test and services |
| `/api/v3/traces?query.serviceName=&query.startTimeMin=&query.startTimeMax=&query.searchDepth=…` | the whole matching traces (one or two searches) |

Jaeger answers a search with no match with HTTP 404 "No traces found"; that is an empty result, not an error. The
HTTP client allowlists exactly these paths and refuses any other method.

## Permissions

Both APIs are read-only. What you need is network access and, if your deployment requires it, a credential:

- **Tempo:** a reverse proxy or gateway token (`TEMPO_BEARER_TOKEN`) or basic auth (`TEMPO_USERNAME` /
  `TEMPO_PASSWORD`), and the tenant ID of a multi-tenant Tempo (`TEMPO_TENANT_ID`).
- **Jaeger:** Jaeger's query service has no authentication of its own; put it behind a proxy and use
  `JAEGER_BEARER_TOKEN` or basic auth.

Credentials are sent only over https, or to a loopback address for the local setups. They are backend-only (the
`TEMPO_`, `JAEGER_` and `TRACES_` prefixes are on the web-process denylist), and never returned, logged or stored in a
snapshot.

## Configuration

Set in the API environment, then restart the API. A connector exists only when its URL is set.

```bash
TEMPO_URL=https://tempo.example.com    # the Tempo query frontend (HTTP API, port 3200 by default)
TEMPO_TENANT_ID=                       # multi-tenant Tempo: sent as X-Scope-OrgID
TEMPO_BEARER_TOKEN=                    # or TEMPO_USERNAME / TEMPO_PASSWORD
JAEGER_URL=https://jaeger.example.com  # the Jaeger v2 query service (port 16686 by default)
JAEGER_BEARER_TOKEN=                   # or JAEGER_USERNAME / JAEGER_PASSWORD
TRACES_MAX_TRACES=20                   # traces read per query (1-50)
TRACES_MAX_SPANS=500                   # spans kept per query (10-2000); matched spans are kept first
TRACES_SLOW_SPAN_MS=1000               # threshold of the slow_spans template (1-600000)
```

The service name is the `service.name` resource attribute your OpenTelemetry SDKs set. It must match the name you give
the affected service in OpsPilot, as it does for the Loki and Prometheus service labels.

The **OpenTelemetry Collector** is a pipeline, not a store OpsPilot can query. Point OpsPilot at the backend your
Collector exports to (Tempo or Jaeger), or export traces to a file and upload them as OTLP JSON.

## Try it locally

`make telemetry-up` starts Tempo (`127.0.0.1:3320`) and Jaeger (`127.0.0.1:16696`) next to Loki and Prometheus, and
sends both the traces of the same synthetic incident of 2026-11-12: payment-service 2.14.0 is deployed at 09:12:20Z,
checkout payments fail from 09:14Z on `acquire connection payments-db` timeouts, and an unrelated search-api restart
happens at 08:31Z. Tempo keeps the data in memory (`tmpfs`); `make telemetry-down` removes it.

```bash
make telemetry-up
```

Add the printed lines to `.env`, among them:

```bash
TEMPO_URL=http://127.0.0.1:3320
JAEGER_URL=http://127.0.0.1:16696
```

Restart the API, open **Analyze data** → **Connected telemetry**, run **Test connection** on both cards, and use
**Use the local demo incident**.

Without Docker, `make trace-fixture` serves the same traces from a small loopback server on `127.0.0.1:8139`, with the
synthetic tokens `tempo-fixture-readonly` and `jaeger-fixture-readonly`:

```bash
make trace-fixture
```

```bash
TEMPO_URL=http://127.0.0.1:8139
JAEGER_URL=http://127.0.0.1:8139
```

The local demo incident selects Tempo and Jaeger only when their URLs are loopback addresses.

### Why Tempo 2.10 and not 3.x locally

Tempo 3 runs its ingest path through Kafka; without Kafka it cannot search traces dated in the past, and the demo
traces are dated 2026-11-12. The local config ([infra/telemetry/tempo.yaml](../../infra/telemetry/tempo.yaml)) runs
Tempo 2.10 as a single binary, accepts old timestamps, keeps blocks for a year and flushes them within seconds so the
search backend can find them. The connector uses only APIs that Tempo 3 still serves.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `auth_error` on Tempo | wrong token, or a multi-tenant Tempo without `TEMPO_TENANT_ID` |
| Tempo connected, but no traces in a window that has them | the traces are still in the ingester and the search backend has not flushed them (the local config flushes in about 15 s), or the window is older than the backend's retention |
| `not_found` on Jaeger | `JAEGER_URL` points at a Jaeger v1 query service or the collector port; use the v2 query service (`/api/v3`) |
| No spans for a service | its `service.name` differs from the name entered in OpsPilot |
| Report says "the 20-trace limit was reached" | more traces matched than were read; raise `TRACES_MAX_TRACES` or narrow the window |
| Spans marked `parent_missing` | sampling, a service without tracing, or the span cap; the report says which traces are partial |
