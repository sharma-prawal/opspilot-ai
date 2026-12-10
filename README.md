# OpsPilot AI

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="apps/web/public/brand/logo-dark.svg">
  <img src="apps/web/public/brand/logo-light.svg" width="310" alt="OpsPilot AI">
</picture>

**Local-first, agentic incident investigation.** OpsPilot investigates an incident the way an on-call engineer
would. It gathers logs, metrics, traces, changes and runbooks, then ranks root-cause hypotheses, each citing the
evidence behind it. It can suggest a fix. In the built-in simulator it can also carry out an approved fix and verify
recovery. It then writes a postmortem-style RCA report.

Everything runs on your own machine:
- an open-weight model through [Ollama](https://ollama.com);
- one PostgreSQL database (with pgvector);
- no paid AI APIs and no cloud services.

> **Status: experimental (v0.22).** Built for local exploration and evaluation, not for production use. The cloud
> connectors (Datadog, Azure Monitor, AWS CloudWatch), the change-history connectors (GitHub, Argo CD) and Kubernetes have been
> tested only against synthetic fixtures that mimic each provider's API, never against a real account. Traces, the
> Grafana proxy, the Elasticsearch/OpenSearch example plugin, Alertmanager intake and OIDC sign-in (Keycloak) were
> tested against local containers only. Release notes: [v0.22](docs/releases/V0.22.0_NOTES.md) · [v0.21.1](docs/releases/V0.21.1_NOTES.md) · [v0.21](docs/releases/V0.21.0_NOTES.md) · [v0.20](docs/releases/V0.20.0_NOTES.md) · [v0.19](docs/releases/V0.19.0_NOTES.md) · [v0.18](docs/releases/V0.18.0_NOTES.md) · [v0.17](docs/releases/V0.17.0_NOTES.md) · [v0.16](docs/releases/V0.16.0_NOTES.md) · [v0.15](docs/releases/V0.15.0_NOTES.md) ·
> [v0.14](docs/releases/V0.14.0_NOTES.md) · [v0.13](docs/releases/V0.13.0_NOTES.md). Model-written conclusions can be wrong: OpsPilot shows its evidence and
> flags unsupported claims, but it does not verify causes. See [Limitations](#limitations).

| Overview | Investigation workbench |
|---|---|
| ![Overview: start an investigation from the simulator, uploaded files or connected telemetry](docs/images/visual-experience-2/refinement/home-desktop.png) | ![Investigation workbench: leading hypothesis, cited evidence, evidence inspector and the approval step](docs/images/pass-b/after/simulator-pending-1440.png) |

*Screenshots show the real application with synthetic data. More in [Screenshots](#screenshots).*

---

- [What it does](#what-it-does)
- [Evidence sources](#evidence-sources)
- [Adding your own sources](#adding-your-own-sources)
- [Features](#features)
- [Quick start](#quick-start)
- [Try it out](#try-it-out)
- [Connect your own systems](#connect-your-own-systems)
- [Safety and privacy](#safety-and-privacy)
- [Limitations](#limitations)
- [FAQ](#faq)
- [Screenshots](#screenshots)
- [Development](#development)
- [Documentation](#documentation)

## What it does

You start an investigation from one of three kinds of evidence:

| Mode | Evidence | What OpsPilot can do |
|---|---|---|
| **Simulator** | A built-in, deterministic payment platform with six incident scenarios | Investigate, propose a fix from a fixed catalogue, **wait for you to approve it**, run it in the sandbox, verify recovery, write the report |
| **Uploaded files** | Logs, metrics, traces and change events exported from your own tools | Investigate and suggest fixes. **Read-only:** nothing is executed |
| **Connected telemetry** | A snapshot queried from Loki, Prometheus, Tempo, Jaeger, Datadog, Azure Monitor or AWS CloudWatch, optionally with GitHub, Argo CD or Kubernetes change history and cluster state | Investigate and suggest fixes. **Read-only:** nothing is executed and your systems are only queried |

Every investigation follows the same steps:

```
evidence ─► plan ─► telemetry · dependencies · changes · runbooks ─► ranked hypotheses with citations
                                                                          │
           simulator only: proposed fix ─► human approval ─► sandbox action ─► recovery check
                                                                          ▼
                                                              RCA report (Markdown)
```

The agent is a [LangGraph](https://github.com/langchain-ai/langgraph) workflow. It reaches data only through
read-only tools, served over the Model Context Protocol (MCP), and through a hybrid search over a runbook and
postmortem knowledge base. Deterministic code, not the model, computes:
- anomalies, onset times and correlations;
- which fixes the evidence supports;
- whether recovery happened.

## Evidence sources

| Source | What it reads | How to try it locally | Tested against |
|---|---|---|---|
| **Simulator** | Synthetic logs, metrics, deployments, config changes, dependencies, queue and datastore state | Built in | Built in (6 scenarios) |
| **Uploaded files** | `.log`/`.txt` lines, JSON (arrays, JSON Lines, OTLP traces), CSV metrics and events. Limits: 5 files, 5 MB each, 8 MB in total | Example files included | Example and test files |
| **Grafana Loki** | Logs (LogQL, approved query templates) | `make telemetry-up` | Local Loki 3.5 container |
| **Prometheus** | Metrics (PromQL, approved query templates) | `make telemetry-up` | Local Prometheus 3.5 container |
| **Grafana Tempo · Jaeger** (traces) | Whole distributed traces with error or slow spans of the affected services (built-in templates) | `make telemetry-up` or `make trace-fixture` | Local Tempo 2.10 and Jaeger 2.23 containers, synthetic fixture |
| **Grafana** (datasource proxy) | Loki, Prometheus, Tempo and Jaeger through the Grafana you already run, with one Viewer service-account token | `make telemetry-up` | Local Grafana 13.3 container |
| **Datadog** | Logs, APM trace metrics, indexed APM spans | `make datadog-fixture` | Synthetic API fixture only |
| **Azure Monitor / Application Insights** | Traces, exceptions, requests, dependencies and query-derived metrics from one Log Analytics workspace | `make azure-fixture` | Synthetic API fixture only |
| **AWS CloudWatch** | Logs Insights events from mapped log groups, and metrics of mapped load balancers, ECS services, Lambda functions and custom metrics | `make cloudwatch-fixture` | Synthetic fixture through the real AWS SDK only |
| **GitHub · Argo CD** (change history) | Deployments and deployment workflow runs of mapped repositories; sync history of mapped Argo CD applications. Used together with one of the sources above | `make change-fixture` | Synthetic API fixture only |
| **Kubernetes** (rollouts and cluster state) | Rollout history, Warning events and container restarts of mapped Deployments, read with a read-only service account | `make k8s-fixture` | Synthetic API fixture only |
| **Elasticsearch · OpenSearch** (example plugin, custom adapter) | Error, warning and lifecycle log lines, and log-derived error counts and volume | `make search-up` | Local Elasticsearch 9.5 and OpenSearch 3.10 containers |
| **Your own store** (custom adapter) | Logs, metrics or spans, through a Python plugin package or a YAML description of a JSON API | `make json-api-fixture` (declarative example) | Conformance kit; the example adapters only |

All connectors are optional and off by default. They are configured on the API server only and are strictly
read-only. Each query's results are saved as a **frozen snapshot**, so an investigation never queries your systems
again and its evidence can be reproduced.

Setup guides: [Loki and Prometheus](docs/integrations/CONNECTORS.md) · [Datadog](docs/integrations/DATADOG.md) ·
[Azure Monitor](docs/integrations/AZURE_MONITOR.md) · [AWS CloudWatch](docs/integrations/AWS_CLOUDWATCH.md) ·
[GitHub and Argo CD change history](docs/integrations/CHANGE_HISTORY.md) · [Kubernetes](docs/integrations/KUBERNETES.md) · [Tempo and Jaeger traces](docs/integrations/TRACES.md) ·
[Grafana datasource proxy](docs/integrations/GRAFANA_PROXY.md) · [Custom adapters](docs/integrations/CUSTOM_ADAPTERS.md) ·
[Elasticsearch and OpenSearch](docs/integrations/ELASTICSEARCH.md)

## Adding your own sources

You can add a source without changing OpsPilot's code:

1. **Upload exports.** Files from almost any tool can be analyzed if they are logs, metrics, traces or change events
   in a supported format. This needs no code.
2. **Reuse a compatible connector.** Backends that speak the Loki or Prometheus query API can use the existing
   connectors. Examples are Grafana Mimir, Thanos and VictoriaMetrics; none of these has been tested yet.
3. **Add your own queries.** Loki, Prometheus, Datadog, Azure Monitor and the Elasticsearch plugin accept extra
   approved query templates through `TELEMETRY_TEMPLATES_FILE`. CloudWatch takes custom metrics through its resource
   mapping file.
4. **Describe a JSON API in YAML.** A declarative adapter maps an internal log or metric API to OpsPilot records:
   GET requests to fixed paths, with only the service, window and limit filled in, and JSONPath field mappings.
5. **Install a plugin package.** A Python package that declares an `opspilot.connectors` entry point, loaded only
   when you name it in `CONNECTOR_PLUGINS`. The Elasticsearch/OpenSearch connector in `plugins/` is built this way.
   A conformance kit (pytest) checks a plugin before you enable it.

Custom adapters run behind a guard that checks their results, and they are marked *custom, unverified* everywhere
their evidence appears. A plugin runs inside the API process, so install only code you trust. See
[Custom adapters](docs/integrations/CUSTOM_ADAPTERS.md).

## Starting from an alert

OpsPilot can receive alerts from **Prometheus Alertmanager** (v0.16, off by default). Alerts land in an inbox on the
**Alerts** page. From there, **Investigate** opens the connected-telemetry form already filled in from the alert. If
you choose, a mapped firing alert can also open a read-only snapshot incident on its own, and start the investigation
too. Alert text is stored as reported and never treated as verified; a *resolved* notification never closes an
incident. Alertmanager must run on the same machine or a network you control. PagerDuty and Opsgenie are planned. See
[Alert intake](docs/integrations/ALERTS.md) and the [roadmap](docs/ROADMAP.md).

## Features

**Investigation**
- A multi-agent plan that covers telemetry, dependencies, changes and runbook knowledge.
- Ranked root-cause hypotheses. Each one lists its supporting and contradicting evidence, with confidence shown as
  the model's own, uncalibrated estimate. For connected and uploaded incidents, a cause seen only through other
  services' evidence is capped at 60%, and the model's value is shown beside it (v0.19).
- Every citation points to a real record, for example `loki/errors_warnings/payment-service:entry 37`. Citations to
  evidence that was never collected are rejected.
- A source chronology, metric baselines and peaks, and an evidence relationship view.
- An RCA report you can download as Markdown: timeline, hypotheses, evidence coverage, query provenance and next
  steps.

**Truthful reporting**
- Missing evidence stays *unknown*, never "healthy" or "nothing changed". The report has an *Evidence coverage*
  section: observed, contradicting, searched with nothing found, and not collected.
- Deterministic warnings mark unsupported claims without editing the model's text. They cover:
  - causes stated as fact;
  - a start-up or config log line presented as a deployment;
  - "no change happened" when change history wasn't collected, and a change claimed without citing a collected
    deployment record when it was;
  - versions or error names that appear nowhere in the evidence;
  - restarts suggested for a configuration problem.

**Safety (simulator)**
- Fixes come only from a fixed catalogue: roll back a deployment, restart a service, scale a connection pool, and
  pause, quarantine or resume a queue consumer.
- Evidence-based safety gates reject unsupported, oversized or ambiguous proposals before you ever see them.
- Each step needs explicit human approval. Approval is bound to the exact action and parameters with a signed token
  that the executor checks again, and every decision is audited.

**Knowledge base**
- Incremental ingestion of runbooks, architecture notes and postmortems (versioned, deduplicated).
- Hybrid search (vector plus full-text). Superseded documents never reach an investigation.

**Interface**
- A web app with:
  - an overview and incident list;
  - the investigation workbench, with an evidence inspector and the approval step;
  - intake pages for uploads and connected telemetry, with an evidence preview before anything is saved;
  - an integrations catalogue with connection tests;
  - an interactive architecture explorer, a safety center and a developer guide.
- Operator and viewer roles, and a mobile-friendly layout.
- A command-line interface for headless runs.

## Quick start

**Prerequisites:** macOS on Apple Silicon (the tested platform; others may work), [Homebrew](https://brew.sh),
[uv](https://docs.astral.sh/uv/), Node.js 24 with pnpm, and about 10 GB of free disk space for the models and
containers. `make bootstrap ARGS=--install` can install missing tools (Ollama, Colima, Docker CLI) with Homebrew.

```bash
git clone https://github.com/sharma-prawal/opspilot-ai.git && cd opspilot-ai
make bootstrap ARGS=--install   # installs missing tools, writes .env with random local secrets
make models                     # downloads the models (~7.3 GB): explicit opt-in, never automatic
make bootstrap                  # starts PostgreSQL, migrates, ingests the knowledge base, seeds a demo incident
make doctor                     # checks models, database, ports and configuration
make dev                        # API on http://127.0.0.1:8000, web app on http://127.0.0.1:3000
```

Open <http://127.0.0.1:3000> and sign in with the operator passphrase from `.env`
(`OPSPILOT_WEB_OPERATOR_PASSPHRASE`). `make stop` stops the app; `make infra-down` stops the database container
(your data is kept).

**Optional (v0.17).** `EXECUTION_MODE=worker` runs investigations in a separate `opspilot worker`
process instead of the API (`make dev` starts it). Single sign-on through an OIDC provider replaces the passphrases
with per-user accounts and roles, and stops an approver from approving their own investigation's action; try it with
a local Keycloak via `make oidc-up` ([OIDC.md](docs/setup/OIDC.md)).

**Model.** The default is `qwen3.5:9b-q4_K_M`; `qwen3:8b` is the fallback. Change `LLM_MODEL` in `.env`, run
`make models` and restart. Use the explicit `-q4_K_M` tag: on Apple Silicon the plain `qwen3.5:9b` tag resolves to a
build that does not support the structured output the agent needs. `uv run opspilot models --probe` checks a model
before you use it.

## Try it out

### 1. Simulator incidents (approve a fix yourself)

On **Overview**, pick a scenario, then **Simulate** → **Start investigation**:

| Scenario | What happens |
|---|---|
| `INC-001` | HTTP 500s after an incompatible schema migration (fix: roll back the deployment) |
| `INC-002` | Database connection-pool exhaustion, with a misleading traffic spike |
| `INC-003` | Poison messages in a queue (multi-step fix: pause, quarantine, resume) |
| `NEG-001` | A transient blip that needs no action |
| `NEG-002` | An external dependency outage next to an unrelated deployment (a rollback would be wrong) |
| `NEG-003` | Ambiguous changes during a logging outage (should escalate) |

Review the evidence, then **Approve & execute in sandbox** or **Reject**. Headless, with every step auto-approved:

```bash
uv run opspilot investigate --scenario INC-003 --decision approve
```

Walkthroughs: [docs/DEMO.md](docs/DEMO.md).

### 2. Uploaded files

**Analyze data** → **Load example into the form** loads a synthetic checkout outage: a log file, a metrics CSV,
change events and OpenTelemetry traces (in [`apps/web/public/examples/uploads/`](apps/web/public/examples/uploads/)).
Preview what was extracted, then start the analysis. For your own files, remove customer data and secrets first.
OpsPilot redacts values that look like credentials, but it cannot recognize every kind of sensitive data.

### 3. Every connector, with synthetic data

Each external source has a local stand-in with a fictional incident. Start the ones you want, each in its own
terminal:

```bash
make telemetry-up        # Loki :3310, Prometheus :9390, Tempo :3320, Jaeger :16696, Grafana :3330 (Docker)
make datadog-fixture     # synthetic Datadog API on 127.0.0.1:8126
make azure-fixture       # synthetic Azure Monitor API on 127.0.0.1:8128
make cloudwatch-fixture  # synthetic AWS CloudWatch API on 127.0.0.1:8131
make change-fixture      # synthetic GitHub and Argo CD change history on 127.0.0.1:8135
make k8s-fixture         # synthetic Kubernetes API on 127.0.0.1:8147
make trace-fixture       # synthetic Tempo and Jaeger traces on 127.0.0.1:8139 (instead of the containers)
```

Add the matching lines to `.env`. These values are synthetic, and the fixture modes refuse any non-local address:

```bash
LOKI_URL=http://127.0.0.1:3310
LOKI_TENANT_ID=opspilot-demo
PROMETHEUS_URL=http://127.0.0.1:9390
TEMPO_URL=http://127.0.0.1:3320
JAEGER_URL=http://127.0.0.1:16696
TELEMETRY_TEMPLATES_FILE=infra/telemetry/query-templates.json

DATADOG_ENABLED=true
DATADOG_SITE=datadoghq.com
DATADOG_LOCAL_API_URL=http://127.0.0.1:8126
DATADOG_API_KEY=fixture-api-key
DATADOG_APP_KEY=fixture-app-key

AZURE_MONITOR_ENABLED=true
AZURE_MONITOR_AUTH_MODE=fixture
AZURE_MONITOR_LOCAL_API_URL=http://127.0.0.1:8128
AZURE_MONITOR_WORKSPACE_ID=6f1c2a9e-4b7d-4e2a-9c3b-0a5d7e8f1001

CLOUDWATCH_ENABLED=true
CLOUDWATCH_AUTH_MODE=fixture
CLOUDWATCH_REGION=us-east-1
CLOUDWATCH_LOCAL_ENDPOINT_URL=http://127.0.0.1:8131
CLOUDWATCH_RESOURCES_FILE=infra/cloudwatch/resources.fixture.yaml

GITHUB_CHANGES_ENABLED=true
GITHUB_CHANGES_API_URL=http://127.0.0.1:8135
GITHUB_CHANGES_TOKEN=github_pat_fixture_readonly
ARGOCD_URL=http://127.0.0.1:8135
ARGOCD_TOKEN=argocd-fixture-readonly
CHANGE_SOURCES_FILE=infra/changes/sources.fixture.yaml
```

Then:
1. Restart the app: `make stop && make dev`.
2. Open **Integrations** and run **Test connection** for each source. CloudWatch reports *partly readable* on
   purpose: its fixture includes a missing and an access-denied log group.
3. Open **Analyze data** → **Connected telemetry** and pick one source.
4. Click its **Use the … fixture incident** button. Each source has its own fictional incident on its own date. The
   CloudWatch incident also selects GitHub and Argo CD, whose fixture records the deployments of the same story.
5. **Preview returned evidence** → **Create incident & start analysis**.

When you're done, run `make telemetry-down`, stop the fixtures with Ctrl+C, and remove the lines from `.env`.

## Connect your own systems

Connectors take read-only credentials, set on the API server only (never in the browser). Every provider guide covers
the required permissions, settings, limits and what the provider can and cannot show:

- **Loki / Prometheus:** set `LOKI_URL` / `PROMETHEUS_URL` with a bearer token or basic auth. https is required except
  on localhost. Point `LOKI_SERVICE_LABEL` at the label holding your service names. A
  [templates file](docs/integrations/CONNECTORS.md#adapting-to-your-application) can pin extra labels such as
  namespace or cluster.
- **Datadog:** an application key scoped to `logs_read_data`, `timeseries_query` and `apm_read`.
  [Guide](docs/integrations/DATADOG.md).
- **Azure Monitor:** a service principal, managed identity or Azure CLI sign-in, with *Log Analytics Data Reader* on
  one workspace. [Guide](docs/integrations/AZURE_MONITOR.md).
- **AWS CloudWatch:** a named profile (SSO works), a workload role or access keys, a region, and a mapping of
  services to log groups and metrics. Logs Insights is billed by the amount of data scanned.
  [Guide](docs/integrations/AWS_CLOUDWATCH.md) · [example IAM policy](infra/cloudwatch/iam-readonly-policy.example.json).
- **GitHub / Argo CD change history:** a fine-grained GitHub token with read-only Metadata, Deployments and Actions
  access, and/or an Argo CD token allowed only `applications, get`, plus a mapping of services to repositories,
  environments, workflow files or applications. [Guide](docs/integrations/CHANGE_HISTORY.md).
- **Kubernetes:** `KUBERNETES_URL` and the token of a service account bound to a Role that may only get deployments
  and list replicasets, events and pods in the mapped namespaces (`KUBERNETES_CA_FILE` for a private CA), plus a
  `kubernetes` entry per service in the same mapping file. [Guide](docs/integrations/KUBERNETES.md).
- **Tempo / Jaeger traces:** `TEMPO_URL` and/or `JAEGER_URL` (the Jaeger v2 query service), with a proxy token or
  basic auth if your deployment requires one, and `TEMPO_TENANT_ID` for a multi-tenant Tempo. Services are matched by
  the `service.name` resource attribute. [Guide](docs/integrations/TRACES.md).
- **Through Grafana:** if you reach these backends only through Grafana, set `GRAFANA_URL`, a Viewer service-account
  `GRAFANA_TOKEN` and the UID of each datasource (`GRAFANA_LOKI_UID`, `GRAFANA_PROMETHEUS_UID`, `GRAFANA_TEMPO_UID`,
  `GRAFANA_JAEGER_UID`) instead of the backend's own URL and credentials.
  [Guide](docs/integrations/GRAFANA_PROXY.md).
- **Elasticsearch / OpenSearch:** `CONNECTOR_PLUGINS=elasticsearch` (or `opensearch`), the cluster URL, an index
  pattern and a read-only API key (Elasticsearch) or user. [Guide](docs/integrations/ELASTICSEARCH.md).
- **Anything else:** a [custom adapter](docs/integrations/CUSTOM_ADAPTERS.md), either a YAML file
  (`JSON_ADAPTERS_FILE`) or a plugin package (`CONNECTOR_PLUGINS`).

Restart the API after changing settings, then use **Test connection** on **Integrations**.

## Safety and privacy

- **Local by default.** The model runs in Ollama on your machine. Uploaded files and telemetry snapshots stay in your
  local database and upload folder, and nothing is sent to an external AI service. The only outbound requests are
  read queries to the sources you configure.
- **No production changes.** Executable actions exist only for the simulator. Uploaded and connected investigations
  produce suggestions labelled *not executed*.
- **No free-form access.** Tools accept no shell commands, SQL or file paths. Connectors run only approved query
  templates within time, row and size limits. Credentials stay on the API server and are scrubbed from errors.
- **Evidence is treated as data.** Text in logs, files and documents is never followed as instructions.
- **Tool servers can run in containers.** With `MCP_ISOLATION=container` (v0.22, needs Docker) each MCP tool server
  runs in its own locked-down container that holds none of your files or credentials except its own database login.
- **Your data can be deleted.** Uploaded or connected incidents can be deleted from the UI.
  `make uploads-purge` removes old ones.

Details: [security model](docs/architecture/SECURITY.md).

## Limitations

- **Experimental and single-user by default.** OpsPilot runs on one machine and one database, with shared role
  passphrases and no per-user accounts unless you turn on OIDC sign-in (v0.17, tested only with Keycloak). Don't
  expose it to a network. The Alertmanager webhook (off by default) is meant for an
  Alertmanager on the same machine or a network you control.
- **Cloud connectors are untested against real accounts.** Datadog, Azure Monitor, AWS CloudWatch, GitHub and Argo
  CD were verified only against synthetic fixtures. Loki, Prometheus, Tempo, Jaeger, Grafana, Elasticsearch and
  OpenSearch were verified only against local containers.
- **Custom adapters are not sandboxed.** A plugin is ordinary Python inside the API process; OpsPilot checks what it
  returns, not what it does.
- **The model can be wrong.** Hypotheses and suggested fixes are written by a local model. Warnings catch common
  unsupported claims, but not all of them, and a read-only analysis never verifies a cause.
- **Narrow simulator.** Six scenarios and six action types, written by the same author who designed the safety gates.
- **Limited evidence from external sources.** Connected sources don't include live health, runtime configuration or
  configuration-change records, and deployment history only for services mapped to GitHub or Argo CD, so the rest
  stays unknown in their investigations.

## FAQ

**Do I need a GPU, a cloud account or an API key?**
No. It runs on a laptop with Ollama (tested on Apple Silicon with 24 GB of memory) and needs no paid API. Cloud
accounts are only needed if you want to connect your own Datadog, Azure or AWS data.

**Does any of my data leave my machine?**
No. The model runs locally, and uploaded files and telemetry snapshots are stored in your local database. The only
outbound requests are the read queries OpsPilot sends to sources you configure.

**Can it change my production systems?**
No. Executable actions exist only for the built-in simulator. Uploaded and connected investigations only suggest
fixes, labelled *not executed*.

**Where does the knowledge base (RAG) come from? Is it built from my logs?**
No, logs are not part of it. Logs, metrics and traces are *evidence*: they are collected per incident and frozen with
it. The knowledge base is a separate set of documents: runbooks, architecture notes, deployment guides, past
postmortems and an error-code catalogue. The repository ships a synthetic set in
[`datasets/synthetic/knowledge/`](datasets/synthetic/knowledge/). `make ingest` builds it in five steps:
1. Read Markdown and JSON files, including front matter: title, type, services, tags and status.
2. Split them into chunks along headings.
3. Embed each chunk locally (`qwen3-embedding:0.6b`).
4. Store the chunks in PostgreSQL for both vector (pgvector) and full-text search.
5. Re-process only the files that changed (versioned and deduplicated).

During an investigation the agent searches both ways at once and cites the passages it uses. Documents marked
superseded are never used. Details: [knowledge base and search](docs/architecture/RAG_PIPELINE.md).

**Can I use my own runbooks?**
Yes. Put Markdown or JSON files with the same front matter in a folder, set `KNOWLEDGE_DIR` to it in `.env` and run
`make ingest`. Past OpsPilot investigations are not added to the knowledge base automatically.

**Can I use a different model, or OpenAI/Claude?**
Any Ollama model that supports structured (JSON-schema) output can be used: set `LLM_MODEL` and check it with
`uv run opspilot models --probe`. Hosted AI APIs are not supported, by design.

**How accurate is it?**
On the six built-in scenarios, the system reached the correct outcome in every evaluation run. That result comes
mostly from the deterministic safety gates and human approval, not from the model. The scenarios were written by the
same author who designed the gates, so this does not show accuracy on real incidents. See
[measured results and caveats](docs/evaluation/BASELINE.md).

**Can I investigate several sources together?**
Yes. Tick any of the configured sources on the connected-telemetry page. One investigation runs at most 40 queries
(templates × services), and the page tells you when a selection is over that limit. The synthetic fixtures each
describe a different incident, so with them you'll normally pick one source at a time.

**What does "not queried", "no accessible records" or "partly readable" mean?**
- *Not queried* means the resource wasn't configured, so nothing was sent.
- *No accessible records* means the source answered with nothing, which doesn't prove nothing happened.
- *Partly readable* means some of a source's data could be read and some couldn't.

- *No change recorded* (GitHub, Argo CD) means the mapped source recorded no deployment or sync in its look-back;
  changes made elsewhere are not covered.

In all these cases OpsPilot treats the missing data as unknown, never as healthy or unchanged.

**Does a deployment near the incident mean it caused it?**
No. With GitHub or Argo CD configured, the agent cites the deployments it collected and ranks them by how close they
are to the onset, but the report treats each one as a suspect to examine, not a proven cause. A hypothesis that blames
a change without citing a collected record is flagged.

**How do I delete what I've analyzed?**
Use **Delete uploaded data** or **Delete snapshot** on the incident's page: it removes the files or snapshot, the
records and the investigations. `make uploads-purge` removes ones older than `UPLOAD_RETENTION_DAYS`.

**Does it run on Linux or Windows?**
It's developed and tested on macOS on Apple Silicon. The components (Python, Node.js, PostgreSQL, Ollama) are
cross-platform, but the setup scripts assume Homebrew and Colima.

**Is it production-ready?**
No. It's an experimental, single-user, local tool. See [Limitations](#limitations).

## Screenshots

All screenshots are of the real application, showing synthetic data.

| Read-only analysis of connected telemetry | AWS CloudWatch evidence preview |
|---|---|
| ![Read-only connected investigation with a suggested fix marked not executed](docs/images/pass-b/after/connector-readonly-1440.png) | ![CloudWatch connection test with per-log-group status](docs/images/cloudwatch/cloudwatch-connection.png) |

More: [integrations](docs/images/visual-experience-2/refinement/integrations-desktop.png) ·
[safety center](docs/images/visual-experience-2/refinement/safety-desktop.png) ·
[mobile workbench](docs/images/pass-b/after/workbench-390.png) ·
[uploaded-file analysis](docs/images/pass-b/after/upload-readonly-1440.png) ·
[Datadog](docs/images/datadog/datadog-preview.png) · [Azure Monitor](docs/images/azure/README.md) ·
[AWS CloudWatch](docs/images/cloudwatch/README.md)

## Development

| Command | Purpose |
|---|---|
| `make dev` / `make stop` | Start / stop the API and web app |
| `make test` | Deterministic Python and web tests (no model needed) |
| `make test-live` | Tests that use the local model |
| `make e2e` | Browser tests on an isolated stack (test database, separate ports) |
| `make lint` | Ruff, mypy `--strict`, import-linter, ESLint, TypeScript |
| `make evaluate` | Retrieval and agent evaluation over all scenarios ([results](docs/evaluation/BASELINE.md)) |
| `make benchmark-connected` | Read-only RCA benchmark on frozen connected and uploaded incidents ([method](docs/evaluation/CONNECTED.md), [results](docs/evaluation/CONNECTED_BENCHMARK.md)) |
| `make doctor` | Diagnose the local setup |
| `make help` | All commands |

```
apps/api            FastAPI backend, application services, CLI
apps/web            Next.js web app
packages/agents     LangGraph workflow, deterministic analysis, claim checks
packages/shared     Configuration, domain models, connectors, LLM adapters
packages/mcp        MCP read and action servers
packages/rag        Knowledge-base ingestion and hybrid search
services/simulator  Deterministic synthetic environment and sandbox actions
datasets/           Synthetic knowledge base and evaluation data
```

Contributing: [CONTRIBUTING.md](CONTRIBUTING.md) · [development guide](docs/development/DEVELOPMENT.md)

## Documentation

- **Integrations:** [connectors and the provider contract](docs/integrations/CONNECTORS.md) ·
  [Datadog](docs/integrations/DATADOG.md) · [Azure Monitor](docs/integrations/AZURE_MONITOR.md) ·
  [AWS CloudWatch](docs/integrations/AWS_CLOUDWATCH.md) · [GitHub and Argo CD change history](docs/integrations/CHANGE_HISTORY.md) ·
  [Tempo and Jaeger traces](docs/integrations/TRACES.md) · [Grafana proxy](docs/integrations/GRAFANA_PROXY.md) ·
  [custom adapters](docs/integrations/CUSTOM_ADAPTERS.md) · [Elasticsearch and OpenSearch](docs/integrations/ELASTICSEARCH.md) ·
  [Alertmanager alert intake](docs/integrations/ALERTS.md)
- **Architecture:** [system design](docs/architecture/SYSTEM_DESIGN.md) ·
  [agent workflow](docs/architecture/AGENT_WORKFLOWS.md) · [knowledge base and search](docs/architecture/RAG_PIPELINE.md) ·
  [API](docs/architecture/API_CONTRACTS.md) · [data model](docs/architecture/DATA_MODEL.md) ·
  [security](docs/architecture/SECURITY.md)
- **Using it:** [demo walkthroughs](docs/DEMO.md) · [roadmap](docs/ROADMAP.md) ·
  [releases](https://github.com/sharma-prawal/opspilot-ai/releases)
- **Evaluation:** [measured results and caveats](docs/evaluation/BASELINE.md) ·
  [connected and uploaded incident benchmark](docs/evaluation/CONNECTED_BENCHMARK.md)

## License

Apache-2.0 (see [LICENSE](LICENSE)). All data in this repository is synthetic.
