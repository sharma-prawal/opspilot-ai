# Roadmap

OpsPilot is an experimental, single-user incident investigator that runs locally. This page lists what has shipped,
what was planned for v0.13–v0.16 and what remains of it, and what is deliberately out of scope. Everything not in
the Released table is a **proposal**: the order can change, and nothing is implemented until its release notes say so.

The same rules apply to every item:

- **Read-only by default.** New sources are evidence providers. Changing an external system is a separate track with
  a much higher bar ([Track E](#track-e--remediation-beyond-the-simulator-research)).
- **Approved queries only.** Built-in or file-defined templates, scoped to a mapped service and an incident window. No
  free-form query, URL, path, shell or SQL from a request or from the model.
- **Frozen snapshots.** Sources are queried when you preview and create an incident. The investigation reads only the
  stored snapshot, so every citation can be traced back to a recorded query.
- **Local inference.** All model calls go to local Ollama. No cloud or paid inference.
- **Honest coverage.** Anything not collected is reported as unknown, never as "nothing happened".

## Released

| Version | Scope |
|---|---|
| v0.1.0 | INC-001 end to end: LangGraph workflow with Postgres checkpoints and human approval, MCP read/action servers, hybrid RAG, FastAPI, Next.js UI, CI |
| v0.2.0 | Five more simulator scenarios (INC-002, INC-003, NEG-001..003); multi-step plans approved per step; evidence-based safety gates; explicit outcomes and escalation |
| v0.2.1 | Hardening after an independent audit: BFF authentication, credential redaction, least-privilege MCP roles, recovery verification, single execution owner with fencing. Notes: [V0.2.1](releases/V0.2.1_NOTES.md) |
| v0.3.0 | Operator console, interactive architecture view, extensibility guide |
| v0.4.0 | Agent reasoning improvements, configurable local models, two safety-gate fixes |
| v0.5.0 | Bring your own data: uploaded logs, metrics, events and OTLP/JSON traces, investigated read-only |
| v0.6.0 | Connected observability: Grafana Loki and Prometheus, preview then frozen snapshot |
| v0.7.0 / v0.7.1 | Incident Forensics Lab visual identity; launcher maintenance |
| v0.8.0 | Visual Experience 2.0 |
| v0.9.0 | Datadog logs, metrics and APM spans (synthetic fixture only) |
| v0.10.0 | Azure Monitor and Application Insights (synthetic fixture only); RCA truthfulness notes |
| v0.11.0 | AWS CloudWatch Logs Insights and metrics (synthetic fixture only); deterministic claim warnings |
| v0.12.0 | Investigation workbench: hypothesis selection, evidence inspector, coverage and provenance states |
| v0.13.0 | Change history: GitHub deployments and workflow runs, Argo CD sync history (synthetic fixture only). Notes: [V0.13.0](releases/V0.13.0_NOTES.md) |
| v0.14.0 | Grafana Tempo and Jaeger traces; Loki, Prometheus, Tempo and Jaeger through Grafana's datasource proxy (local containers). Notes: [V0.14.0](releases/V0.14.0_NOTES.md) |
| v0.15.0 | Custom adapters: plugins, conformance kit, declarative JSON adapters, Elasticsearch/OpenSearch example. Notes: [V0.15.0](releases/V0.15.0_NOTES.md) |
| v0.16.0 | Alert intake from Prometheus Alertmanager: inbox, snapshot and investigate modes (PagerDuty and Opsgenie not yet). Notes: [V0.16.0](releases/V0.16.0_NOTES.md) |
| v0.17.0 | Track C: opt-in background worker process and OIDC single sign-on with per-user roles and approver ≠ requester (Keycloak tested). Notes: [V0.17.0](releases/V0.17.0_NOTES.md) |
| v0.18.0 | Track D: measured read-only RCA benchmark on 11 frozen connected and uploaded incidents (`make benchmark-connected`); agent unchanged. Notes: [V0.18.0](releases/V0.18.0_NOTES.md) |
| v0.19.0 | Inferred-confidence cap for connected and uploaded incidents (D199), fixing the overconfidence found by the v0.18 benchmark; two more no-culprit benchmark scenarios (13). Notes: [V0.19.0](releases/V0.19.0_NOTES.md) |
| v0.20.0 | Connected-incident creation reuses a recent matching preview (Track A P1, D200); `make evaluate` re-baselined with `qwen3.5:9b-q4_K_M`. Notes: [V0.20.0](releases/V0.20.0_NOTES.md) |
| v0.21.0 | Read-only Kubernetes connector: rollout history, Warning events and container restarts of mapped Deployments (Track B P1, D201–D206); synthetic fixture only. Notes: [V0.21.0](releases/V0.21.0_NOTES.md) |
| v0.21.1 | Knowledge evidence IDs derived from the passage, not the chunk revision, so benchmark runs are reproducible (D207); explains the v0.21.0 CON-JAEGER drop. Notes: [V0.21.1](releases/V0.21.1_NOTES.md) |
| v0.22.0 | Isolated tool servers: opt-in `MCP_ISOLATION=container` runs each MCP server in a locked-down local container with no access to your files (D208–D212). Notes: [V0.22.0](releases/V0.22.0_NOTES.md) |

Release notes for each version are in [`docs/releases/`](releases/).

## v0.13–v0.16 (released; remaining items listed per release)

| Version | Theme | Why this order |
|---|---|---|
| v0.13 | [Change history](#v013--change-history-deployments-and-configuration) (GitHub deployments and Actions, Argo CD) | Every connected RCA today says "change history was not collected". It is the largest evidence gap, and the agent already has the tools to use it |
| v0.14 | [Distributed traces](#v014--distributed-traces-and-grafana-as-a-gateway) (Tempo, Jaeger) and Grafana as a gateway | Separates "this service fails" from "a dependency fails". Many teams reach Loki, Prometheus and Tempo only through Grafana |
| v0.15 | [Custom adapters as a supported extension point](#v015--custom-adapters-as-a-supported-extension-point) | Today an adapter means editing OpsPilot's source. A plugin mechanism with a conformance kit makes your own store a first-class source |
| v0.16 | [Alert intake](#v016--alert-intake-alertmanager-pagerduty-opsgenie) (Alertmanager, PagerDuty, Opsgenie webhooks) | Starts investigations from real pages. Last, because it needs a background worker and a deployment that accepts inbound traffic |

[Tracks A–E](#continuous-tracks) run alongside these releases. Track A (verifying what has shipped) should come
before any new provider is called production-ready.

### v0.13 — Change history: deployments and configuration

**Status.** GitHub deployments and workflow runs and Argo CD sync history are released in v0.13.0, tested
against a synthetic fixture only: [CHANGE_HISTORY.md](integrations/CHANGE_HISTORY.md), decisions D148–D154.
Configuration-change records, and the claim check for a cited change of another service or outside the look-back, are
not implemented yet (see below).

**Goal.** Collect what changed, and when, for the affected services in the incident window, so the RCA can cite
real deployment and configuration records instead of inferring them from start-up log lines.

**Design.**

- Add an `event` signal to the connector contract (`Signal = log | metric | span | event`). Connectors return the
  existing `EventRecord` (`deployment`, `rollback`, `config_change`, `schema_migration`) that uploads already use. The
  agent's `list_recent_deployments` and `get_config_changes` tools already read events from a snapshot. Today they
  return *not available* for connected incidents. With events collected, they would return data.
- **GitHub** (read-only, fine-grained token: Deployments, Actions and Metadata, read):
  - deployments and deployment statuses per environment;
  - workflow runs of named workflow files;
  - the commit SHA, tag, author and PR title of each.
- **Argo CD** (read-only project role, `applications, get`): application sync history, with revision, time and
  result.
- A mapping file (like `CLOUDWATCH_RESOURCES_FILE`) maps each service to its exact repository, environment, workflow
  files or Argo CD application, and it is the allowlist. Nothing is enumerated and services are never inferred from
  names.
- The window extends further back than the log/metric window (default 24 h), because the change that matters often
  precedes the first error by hours.

**Safety and truthfulness.**

- A change close in time is evidence of correlation, not cause. NEG-002, a simulator scenario whose cited deployment
  is unrelated, stays the reference case.
- The D135/D143 checks gain a positive case: "change claim without change evidence" is no longer raised when the
  hypothesis cites a collected change record (implemented, D153). Still to do: flag a cited change that belongs to
  another service or falls outside the look-back.
- Connected incidents stay read-only: change evidence never makes a rollback executable outside the simulator.

**Done when:**

- there is a synthetic GitHub/Argo CD fixture consistent with the existing CloudWatch story (the inventory-service
  3.8.0 rollout);
- there is a demo incident, connector unit and integration tests, and an E2E journey;
- the report coverage table names the source of change history;
- `make evaluate` is unchanged, because simulator prompts are untouched.

**Later in this theme:** configuration-change records (GitHub commits touching mapped config paths, parameter-store
history), the cited-change checks above, Kubernetes events and rollout history (read-only API, namespace allowlist;
released in v0.21.0), Flux, AWS
CloudTrail and Config, the Azure Activity Log, and Datadog Events.

### v0.14 — Distributed traces and Grafana as a gateway

**Status.** Grafana Tempo and Jaeger connectors are released in v0.14.0, verified against local
`grafana/tempo:2.10.10` and `jaegertracing/jaeger:2.23.0` containers in `make telemetry-up` and a synthetic fixture:
[TRACES.md](integrations/TRACES.md), decisions D155–D162. Grafana datasource proxy mode is implemented for Loki,
Prometheus, Tempo and Jaeger, verified against a local `grafana/grafana:13.3.2` with a Viewer service-account token:
[GRAFANA_PROXY.md](integrations/GRAFANA_PROXY.md), decisions D163–D167. Not tested against Grafana Cloud. The "failing client calls to downstream services" template is covered by
`error_spans` reading whole traces (the failing downstream span is in the trace), not by a separate template.

**Goal.** Add trace evidence from self-hosted tracing backends, and let teams connect through the Grafana they
already run.

**Design.**

- `SpanRecord` already exists: Datadog APM spans and OTLP/JSON uploads produce it. New connectors feed the same
  record.
  - **Grafana Tempo:** TraceQL search (`/api/search`) plus bounded trace fetch.
  - **Jaeger:** query API by service and operation.
- Built-in templates:
  - error spans of a service;
  - slow spans over a configured latency threshold;
  - failing client calls to downstream services.
- Caps on traces per query, spans per trace and total spans, like the existing connectors.
- **Grafana datasource proxy mode.** One Grafana URL and one Viewer service-account token reach Loki, Prometheus
  and Tempo through `/api/datasources/proxy/uid/<uid>/…`.
  - Datasource UIDs are configured, never discovered.
  - The read-only HTTP client allowlists only those proxy paths.
  - This fits clients whose backends are reachable only through Grafana.
- **The OpenTelemetry Collector** is a pipeline, not a queryable store. It is supported through the backend it
  exports to (Tempo or Jaeger), or through the existing OTLP/JSON file upload. The Integrations catalogue will be
  reworded to say so.

**Done when:**

- there are Tempo and Jaeger containers in `make telemetry-up` with the synthetic story;
- Grafana proxy mode has been tested against a local Grafana with a service-account token;
- traces are cited as `tempo|jaeger/<template>/<service>:span N`.

### v0.15 — Custom adapters as a supported extension point

**Status.** Released in v0.15.0: entry-point plugins loaded only when named in `CONNECTOR_PLUGINS`,
connector kinds checked by pattern and by the registry instead of a fixed `Literal`, a run-time guard around every
custom adapter, the conformance kit, declarative JSON-over-HTTP adapters (`JSON_ADAPTERS_FILE`), and the
Elasticsearch/OpenSearch example plugin in its own package (`plugins/opspilot-elasticsearch`). Verified against local
`elasticsearch:9.5.7` and `opensearch:3.10.1` containers and a synthetic JSON API fixture:
[CUSTOM_ADAPTERS.md](integrations/CUSTOM_ADAPTERS.md), [ELASTICSEARCH.md](integrations/ELASTICSEARCH.md), decisions
D168–D175. Differences from the proposal: the read-only check allows POST to paths an adapter declares as documented
read queries (Elasticsearch `_search`, as for Datadog and Azure Monitor); plugins are not sandboxed.

**Before v0.15.** You could add a source only by implementing `TelemetryConnector` inside the repository, adding its
kind to `ConnectorKind` and registering it in `connectors/registry.py` ([CONNECTORS.md](integrations/CONNECTORS.md)).

**Proposal.**

1. **Out-of-tree plugins.**
   - Adapters are discovered through a Python entry-point group (`opspilot.connectors`). Only those named in an
     explicit allowlist setting are loaded, never everything installed.
   - Connector kinds come from the registry instead of a fixed `Literal`, so request limits follow automatically (as
     the source limit already follows the connector list).
   - Plugins are shown as *custom, unverified* in the catalogue.
2. **Conformance kit.** A pytest plugin that any adapter must pass. It checks:
   - GET-only allowlisted paths and no redirects;
   - caps and window bounds;
   - complete provenance;
   - typed errors only;
   - credential redaction;
   - cancellation;
   - that no request value reaches query text.
3. **Declarative JSON-over-HTTP adapter.** For internal log or metric APIs, without writing Python:
   - a YAML file declares the base URL and the allowlisted GET paths;
   - query parameters may use only the `service`, `start`, `end` and `limit` placeholders;
   - field mappings (JSONPath) produce `LogRecord` or `MetricRecord`.
4. **Elasticsearch / OpenSearch** as the first adapter built this way. It is the most requested log store not yet
   covered.

**Done when:** an example adapter lives in a separate package, passes the conformance kit, and works end to end
without changes to OpsPilot's source.

### v0.16 — Alert intake: Alertmanager, PagerDuty, Opsgenie

**Status.** Alertmanager released in v0.16.0: `POST /api/v1/alerts/alertmanager` with its own bearer
token, an alert inbox (`ops.alerts`, Alerts page), routing by `ALERT_SOURCES_FILE`, and three modes (`inbox`,
`snapshot`, `investigate`). Verified against a real local `prom/alertmanager:v0.35.1`:
[ALERTS.md](integrations/ALERTS.md), decisions D176–D184. Differences from the proposal: no separate background
worker (the API's maintenance sweep and existing investigation queue do the work, by choice); unmapped alerts wait in
the inbox instead of creating a draft incident; a person opens the pre-filled form from an inbox alert. **PagerDuty and
Opsgenie are not implemented**: they still wait for the Track C sign-in and deployment work.

**Goal.** A firing alert creates an incident with the right service and window, and can start an investigation
without anyone filling in the form.

**Design.**

- `POST /api/v1/alerts/{source}` for:
  - the Alertmanager webhook (v4 payload);
  - PagerDuty v3 webhooks, with the HMAC-SHA256 signature verified;
  - Opsgenie outgoing webhooks, with a shared header token.
- Each request is checked for signature or token, a replay window, a payload size limit and a rate limit.
  Duplicates are removed by alert fingerprint or provider incident ID.
- Alert labels map to services through the same allowlist. An unmapped service creates a *draft* incident that a
  person completes.
- Alert text is data, never instructions, as for every other source.
- Configurable behaviour, off by default:
  1. create the incident only;
  2. also collect a snapshot with a default source set;
  3. also start the investigation, through a bounded queue.
- A *resolved* notification is recorded on the incident. It is never reported as verified recovery.

**Prerequisites.**

- The background worker and the authentication work from [Track C](#track-c--platform).
- An inbound webhook means the API must be reachable from the paging service. That conflicts with today's
  "don't expose it to a network" limitation. Alertmanager on the same host or network works first; hosted pagers
  need the Track C hardening.

**Optional follow-up:** an outbound summary (Slack or Microsoft Teams webhook) with a link to the report. Sending
messages changes things outside OpsPilot, so it is opt-in per destination.

## Continuous tracks

### Track A — Verify what has shipped

| Priority | Item | Why |
|---|---|---|
| P1 | Opt-in live verification of Datadog, Azure Monitor and CloudWatch against a real, low-traffic account, following each guide's live-verification section | All three were verified only against synthetic fixtures. Live queries can incur provider charges, so they run only when an owner chooses to |
| P1 | Verify Loki and Prometheus against a remote endpoint (multi-tenant Loki, Grafana Cloud, Thanos, Mimir or VictoriaMetrics) | Only local containers were tested |
| P1 | Reuse preview results on create when the selection and window are unchanged and the preview is recent | Create re-runs every query today, which doubles the cost on billed providers **Released in v0.20.0**: a matching preview within `CONNECTED_PREVIEW_REUSE_SECONDS` (default 300) is reused once, decision D200 |
| P2 | Test connections automatically when the Integrations and intake pages load (rate-limited, cached) | "Not tested" is shown until someone clicks Test |
| P2 | Show estimated query volume and recorded scan cost per snapshot | Logs Insights and Datadog bill by volume |

### Track B — More sources

The ranked backlog, after the releases above. Each source follows the same contract, fixture and verification
rules.

| Priority | Source | Signal |
|---|---|---|
| P1 | Kubernetes (read-only): events, rollout history, pod restarts in allowlisted namespaces | change, state. **Released in v0.21.0**: Deployments mapped in `CHANGE_SOURCES_FILE`, synthetic fixture only, decisions D201–D206, [guide](integrations/KUBERNETES.md) |
| P2 | Google Cloud Logging and Cloud Monitoring | logs, metrics |
| P2 | Sentry | errors with stack traces and releases |
| P2 | Splunk, New Relic | logs, metrics |
| P2 | Knowledge sources: runbooks from a Git repository, Confluence or Notion, ingested into the existing RAG knowledge base | knowledge |
| P3 | Reviewed postmortems added back to the knowledge base as past incidents (human approval required) | knowledge |

### Track C — Platform

| Priority | Item | Why |
|---|---|---|
| P1 | Background worker for investigations, outside the API process, with a DB-backed queue | Needed for hosted pagers and high alert volume (v0.16 Alertmanager intake runs in the API's maintenance sweep). Checkpoints already make runs portable. **Released in v0.17.0**: opt-in `EXECUTION_MODE=worker`, one worker per database, decisions D185–D188 |
| P1 | OIDC sign-in, per-user approval audit, approver different from requester | Replaces the shared role passphrases. Needed before any network exposure. **Released in v0.17.0**: opt-in, the API verifies tokens, tested with Keycloak only, decisions D189–D193 |
| P1 | Multi-worker readiness: DB-enforced admission budget, fencing through the checkpointer, stale-owner takeover tests | Today there is one execution owner per database |
| P1 | Per-server OS users or containers for the MCP servers | A compromised child process can still read `.env` as the same OS user. **Released in v0.22.0**: opt-in `MCP_ISOLATION=container`, one hardened container per server, decisions D208–D212; network egress not restricted |
| P2 | Server-sent events instead of polling | Responsiveness and load |
| P2 | Packaging: one-command Docker Compose for the full stack, then a Helm chart | Local setup has several moving parts |
| P2 | Retention and cleanup for snapshots, terminal runs and checkpoints | Rows accumulate |
| P2 | Separate migration (schema-owner) and runtime database roles | Fencing is not tamper-resistant against the runtime credential |
| P3 | Cross-process cancellation signal | Cancelling another process's run waits for its next boundary |

### Track D — Agent quality and evaluation

| Priority | Item | Why |
|---|---|---|
| P1 | An unseen scenario set, authored and sealed by someone other than the author of the safety gates, evaluated once against frozen behaviour | The gates were designed after observing failures on the current scenarios |
| P1 | A benchmark of connected and uploaded incidents with ground truth (synthetic, per provider) | `make evaluate` measures simulator incidents only. Read-only RCA quality is not measured. **Released in v0.18.0**: `make benchmark-connected`, nine per-provider scenarios plus two hard variants (eleven frozen scenarios), decisions D194–D198, [method](evaluation/CONNECTED.md) and [results](evaluation/CONNECTED_BENCHMARK.md). **Released in v0.19.0**: the overconfidence it found is fixed by an inferred-confidence cap (D199), with two more no-culprit variants (thirteen scenarios). Real provider accounts, Grafana proxy mode and the Elasticsearch/OpenSearch plugin are not covered |
| P1 | Planner robustness: typed, catalogue-only candidates in shadow mode first; eligible only with an explicit causal-change link and mechanism evidence | "Roll back a correlated, cited deployment" is unsafe as a general rule (NEG-002) |
| P2 | A comparison matrix across local models (accuracy, citation validity, warnings raised, latency) | Models are configurable, but there is no guidance on which to use |
| P2 | Model-graded faithfulness with a local judge, reported separately from deterministic metrics | Citation validity does not measure whether the reasoning holds |
| P2 | Per-service SLO definitions for recovery verification | Residual limits are conservative defaults |
| P2 | INC-004 (downstream degradation, circuit breaker) and INC-005 (worker backlog, scale-out) | Broaden the simulator beyond rollback and queue actions |

### Track E — Remediation beyond the simulator (research)

Executing actions against real systems, for example a Kubernetes rollout undo, a restart or a scale change, is not
scheduled. It would go only through the action server, with a verified approval token per step. It would also need
all of these first:

- OIDC identities and separation of approver and requester (Track C; released in v0.17.0, opt-in);
- the sealed scenario results (Track D);
- a dry-run of every action;
- an explicit blast-radius limit;
- a recovery check on live data.

Until then, connected and uploaded incidents stay read-only and their suggestions are never executed.

## Not planned

- Autonomous execution without human approval.
- Free-form shell, SQL, query or file-path tools for the agent.
- Cloud or paid inference as a default.
- Account-wide discovery or enumeration in any provider.
- Writing to any observability or paging system, other than optional outbound notifications that you configure
  (v0.16 follow-up).
