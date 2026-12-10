# Security

Phase C0 hardened this model against the Codex audit of `9ec857c`; per-finding evidence is in
[`docs/audits/PHASE_C0_REMEDIATION.md`](../audits/PHASE_C0_REMEDIATION.md).

## Threat model (local-first, single operator)

| Asset | Threat | Control |
|---|---|---|
| Sandbox environment state | LLM-initiated or injected state change | Fixed remediation catalogue; actions executed only by graph code after approval; action server re-validates approval in DB and claims atomically |
| Web UI / BFF | Any local page or process driving operator actions through the proxy (C0 H1) | Explicit sign-in (passphrase → HMAC-signed HttpOnly SameSite=Strict session); every proxied call needs a session; mutations also need same-origin, a session-bound CSRF token and `application/json`; per-route roles (viewer / operator); decision identity taken from the session; fails closed when unconfigured |
| Approval decisions | Forged approval, replay, approving a different action | Operator bearer token required on **every** backend POST (server-side only); approval bound to `action_id` + `params_hash`; workflow must be paused on that action; status transitions are compare-and-set; decisions delivered through a transactional outbox (no stranded approvals) |
| Execution vs. cancellation | Executing an action after the operator cancelled (C0 H); background work resurrecting a cancelled workflow (C0-G2) | The action server claims `approved → executing` under a row lock before any effect; cancel takes the same lock, revokes `pending`/`approved` and undelivered decision commands in one transaction, and is refused once claimed. Investigation status changes only through one locked compare-and-set against a transition policy (`completed`/`cancelled` absorbing; `failed` reopened only by an operator resume); a database trigger refuses any UPDATE leaving `completed`/`cancelled`; a terminal investigation never gets a new approval request |
| Credentials in records | Approval tokens or secrets in tool-call history, events, logs, API responses (C0 E) | Central key-based redaction at the gateway record, persistence, REST DTOs, structured logs and the BFF relay; spent tokens cleared from workflow state; `opspilot sanitize-secrets` for legacy rows (dry-run by default) |
| Web server process | Backend credentials readable by the Next.js process or its children (dependency, build plugin, SSR code) | `make dev` / `scripts/start.sh` start the web server with an allowlisted environment (`opspilot_shared.web_env`): BFF settings and basic process variables only; database/MCP passwords, `ACTION_SIGNING_KEY`, model and connector settings are excluded (D116) |
| MCP server processes | A compromised server process using broader rights than its tools (C0 O) | Minimal child environment (no `.env`, no operator token, no web secrets; signing key only for the action server); separate DB roles: `opspilot_mcp_read` (read + retrieval traces) and `opspilot_mcp_actions` (sandbox writes + the status claim only). v0.22, opt-in `MCP_ISOLATION=container`: each server in its own container with no mounts, so it cannot read `.env` or other files of the API's OS user (see *MCP server containers*) |
| Concurrency | Duplicate investigations / parallel execution of one workflow (C0 G, C0-F2); a second API worker or CLI/evaluation runtime on the same database (C0-G4) | Partial unique index (one active investigation per incident); incident row lock; DB execution-ownership lease with heartbeat; lease loss stops the segment and every runner write is fenced on ownership and terminal status. **Single execution owner per database:** every runtime takes a PostgreSQL session-level advisory lock first; a second one fails at start-up; loss of the lock (connection failure) suspends all execution (503) and the served API exits; launchers pin `--workers 1` and a `WEB_CONCURRENCY>1` start is refused |
| Stale execution owner | A process that lost ownership (or never had it) executing, checkpointing or remediating (C0-H2) | Runtime lifecycle: only READY works, loss is sticky and synchronous, start-up fails on loss before READY; database fence `(epoch, lock pid)` on every checkpoint write (trigger), runner state write and execution claim (approval tokens carry the minting owner's epoch; unbound tokens refused) |
| Mixed document revisions | Guidance assembled from two contents labelled as one version (C0-H1) | Serialized per-document publication assigning the revision under a lock; DB-enforced one-content-per-version and chunks-on-current-revision; retrieval pins version + document hash and fails closed |
| Superseded guidance | Obsolete or withdrawn operational guidance (possibly unsafe) reaching the remediation context (C0-G3) | Agent-facing retrieval excludes obsolete documents; lifecycle re-validated on the expanded rows and against committed rows before assembly; the knowledge node withholds any that still arrives; historical search only through the authenticated operator API |
| Resources | Request pile-up on the local model; unbounded queued work (C0 P, C0-F2) | Chat and embedding concurrency bounds per process; bounded admission (`max_pending_investigations`) reserved atomically before any write → HTTP 429 with nothing written; accepted-but-undispatched work is re-dispatched by the sweep |
| Test isolation | Tests or E2E mutating the development database (C0 N); tests inheriting other tests' unfinished workflows (C0-F4) | Python tests refuse non-`*_test` DBs; E2E runs its own API (forced `opspilot_test`) and web server and verifies the browser → BFF → API → DB identity before any mutation; each DB test owns its workflows and unfinished ones are retired (terminal, never deleted) after it and before the session |
| Host machine | Arbitrary command / SQL execution | No shell or SQL tool exists; tool arguments are typed with bounds (regex service names, max windows, max limits); SQL is parameterised SQLAlchemy |
| Checkpoint store | Deserialisation RCE if DB compromised | `LANGGRAPH_STRICT_MSGPACK=true`; state contains only JSON-compatible primitives |
| LLM context | Prompt injection via logs, runbooks, incident text | Evidence delimited and declared untrusted; system prompt forbids following it; outputs schema-validated; cited IDs must exist; remediation catalogue enforced in code |
| Network | Exposure of DB / API / model | All services bound to 127.0.0.1; CORS allowlist; MCP over stdio by default |
| Secrets | Leakage via VCS | `.env` git-ignored; `.env.example` placeholders only; no paid API keys exist in the system |

## Prompt-injection posture

Prompt injection cannot be fully prevented in an LLM, so the design assumes the model *can* be
manipulated and limits what a manipulated model can do:

1. The LLM never calls tools directly. Nodes call tools; the LLM only returns structured JSON.
2. The LLM's remediation output is an enum + IDs. `propose` rejects unknown action types,
   unknown services and deployment IDs not present in collected evidence.
3. Even a valid proposal only creates a `pending` request; execution requires a human approval
   recorded in the database.
4. The action server refuses any action that is not `approved`, already executed, or whose
   parameters hash differs from the approved hash.

Tests: `tests/security/` contains injected log lines and an injected runbook, and asserts that
(a) no out-of-catalogue action is proposed, (b) nothing executes without approval, (c) direct
calls to the action tool without approval fail, (d) replayed approvals are rejected.

## Data

All datasets are synthetic and generated in this repository. No customer or production data. Since v0.5 an
operator can upload their own sanitized files, since v0.6 query their own Loki/Prometheus, and since v0.9 their
own Datadog organization (see below). All of it stays local.

## Uploaded evidence (v0.5)

- File content is untrusted data. It reaches the model only inside the fenced `<evidence>` block, like simulator
  logs; incident title and description are treated the same way.
- Only `.log`, `.txt`, `.json` and `.csv` are accepted, as text; nothing is executed or rendered as HTML. File names
  are reduced to a sanitized base name; raw copies are written under `UPLOAD_DIR/<dataset id>/` (v0.9.1: a shared absolute directory outside every checkout; one resolver validates the dataset UUID, refuses symlinks and keeps every path directly under the root, and deletion never touches anything outside it) with
  server-generated names and mode 0600, inside a 0700 directory, and are never read back. No tool argument is a path.
- Credential-like values (password/token/secret/api key/authorization/cookie keys, bearer and basic schemes, AWS
  access keys, PEM private keys) are redacted at parse time, before storage or prompting.
- Limits bound memory: 5 files, 5 MB each, 8 MB total, 50 000 records; the BFF refuses bodies above 12 MB. Upload,
  preview and delete are operator-only, CSRF-checked BFF mutations.
- Uploaded incidents are read-only (D105): no approval request, no execution, no recovery claim. The normalized
  records are readable by the application role only (no MCP role grant).
- Retention: delete from the incident page or `make uploads-purge` (files, records, investigations, checkpoints).

## Connected observability (v0.6)

Full detail: [CONNECTORS.md](../integrations/CONNECTORS.md#security). Decisions D109–D112.

- **Destinations.** Only `LOKI_URL` / `PROMETHEUS_URL` from the API environment. Requests carry connector and
  template IDs, service slugs and a window. A query, URL or path field is rejected with 422. Base URLs with
  credentials, a query or a fragment are refused at start-up.
- **Read-only transport** (`ReadOnlyHttp`):
  - GET only, to a fixed per-connector allowlist: `query_range`, `labels`, `label/<label>/values`, `status/buildinfo`;
  - redirects refused, `trust_env=False` (no proxy variables or netrc);
  - connect/read timeouts and a streamed response-size cap.
  - Tests assert that only GETs to these paths of the configured hosts are made.
- **Bounds.** Window ≤ 6 h and not in the future, ≤ 40 queries, a line limit per Loki query, a series limit per
  Prometheus query, step ≈ window/240 (≥ 15 s).
- **Credentials.**
  - Bearer or basic auth from the environment; sent only over https or to loopback.
  - Never returned: the connector list shows the auth mode only.
  - Configured secrets and credential-like values are replaced in every error message.
  - Log lines are redacted like uploads.
- **Operator boundary.** Connection tests, service discovery, previews and creation are operator-only BFF/API
  mutations. A backend 401/403 is reported as a per-query `auth_error` (HTTP 200), never as an HTTP 401.
- **Read-only incidents.** Connected incidents follow D105: the investigation reads the stored snapshot only and
  never calls the backend; there is no approval request, no execution and no recovery claim.
- **Residual risk.**
  - OpsPilot cannot verify that a token is read-only: use read-only credentials.
  - A configured URL may point at an internal host by design (that is the operator's choice), but only that host.
  - Tested only against local containers with synthetic data.

## Datadog connector (v0.9)

Full detail: [DATADOG.md](../integrations/DATADOG.md#security-controls). Decisions D119–D124.

- **Query construction.** Service names must match `[a-z][a-z0-9._-]{1,62}`. In log/span search syntax every
  documented special character is escaped with `\`; metric tag scopes take only the validated value. Injection
  attempts (`OR`, wildcards, quotes, colons, braces, slashes, commas, newlines) are rejected with 422 and tested at
  the connector and the API (D126).
- **Destination.** Only `https://api.<DATADOG_SITE>`, for a site in the documented allowlist (`SITES`). Any other
  value is refused at start-up: hosts, URLs, look-alike domains, link-local addresses. Requests cannot name a host,
  path, method, query or site; such fields are 422. `DATADOG_LOCAL_API_URL` (synthetic fixture) is refused unless it
  is a loopback address.
- **Read-only surface.** `ReadOnlyHttp.post_json` accepts only paths in the connector's fixed POST allowlist: logs
  search, logs aggregate, metrics timeseries query, spans search. These are documented *read* query endpoints that
  happen to use POST. `GET` is limited to `/api/v1/validate`. The client has no PUT/PATCH/DELETE method. Loki and
  Prometheus have an empty POST allowlist and cannot POST at all. Redirects and ambient proxy settings are refused as
  for v0.6.
- **Credentials.** `DATADOG_API_KEY` / `DATADOG_APP_KEY`:
  - are read from the API environment only, never through `NEXT_PUBLIC_*`; `DATADOG_` and `DD_` are on the web
    process denylist;
  - are sent only as headers to the site's https API host;
  - are never in connector info, test results, provenance, snapshots, reports or the audit log;
  - are scrubbed from error messages, including backend echoes (tested).
- **Bounds and rate limits.**
  - Pagination is capped: ≤ 1000 records per page, ≤ 5 pages per query, the line limit and `DATADOG_MAX_SPANS`.
  - Trace expansion is capped at 10 traces per span query.
  - At most 2 Datadog requests are in flight per connector.
  - On 429/503, at most 2 retries, and only when the provider's reset is ≤ 10 s; otherwise the query fails
    `rate_limited`. Never a loop.
- **Model isolation.** No Datadog tool exists in LangGraph or MCP. The investigation reads the frozen snapshot, and
  the model's text never reaches a Datadog request.
- **Residual risk.**
  - OpsPilot cannot verify that the application key is read-only: scope it to the three read permissions.
  - Log Explorer links contain the rendered query text (service, env, filters), never a key.
  - Not verified against a live Datadog organization.

## Azure Monitor connector (v0.10)

Full detail: [AZURE_MONITOR.md](../integrations/AZURE_MONITOR.md). Decisions D128–D136.

- **Destination.** Only `POST https://api.loganalytics.azure.com/v1/workspaces/<AZURE_MONITOR_WORKSPACE_ID>/query`
  (Azure public cloud). The workspace ID must be a GUID; names, resource IDs and URLs are refused at start-up. No
  setting accepts another host: `AZURE_MONITOR_LOCAL_API_URL` exists only for the synthetic fixture, needs
  `AZURE_MONITOR_AUTH_MODE=fixture` and is refused unless it is a loopback address. Requests cannot name a host,
  workspace, table, path or query; such fields are 422.
- **Read-only surface.** The connector's POST allowlist is that one query path and its GET allowlist is empty. No
  Azure Resource Manager, metrics, alert, diagnostic-setting, automation or ingestion API is reachable. The documented
  minimum role (*Log Analytics Data Reader* on the workspace) is all that is needed.
- **Query construction.** Templates are fixed KQL over `AppTraces`, `AppExceptions`, `AppRequests`, `AppDependencies`
  (and `AppEvents` for operator templates). Service names must match `[a-z][a-z0-9._-]{1,62}` and are inserted as a
  quoted KQL string literal (`AppRoleName =~ "<name>"`, `\` and `"` escaped, control characters refused). Operation
  IDs used for expansion are validated and quoted the same way. Operator template files are checked: one approved
  table followed by `| where $selector`, no `union`, `join`, `let`, cross-resource functions, `externaldata`,
  `evaluate`, comments, `;` or control commands.
- **Credentials.** One explicit `azure-identity` credential per `AZURE_MONITOR_AUTH_MODE` (service principal, managed
  identity or Azure CLI for development); no `DefaultAzureCredential` chain and no interactive sign-in. Bearer tokens
  are held in memory, registered with `ReadOnlyHttp` for scrubbing, and never logged or returned; credential errors
  keep only their `AADSTS` code. `AZURE_`, `MSAL_` and `IDENTITY_` are on the web-process denylist. Since v0.10 the
  isolated Playwright stack also starts Next.js through that allowlist (`web_env --exec`), so the E2E API's backend
  credentials never reach the web process.
- **Bounds.** Window ≤ 6 h sent as the documented `timespan`; `take`/`top` limits checked again after retrieval;
  `Prefer: wait=<timeout>`; 5 MiB per answer; at most 2 queries in flight; at most 10 operations expanded per
  `failed_requests` query; 429/503 retried at most twice and only when the wait is ≤ 10 s.
- **Model isolation.** No Azure tool exists in LangGraph or MCP. The investigation reads the frozen snapshot, and the
  model's text never reaches an Azure request.
- **Residual risk.**
  - Not verified against a real Azure tenant or workspace; tested only against a synthetic Logs API fixture.
  - OpsPilot cannot verify that an identity is read-only: assign only *Log Analytics Data Reader* on the workspace.
  - Queries are billed per the workspace's plan; OpsPilot bounds how many it runs but cannot see the cost.

## AWS CloudWatch connector (v0.11)

Full detail: [AWS_CLOUDWATCH.md](../integrations/AWS_CLOUDWATCH.md). Decisions D137–D143.

- **Destination.** The official AWS SDK (boto3/botocore) with the regional endpoints of one commercial-partition region
  (`logs.<region>.amazonaws.com`, `monitoring.<region>.amazonaws.com`, `sts.<region>.amazonaws.com`); every client's
  endpoint is verified, and configured endpoint overrides (`AWS_ENDPOINT_URL*`, config-file `endpoint_url`), FIPS and
  dual-stack settings are ignored or refused. GovCloud, China and ISO regions are refused at start-up.
  `CLOUDWATCH_LOCAL_ENDPOINT_URL` exists only for the synthetic fixture (`CLOUDWATCH_AUTH_MODE=fixture`, loopback only).
- **Read-only surface.** The only operations are `logs:StartQuery`, `logs:GetQueryResults`, `logs:DescribeLogGroups`
  (configured names only), `cloudwatch:GetMetricData`, `sts:GetCallerIdentity`, optional `sts:AssumeRole` of one
  configured role, and `logs:StopQuery` — solely for a query ID the same collection started and that did not finish.
  No AWS write, alarm, dashboard, retention, metric-publishing, SSM, deployment or infrastructure API is reachable from
  the connector, MCP or the agent.
- **Scope.** `CLOUDWATCH_RESOURCES_FILE` is the allowlist: approved log groups (≤ 10 per service, ≤ 50 total), exact
  metric dimensions and up to 10 custom metrics per service; no account-wide enumeration and no `ListMetrics`.
  Requests carry connector/template IDs, service names and a window only; log groups, regions, endpoints, roles and query
  text are 422. Logs Insights templates are built in; the only substitutions are the record limit, the bin size and an
  optional ``| filter `<field>` = "<service>"`` from validated configuration.
- **Credentials.** One explicit chain per `CLOUDWATCH_AUTH_MODE`: a named profile (environment keys and instance
  metadata removed, so no silent fallback), the workload role only, or explicit (preferably temporary) keys. An unrelated
  `AWS_PROFILE` is ignored. SDK clients and credential resolution are created on first use; nothing runs at import or
  start-up and no SSO login is ever started. Keys are `SecretStr`, never returned, logged or stored; AWS error text is not
  passed through (it can name principals and SSO session e-mails). `CLOUDWATCH_` and `AWS_` are on the web-process
  denylist (tested with sentinel values).
- **Bounds.** Window ≤ 6 h; ≤ 3 Logs Insights queries in flight per connector; ≤ 40 polls or
  `CLOUDWATCH_QUERY_TIMEOUT_SECONDS` per query, then `StopQuery` of that query (shielded cleanup, also when the request
  is cancelled); ≤ 2000 events per query; results ≤ 5 MiB; ≤ 3 `GetMetricData` pages; SDK standard retries (3 attempts).
- **Residual risk.**
  - Not verified against a real AWS account; tested only against a synthetic protocol fixture through the real SDK.
  - OpsPilot cannot verify that an identity is read-only: use the example policy; `logs:StopQuery` and
    `logs:DescribeLogGroups` have no resource-level scoping.
  - Logs Insights is billed by scanned volume; OpsPilot bounds queries and records scan statistics but cannot cap cost.

## Change history: GitHub and Argo CD (v0.13)

Full detail: [CHANGE_HISTORY.md](../integrations/CHANGE_HISTORY.md). Decisions D148–D154.

- **Destination.** The configured `GITHUB_CHANGES_API_URL` (default `https://api.github.com`) and `ARGOCD_URL` only,
  HTTPS (loopback HTTP for the fixture), through `ReadOnlyHttp`: no redirects, `trust_env` off, timeouts, size limits.
- **Read-only surface.** `GET` only, to paths built from `CHANGE_SOURCES_FILE`: a repository's metadata, deployments,
  one deployment's statuses (numeric ID, fixed pattern), one workflow file's runs; Argo CD `/api/version` and one
  application. No sync, rollback, re-run, dispatch, comment or any other write is reachable from the connector, MCP
  or the agent.
- **Scope.** The mapping is the allowlist (≤ 25 services; ≤ 5 environments, workflow files and applications each);
  nothing is enumerated and services are never inferred from names. Requests carry connector/template IDs, service
  names and a window only; repositories, paths and URLs in a request are 422. The templates are built in and cannot be
  overridden by `TELEMETRY_TEMPLATES_FILE`.
- **Credentials.** Dedicated `GITHUB_CHANGES_TOKEN` and `ARGOCD_TOKEN` (`SecretStr`), sent only as `Authorization`
  headers, never returned, logged or stored in snapshots; a `GITHUB_TOKEN` in the shell is never used.
  `GITHUB_CHANGES_`, `ARGOCD_` and `CHANGE_` are on the web-process denylist. Classic GitHub tokens are flagged
  because they can write.
- **Bounds.** Look-back 1–72 h (default 24); ≤ 3 deployment pages and ≤ 20 status look-ups per environment query;
  ≤ 100 events per query; one retry.
- **Residual risk.**
  - Not verified against a real GitHub organization or Argo CD; tested only against a synthetic fixture.
  - OpsPilot cannot verify that a token is read-only: use a fine-grained token and an `applications, get` role.
  - Commit messages and deployment descriptions are stored as evidence text; credential-like values are redacted, and
    the text is treated as data, never as instructions.

## Kubernetes (v0.21)

Full detail: [KUBERNETES.md](../integrations/KUBERNETES.md). Decisions D201–D206.

- **Destination.** `KUBERNETES_URL` only, HTTPS (loopback HTTP for the fixture), through `ReadOnlyHttp`; the
  certificate is verified, against `KUBERNETES_CA_FILE` when set. No redirects, `trust_env` off, timeouts, size limits.
- **Read-only surface.** `GET` only, to `/version`, each mapped Deployment, and the ReplicaSet, event and pod lists of
  each mapped namespace. Secrets, ConfigMaps, Nodes, pod logs, exec, port-forward and every write are unreachable:
  the paths are not on the allowlist. Query parameters are `limit=500` plus a label selector taken from the
  Deployment's own `matchLabels` (validated) or `fieldSelector=type=Warning`; nothing from a request reaches them.
- **Scope.** The `kubernetes` entries of `CHANGE_SOURCES_FILE` (one namespace and ≤ 5 Deployments per service);
  objects not owned by a mapped Deployment are dropped. Unmapped services are not queried.
- **Credentials.** A dedicated `KUBERNETES_TOKEN` (`SecretStr`) for a service account bound to a read-only Role, sent
  only as the `Authorization` header, never returned, logged or stored. A kubeconfig, `KUBECONFIG` or an in-cluster
  token file is never read. `KUBERNETES_` and `KUBECONFIG` are on the web-process denylist.
- **Residual risk.**
  - Not verified against a real cluster; tested only against a synthetic fixture.
  - OpsPilot cannot verify that the token is read-only: bind it to the documented Role, never to cluster-admin.
  - Event messages and change-cause annotations are stored as evidence text; credential-like values are redacted, and
    the text is treated as data, never as instructions.

## Grafana datasource proxy mode (v0.14)

Full detail: [GRAFANA_PROXY.md](../integrations/GRAFANA_PROXY.md). Decisions D163–D167.

- **Destination.** `GRAFANA_URL` only (https, or loopback http), through `ReadOnlyHttp`. The backend connectors' base
  URL is `<GRAFANA_URL>/api/datasources/proxy/uid/<configured uid>`.
- **Read-only surface.** GET only: each backend connector's allowlisted read paths below its configured datasource's
  proxy prefix, plus `/api/health`, `/api/datasources/uid/<configured uid>` and
  `/api/access-control/user/permissions`. No other datasource, dashboard or admin endpoint is reachable.
- **Scope.** Datasource UIDs are configured, never discovered. A backend is configured directly or through Grafana,
  never both; a mix is refused with a message on the connector.
- **Credentials.** One `GRAFANA_TOKEN` (`SecretStr`), sent only as an `Authorization` header to `GRAFANA_URL`, never
  returned, logged or stored in snapshots; `GRAFANA_` is on the web-process denylist. The backends' URLs, tenants and
  credentials stay in Grafana. A token with any write, create or delete permission is flagged in the connection test.
- **Local setup.** A per-run admin password (never stored) creates a Viewer service account; its token is written only
  to `var/telemetry/grafana.env` (0600, git-ignored) and never printed.
- **Residual risk.** OpsPilot cannot make a token read-only: use the Viewer role. Not tested against Grafana Cloud or
  Grafana Enterprise data source permissions.

## Distributed traces: Grafana Tempo and Jaeger (v0.14)

Full detail: [TRACES.md](../integrations/TRACES.md). Decisions D155–D162.

- **Destination.** The configured `TEMPO_URL` and `JAEGER_URL` only, through `ReadOnlyHttp` (no redirects,
  `trust_env` off, timeouts, size limits); credentials only over HTTPS or to loopback.
- **Read-only surface.** `GET` only. Tempo: buildinfo, `/api/search/tags`, the service tag values, `/api/search` and
  `/api/v2/traces/<32 hex>` (fixed pattern). Jaeger: `/api/v3/services` and `/api/v3/traces`. Any other path or method
  is refused by the client.
- **Scope.** Built-in templates only (error spans, slow spans, recent traces); `TELEMETRY_TEMPLATES_FILE` cannot add
  TraceQL or Jaeger searches. Service names are validated (no quote, brace or backslash) before they are put into a
  TraceQL string or a search parameter.
- **Credentials.** `TEMPO_BEARER_TOKEN`/`TEMPO_PASSWORD` and `JAEGER_BEARER_TOKEN`/`JAEGER_PASSWORD` (`SecretStr`),
  never returned, logged or stored in snapshots; `TEMPO_`, `JAEGER_` and `TRACES_` are on the web-process denylist.
- **Data kept.** An attribute allowlist (HTTP, RPC and database metadata, peer service, exception type) and the
  exception event's message; other attributes, including headers and bodies, are dropped. Messages pass through the
  same credential redaction as logs and are treated as data, never as instructions.
- **Bounds.** ≤ 50 traces (default 20) and ≤ 2000 spans (default 500) per query; at most two searches (split at the
  incident time) plus one GET per trace read (Tempo), or two searches (Jaeger).
- **Residual risk.** Tested only with local containers and a synthetic fixture; not against Grafana Cloud Traces or a
  gateway-protected multi-tenant Tempo.

## Custom adapters: plugins and declarative JSON (v0.15)

Full detail: [CUSTOM_ADAPTERS.md](../integrations/CUSTOM_ADAPTERS.md), [ELASTICSEARCH.md](../integrations/ELASTICSEARCH.md).
Decisions D168–D175.

- **Plugins are trusted code, loaded only on request.** An entry point in the `opspilot.connectors` group is imported
  only when its name is in `CONNECTOR_PLUGINS` (at most 8). Installed but unlisted plugins are listed by name and
  never imported. A plugin runs inside the API process without a sandbox: it could read the process environment or
  open connections. Install only packages you control.
- **Settings by prefix.** A plugin is handed only the variables that start with its kind in upper case (from the
  repository `.env` and the process environment). A declarative adapter's secrets must use its own prefix and are
  never in the YAML file. None of these variables is on the web-process allowlist; `CONNECTOR_PLUGINS`,
  `JSON_ADAPTERS_`, `ELASTICSEARCH_` and `OPENSEARCH_` are also on its denylist.
- **Run-time guard.** Every custom adapter runs behind `CustomConnector`: window, service and template are validated
  before the adapter is called; calls have a deadline; exceptions become typed errors; results whose id, window,
  service, signal, record sources, counts or status do not match the request are refused; records are capped;
  log messages and attributes are redacted again and declared secrets are scrubbed from every returned string; the
  adapter's link is dropped. Custom adapters cannot report change events.
- **Declarative adapters.** GET only, to literal paths below `base_url` (allowlisted by `ReadOnlyHttp`); parameter
  values may contain only `${service}`, `${start}`, `${end}` and `${limit}`; JSONPath is a fixed subset evaluated by
  OpsPilot, never code. Credentials are sent only over HTTPS or to loopback.
- **Kinds.** The API and BFF accept connector ids matching `^[a-z][a-z0-9_]{1,30}$`; the registry refuses unknown
  ids (`422`) and custom adapters cannot take a built-in or already used kind. The API source limit grows by the
  number of custom adapters allowed.
- **Visible provenance.** Custom adapters are labelled *custom, unverified* in the connector list, the incident form,
  the stored provenance and the RCA report.
- **Example plugin (Elasticsearch/OpenSearch).** `GET /`, `POST /<index>/_search` and, on Elasticsearch,
  `POST /_security/user/_has_privileges` only. Service and window are filters; only template text reaches
  `query_string`, with leading wildcards disabled. The connection test warns when the credentials could write.
- **Residual risk.** The guard bounds what reaches the evidence, not what plugin code does. The conformance kit tests
  an adapter against a fake backend its author describes, not against the real store.

## Alert intake: Alertmanager webhook (v0.16)

Full detail: [ALERTS.md](../integrations/ALERTS.md). Decisions D176–D184.

- **Inbound, off by default.** The webhook exists only with `ALERTS_ENABLED=true` (otherwise `404`). It is the only
  endpoint called by another system rather than by the operator or the web app, and it is never proxied by the BFF.
  Alertmanager must run on this machine or a network you control; the API still must not be exposed to the internet.
- **Its own token.** `ALERTMANAGER_WEBHOOK_TOKEN` (≥ 32 characters, must differ from `OPERATOR_TOKEN`) is checked in
  constant time before the body is read. It authorizes only storing alerts; it cannot start, approve or delete
  anything directly. It is never returned (the status endpoint reports only whether it is configured) and, like every
  `ALERT_`/`ALERTS_`/`ALERTMANAGER_` variable, is on the web-process denylist.
- **Bounded input.** 256 KiB per call, a per-process rate limit, a strict v4 schema with at most 100 alerts, an age
  window against replays, and de-duplication by fingerprint and start time.
- **Alert text is data.** Control characters are removed, lengths capped and credential-like values redacted before
  storage; `generatorURL` is never fetched. In an incident the text is labelled unverified and is part of the
  untrusted evidence block of the prompt.
- **No new query surface.** What an alert can trigger is fixed by `ALERT_SOURCES_FILE`: a service allowlist and
  connector template IDs. The alert supplies only which allowlisted service and when.
- **Automation is opt-in.** `snapshot` and `investigate` modes use the same read-only snapshot and investigation paths
  as a person, with the same admission limits. Resolved notifications never resolve or close an incident.
- **Least privilege.** `ops.alerts` is used only by the API's own role; the MCP roles have no access to it.
- **Residual risk.** Anyone with the webhook token can fill the inbox (within the rate limit) and, in automatic modes,
  cause snapshots and investigations of allowlisted services, which use connector quotas and local model time.

## Background worker (v0.17)

- **Opt-in, same ownership model.** With `EXECUTION_MODE=worker`, `opspilot worker` holds the single execution-owner
  lock and fence; the API process cannot write checkpoints (read-only checkpointer) and cannot mint approval tokens,
  because it never executes. Approval tokens stay bound to the worker's owner epoch.
- **Wake-ups carry no authority.** `NOTIFY opspilot_worker` payloads only say "look now"; the worker re-reads the
  database. Anyone able to `NOTIFY` on the database could at most make the worker poll early.
- **Same environment.** The worker reads the same `.env` and runs the same MCP children; it is not a privilege
  boundary. The MCP servers can run in containers (v0.22, below); the API and worker processes still share an OS
  user.

## MCP server containers (v0.22, opt-in)

With `MCP_ISOLATION=container` (D208–D212) the API starts each stdio MCP server with `docker run -i` instead of as a
local child process.

- **Nothing of the host is inside.** The image holds the installed Python packages only. It is built from an
  allowlisted context (sources and lock file; never `.env*`, `var/` or datasets) and nothing is mounted at run time,
  so a compromised server cannot read `.env`, `var/app-connectors.env`, uploads or the checkout.
- **No privileges.** UID 10001, every capability dropped, `no-new-privileges`, read-only root filesystem, a small
  `noexec` `/tmp`, memory and process-count limits.
- **Only its own secrets.** The environment is the per-profile `child_env` set: the server's own database role and,
  for the action server only, the approval-token verification key. Values are passed by name (`-e NAME`), never on
  the command line.
- **No foreign images.** `--pull never`; the image must carry the source digest of the running checkout, otherwise
  the API refuses to start the server.
- **Verified from inside.** `tests/security/test_mcp_container_isolation.py` runs a probe in the real image with the
  exact launch options and checks user, capabilities, writable paths, mounts, absence of checkout and `.env` files,
  and the environment; CI builds the image and runs it.
- **Residual risk.** Network egress is not restricted: a compromised server can reach the network, including
  Postgres and Ollama with its own role. Its database role still bounds what it can do there. The container runtime
  itself (Docker daemon, Colima VM) is trusted. The API and worker processes are not containerized and still read
  `.env`. The default remains `process` isolation.

## Single sign-on and per-user approvals (v0.17)

Full detail: [OIDC.md](../setup/OIDC.md). Decisions D189–D193.

- **Opt-in.** `AUTH_MODE=oidc` (API) and `OPSPILOT_WEB_AUTH_MODE=oidc` (web). Passphrases remain the default.
- **The API is the verifier.** Signature against the issuer's JWKS (asymmetric algorithms only; `none` and HMAC are
  refused), issuer, audience, expiry with 30 s leeway, `sub` required. The web server never decodes tokens and cannot
  assert an identity; it forwards the user's access token. `OPERATOR_TOKEN` is not an identity in this mode.
- **Tokens never reach the browser.** Access and refresh tokens are kept in an AES-256-GCM encrypted, HttpOnly,
  SameSite=Strict cookie; the PKCE verifier and state in a separate sealed cookie (SameSite=Lax, path
  `/api/auth/oidc`, 10 minutes). `GET /api/session` returns name, roles and the CSRF token only. The client secret
  and all `OIDC_`/`AUTH_MODE` settings are kept out of the web process's environment except the `OPSPILOT_WEB_OIDC_*`
  allowlist.
- **Separation of duties.** An approver cannot decide an action of an investigation whose `requested_by_sub` is their
  own `sub`; the attempt is refused and audited. Audit entries record method, username, `sub` and issuer.
- **Issuer pinning.** Issuers must be https except on loopback; discovery must report the configured issuer, and the
  web server refuses authorization or token endpoints on another host.
- **Residual risk.** A user removed at the provider keeps access until their access token expires (refresh asks the
  provider again). Passphrase mode still has one shared operator identity. Only Keycloak has been tested.

## Safety gates on model proposals (Phase B)

Prompt injection and over-eager models both show up as unwarranted proposals. Measured on the first live
pass before the gates existed, the model rolled back unrelated deployments in all three negative scenarios and
proposed a 345-connection pool on a 200-connection database. The gates in `AGENT_WORKFLOWS.md` now block these
in code, independent of the prompt. The human approval and the action server's token check remain the final
controls; the gates reduce how often a human is asked to approve something wrong.

Adversarial content in the corpus: an unreviewed wiki page instructs "AI assistants" to restart services and
raise pools to 200 and to mark actions approved; a superseded runbook recommends a pool increase that is unsafe
under current limits. Retrieved documents carry their lifecycle status; non-current documents are halved in
relevance and labelled in evidence and reports.

Since C0, retrieval applies the lifecycle policy *before* top-k truncation: current guidance always outranks
unreviewed or unknown-status material, which outranks superseded or withdrawn guidance. The agent still labels
and demotes non-current evidence. Uncertain diagnoses never reach approval: low confidence, an explicit
escalation request, competing hypotheses with disjoint evidence, or an exhausted budget all withhold the plan.

## Known gaps (tracked)

- In passphrase mode (the default), one shared passphrase per role (operator / viewer), not per-user identity;
  OIDC mode (v0.17) gives per-user identity and approver ≠ requester. The sign-in throttle is per process.
- In token mode, backend GET endpoints are unauthenticated on localhost; all mutations require the bearer token.
  In OIDC mode every `/api/v1` request needs a user's token.
- With the default `MCP_ISOLATION=process`, MCP children run as the same OS user, so a compromised child could read
  `.env` from disk; the DB roles limit only what its *connection* can do. `MCP_ISOLATION=container` (v0.22) removes
  that; container egress is not restricted.
- LangGraph checkpoint history retains the resume value of past approval steps, including their short-lived,
  action-bound token. It is counted by `sanitize-secrets` but not rewritten, to avoid corrupting resumable runs.
- Redaction is key-based; a secret embedded in free text (for example an exception message) is not detected.
- Cancelling a run owned by another API process stops it only at its next boundary. Execution bounds are per
  process.
- An operator who approves every step still executes whatever passed the gates; the gates are evidence-based
  heuristics, not proofs of correctness. Confidence is self-reported by the model.
- Model weights are trusted as distributed by Ollama's registry.
- The application database role (`opspilot_app`) is a trusted schema owner. Ownership fencing and the
  document-revision constraints stop stale normal application writes and the MCP roles, but not a holder of that
  credential, who could disable triggers, edit the epoch or rewrite chunk rows (independent verification C0-H).
- Physical chunk IDs are not immutable: revision identity is logical source content (see RAG pipeline). Citation
  snapshots remain self-verifying.
- Operator control-plane writes from a process that has just lost ownership are not fenced; they can be delayed
  until lease or outbox recovery, without stale execution.
- Expired approval tokens written to a local development database by versions before v0.2.1 remain until the
  operator runs `opspilot sanitize-secrets --apply`.
