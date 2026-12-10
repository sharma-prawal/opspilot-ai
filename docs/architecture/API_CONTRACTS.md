# API Contracts

FastAPI serves interactive docs at `http://127.0.0.1:8000/docs` and the schema at `/openapi.json`
(the authoritative contract; this page summarises it). All bodies are JSON.

## Conventions

- **Long-running work** returns `202 Accepted` with an operation ID (`investigation_id`) and a
  `status_url` to poll. Investigations run in a bounded background runner.
- **Errors** from domain logic: `{"error": {"class": "<error_class>", "message": "..."}}`.
  Request validation errors use FastAPI's standard `422` `{"detail": [...]}` with locations.
- **Status codes**:
  - `200/201/202` success;
  - `401` missing or invalid operator token (OIDC mode: missing or invalid access token);
  - `403` (v0.17, OIDC mode) the user lacks the role, or is the approver of an investigation they started
    (`forbidden`, "separation of duties");
  - `404` not found;
  - `409` state conflict: wrong status, params-hash mismatch, an active investigation already exists for the
    incident, already running, replay, or cancel refused after the execution claim;
  - `422` validation;
  - `429` admission limit reached (retry later; nothing was written). In worker mode: `MAX_PENDING_INVESTIGATIONS`
    investigations are already waiting for the worker;
  - `503` not ready, or `execution_owner_unavailable`: this process does not (or no longer) own execution for its
    database (C0-G4; another runtime holds the single-owner lock or the lock was lost).
- **Correlation**: send `X-Request-ID` (optional); it is echoed back and bound to every log line.
- **Auth**:
  - **Every POST** requires `Authorization: Bearer <OPERATOR_TOKEN>` (C0 H1); 🔒 marks them below.
  - GETs are unauthenticated on localhost.
  - The web UI never holds the token. Its BFF (`/api/ops/*`) requires a signed-in session for every call and,
    for mutations, also same-origin, a CSRF header (`x-opspilot-csrf`), `application/json` and the right role.
    It then injects the token server-side and takes decision/cancel identity from the session.
  - Session endpoints: `POST /api/session` (sign in), `GET /api/session`, `DELETE /api/session`.
  - **OIDC mode (v0.17, `AUTH_MODE=oidc`, [OIDC.md](../setup/OIDC.md))**: every `/api/v1` request, GET included, needs
    `Authorization: Bearer <access token>` from the configured issuer: viewer for reads, operator for changes, approver
    for decisions. `OPERATOR_TOKEN` is refused; `decided_by`/`actor` in bodies are ignored (the token names the user).
    `/health/live` and `/health/ready` stay open, `/health/dependencies` needs a viewer. The BFF forwards the user's
    token; sign-in is `GET /api/auth/oidc/login` → provider → `GET /api/auth/oidc/callback`.
- **Redaction**: free-form JSON in responses (tool-call arguments, event payloads, results, action parameters)
  passes the central credential redaction policy; credentials appear as `[REDACTED]`.
- **CORS**: allowlist from `CORS_ALLOWED_ORIGINS` (default: localhost:3000), methods GET/POST only.

## Health

| Method | Path | Description |
|---|---|---|
| GET | `/health/live` | process is up |
| GET | `/health/ready` | `200` when Postgres, Ollama (+ models), both MCP sessions and the execution-owner lock (C0-G4) are OK, else `503` |
| GET | `/health/dependencies` | detailed checks (pgvector version, migration head, KB size, missing models, MCP tool lists) + config incl. `execution_mode` |

v0.17 worker mode (`EXECUTION_MODE=worker`): `/health/ready` replaces the execution-owner check with a `worker` check,
ok when an `opspilot worker` holds the execution lock; it reports `holder` and `queued_investigations`. Without a
worker the API still accepts work (up to the backlog limit) but is not ready.

## Auth (v0.17)

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/auth/me` | token mode: `{"auth_mode": "token", "authenticated": false}`. OIDC mode: `{"auth_mode": "oidc", "authenticated": true, "username", "subject", "roles": ["approver"\|"operator"\|"viewer", …], "issuer"}`; `401` without a valid token, `403` with no OpsPilot role |

## System

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/system/overview` | counts by status (incidents, investigations, actions), complete-history `incident_sources` counts, KB size, model + budget config |
| GET | `/api/v1/system/identity` | `{"database", "test_database", "instance"}`; E2E refuses to mutate unless `*_test` + `e2e` |

## Knowledge

| Method | Path | Description |
|---|---|---|
| POST 🔒 | `/api/v1/knowledge/ingest` | `{"reindex": false}` → ingestion report (per-file outcome: created/updated/metadata_updated/unchanged/duplicate/failed) |
| GET | `/api/v1/knowledge/documents` | documents with version, status, duplicate_of, chunk count, hash |
| GET | `/api/v1/knowledge/ingestion-runs` | recent runs with stats |
| POST 🔒 | `/api/v1/knowledge/search` | `{"query", "mode": "hybrid"\|"vector"\|"keyword", "top_k", "filters": {"doc_types", "services", "tags"}}` → `SearchResponse`; explicitly authorised historical search: obsolete documents included, labelled and ranked last (the agent's MCP tools exclude them, C0-G3) |
| GET | `/api/v1/knowledge/queries/{query_id}` | retrieval trace: filters, ranked chunk IDs with vector/keyword ranks, latency, caller |

`RetrievedChunk`: `chunk_id, document_id, document_version, source_uri, title, doc_type, heading_path, snippet, score, vector_rank, keyword_rank, metadata`.

## Incidents

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/incidents?status=&limit=` | legacy array; default 50, limit 1–200; `created_at DESC, id DESC`; invalid bounds return 422 |
| GET | `/api/v1/incidents/search?q=&source=&status=&limit=&offset=` | complete-history search → `{items, total, limit, offset}`; see Pass A below |
| GET | `/api/v1/incidents/scenarios` | available simulator scenarios |
| POST 🔒 | `/api/v1/incidents/simulate` | `{"scenario": "INC-001"}` → `201` new environment + incident |
| POST 🔒 | `/api/v1/incidents/upload/preview` | v0.5. `{"files": [{"name", "content", "service"?}], "timezone", "incident_time"?, "service"?, "affected_services"}` → per-file reports (format, records by signal, rejected, issues), summary, coverage warnings, sample records. Stores nothing. `422` for unsupported types or exceeded limits |
| POST 🔒 | `/api/v1/incidents/upload` | v0.5. Preview body plus `title`, `description`, `service`, `severity`, `incident_time` → `201` incident with `evidence_source: "upload"` and `environment_id: null`. `422` if no file is usable or no log/metric/trace belongs to `service` |
| POST 🔒 | `/api/v1/incidents/connected/preview` | v0.6 (Datadog v0.9, Azure Monitor v0.10, AWS CloudWatch v0.11, GitHub/Argo CD v0.13, Tempo/Jaeger v0.14, Kubernetes v0.21). `{"sources": [{"connector": "loki"\|"prometheus"\|"datadog"\|"azure_monitor"\|"cloudwatch"\|"github"\|"argocd"\|"tempo"\|"jaeger"\|"kubernetes"\|<custom adapter kind> (v0.15: `^[a-z][a-z0-9_]{1,30}$`; an unknown kind → `422`), "templates": [ids]}] (one per connector at most, each once; at most 10 built-in + 8 custom), "service", "affected_services" (≤ 3), "start", "end" (timezone-aware, ≤ 6 h), "incident_time"?}` → `usable`, `summary` (records, services, time range, redactions), `queries` (provenance per query: id, connector, endpoint, rendered query, window, step/limit, status `ok`/`empty`/`error`, error kind, counts, truncated; v0.9: `signal`, `site`, `link`, `pages`; v0.10: `workspace`, `tables`; v0.11: `aws` (region, account, log groups, Logs Insights query ID, final status, polls, scan statistics, stopped/stop error, partial, `not_queried`, or metric definitions, period and status codes); v0.13: `changes` (repository, environments, workflows or applications, `lookback_hours`, `not_queried`; v0.21: `namespace`, `deployments`); v0.14: `traces` (matching and read traces, matched spans, trace and span caps, slow-span threshold, partial spans), `via` (Grafana proxy mode: Grafana URL, datasource UID and type; never the token)), `collected` (`log`, `metric`, `span` when a span-capable connector is selected, `event` when a change-history connector is selected), `warnings`, `samples` (incl. `span`), `series` (v0.9: returned metric points per service/metric, never resampled), and (v0.20, unless `CONNECTED_PREVIEW_REUSE_SECONDS=0`) `preview_id` and `preview_expires_at`. Stores nothing in the database; the snapshot is kept in the API process for reuse. Unknown fields → `422`; unknown template, window over the limit or in the future → `422`; connector not configured → `409`. Backend failures are per-query errors, never an HTTP 401 |
| POST 🔒 | `/api/v1/incidents/connected` | v0.6. Preview body plus `title`, `description`, `severity`, `incident_time` (required), `preview_id`? (v0.20) → `201` incident with `evidence_source: "connector"`, `environment_id: null`. With a `preview_id` that is unexpired, unused and matches the sources, templates, services, window and incident time exactly, the previewed snapshot is stored and no backend is queried again (audit `preview_reused`, `preview_age_seconds`); otherwise the queries run again. A `preview_id` is single use. `422` if nothing usable or nothing for `service`, or (v0.13) when only change history came back |
| GET | `/api/v1/incidents/{id}/dataset` | v0.5/v0.6. Files (uploads) or `queries` (connector snapshot), summary, samples and warnings of a read-only incident (`404` for simulator incidents) |
| POST 🔒 | `/api/v1/incidents/{id}/discard` | v0.5/v0.6. Deletes an uploaded or connected incident with its files, records, investigations and checkpoints; `409` for simulator incidents or while an investigation is active |
| GET | `/api/v1/incidents/{id}` | incident (v0.5: includes `evidence_source`; `environment_id` is null for uploads) |
| GET | `/api/v1/incidents/{id}/investigations` | investigations for the incident |
| POST 🔒 | `/api/v1/incidents/{id}/investigations` | start → `202 {"investigation_id", "status", "status_url"}`; `409` if one is already active (DB-enforced; concurrent duplicates answer 409 even at the admission limit); `429` at the admission limit, with nothing written. A `202` row is durable: if dispatch fails it is re-dispatched by the maintenance sweep |

## Alerts (v0.16)

| Method | Path | Description |
|---|---|---|
| POST | `/api/v1/alerts/alertmanager` | Alertmanager webhook (payload `version: "4"`). `Authorization: Bearer <ALERTMANAGER_WEBHOOK_TOKEN>` (not the operator token; checked before the body is read). → `{"received", "new", "repeated", "resolved", "too_old", "in_future", "invalid"}`. `404` when `ALERTS_ENABLED` is false; `401` bad token; `413` body over 256 KiB; `429` over `ALERT_RATE_LIMIT_PER_MINUTE`; `422` not a v4 notification (1–100 alerts, timezone-aware times). Never contacts a backend or the model; snapshots and investigations follow in the background by `ALERT_INTAKE_MODE`. Not proxied by the web app |
| GET | `/api/v1/alerts/status` | `enabled`, `token_configured` (never the token), `mode`, `webhook_path`, `max_age_hours`, `rate_limit_per_minute`, `routing` (`file` name, `service_label`, `services`, `rules` count, `merge_minutes`, `snapshot` with sources and whether each connector is configured), `problems` |
| GET | `/api/v1/alerts?state=&incident_id=&limit=` | newest first; `state` one of `inbox`, `unmapped`, `pending`, `processing`, `incident`, `investigating`, `waiting`, `failed`, `dismissed`; limit 1–500 (default 100). Each alert: `id`, `source`, `fingerprint`, `starts_at`, `ends_at`, `status` (`firing`/`resolved`), `alertname`, `severity` (SEV1–4), `severity_label`, `service` (null when unmapped), cleaned `labels` and `annotations`, `generator_url`, `state`, `problem`, `incident_id`, `investigation_id`, `notifications`, `received_at`, `last_seen_at`, `resolved_at` |
| GET | `/api/v1/alerts/{id}` | one alert; `404` if unknown |
| POST 🔒 | `/api/v1/alerts/{id}/dismiss` | → the alert with `state: "dismissed"` (audited `alert.dismissed`); `422` while it is being processed; `404` if unknown |

`POST /api/v1/incidents/connected` accepts an optional `alert_id` (v0.16): the new incident is linked to that alert
(audit `alert.opened`). `404` for an unknown alert; `409` if the intake is handling it (`pending`, `processing`,
`waiting`) or it already has an incident. Both are checked before any backend is contacted.

## Connectors (v0.6; Datadog v0.9; Azure Monitor v0.10; AWS CloudWatch v0.11)

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/connectors` | `connectors` (Loki, Prometheus, Datadog: `configured`, `signal`, `signals`, `endpoint` without credentials, `auth` mode, `tenant`, `service_label`, `templates` (with `signal`), `limits`; Datadog adds `site`, `fixture`, `env`, `log_indexes`, `permissions`, `read_only_endpoints`, `limits_extra`; Azure Monitor adds `workspace_id`, `auth_mode`, `cloud`, `fixture`, `tables`, `permissions`, `read_only_endpoints`, `limits_extra`; AWS CloudWatch adds `region`, `partition`, `auth_mode`, `profile` (name only), `role_arn`, `expected_account`, `fixture`, `log_groups`, `services` (mapping summary), `permissions.actions`, `read_only_endpoints`, `limits_extra` — never a key or token; or `problem`/`hint` when not configured), `template_problems`, `planned` (not implemented; empty since v0.15), `max_queries`. v0.15: custom adapters follow the built-in connectors with a `custom` object (`source` `plugin`\|`declarative`, `entry_point` or `file`, `package`, `version`, `docs_url`, `verified: false`) and templates with `source: "plugin"`; `custom_problems` (why an enabled plugin or declarative adapter was not loaded) and `available_plugins` (installed entry points not named in `CONNECTOR_PLUGINS`, never imported). No secrets |
| POST 🔒 | `/api/v1/connectors/{id}/test` | one build-info + auth probe → `{"status": "ok"\|"partial"\|"auth_error"\|"rate_limited"\|"unavailable"\|"error"\|"not_configured", "message", "version", "latency_ms", "signals"}`. Datadog (v0.9): API-key validation, then one minimal read per product; `signals.{log,metric,span}.status` is `ok`/`permission_denied`/`unsupported`/`rate_limited`/`unavailable`/`error`. Azure Monitor (v0.10): token, one `print` probe, then one `take 1` per table; status may also be `permission_denied`, and `tables.{AppTraces,AppExceptions,AppRequests,AppDependencies}` reports each table. AWS CloudWatch (v0.11): `sts:GetCallerIdentity` → `identity` (account, principal kind, role name, region; never the ARN), `DescribeLogGroups` on the configured groups, one 1-minute `fields @timestamp \| limit 1` Logs Insights query per existing group (≤ 10) and one `GetMetricData` probe → `log_groups.{<name>}` (`ok`/`unsupported` = not found/`permission_denied`/…) and `signals.{log,metric}`. `422` for an unknown connector (v0.15: any id matching `^[a-z][a-z0-9_]{1,30}$` reaches the registry, which refuses ids it does not know). A custom adapter's status passes through OpsPilot's guard (deadline, scrubbed message) |
| POST 🔒 | `/api/v1/connectors/{id}/services` | `{"start", "end"}` → `{"services": [values of the service label in the window], "error", "notes"}`. Datadog: one log aggregate over the `service` facet (top 50); `notes` report untagged logs and names that are not valid service slugs. Azure Monitor: one fixed `union isfuzzy=true` count by `AppRoleName` (top 50); `notes` report records without a role, mixed-case and unusable role names. AWS CloudWatch: the services of `CLOUDWATCH_RESOURCES_FILE` (never inferred); `notes` report log groups not found or not checkable and services without logs or metrics; no log or metric data is read |

## Investigations

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/investigations/{id}` | status, current step, result (classification, plan, rca, proposed_action, …), `executing_in_process` (worker mode: true while the worker owns the run) |
| GET | `/api/v1/investigations/{id}/events?after=` | ordered workflow events (node started/completed with tool + LLM call summaries, approvals, run lifecycle) |
| GET | `/api/v1/investigations/{id}/tool-calls` | every MCP tool invocation: arguments, status, latency, summary/error |
| GET | `/api/v1/investigations/{id}/evidence` | evidence items (kind, source tool, summary, data, citation, relevance) |
| GET | `/api/v1/investigations/{id}/actions` | action requests for this investigation |
| GET | `/api/v1/investigations/{id}/report` | `{"markdown", "status", "result"}`; `404` until finished |
| GET | `/api/v1/investigations/{id}/workflow` | live checkpoint view: `next` nodes, pending interrupts, queue, counts |
| POST 🔒 | `/api/v1/investigations/{id}/resume` | continue an `interrupted`/stalled run from its last checkpoint (`409` while awaiting approval — use approvals) |
| POST 🔒 | `/api/v1/investigations/{id}/cancel` | `{"actor"}`; revokes `pending`/`approved` actions and undelivered decision commands, then stops the run; `409` once an action is claimed for execution, or if already terminal |

Investigation status: `queued → running → awaiting_approval → running → completed | failed | cancelled`;
`interrupted` marks runs whose process died (resumable). C0-G2: `completed` and `cancelled` are absorbing (also
enforced by a database trigger); `failed` is reopened only by an explicit `/resume` (→ `interrupted` → `running`);
no background work (reconciliation, delivery, expiry, restart) ever leaves a terminal state.

## Approvals

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/approvals?status=pending\|approved\|rejected\|cancelled\|succeeded\|failed\|all` | action requests |
| GET | `/api/v1/approvals/{action_id}` | one action request incl. execution result and verification |
| POST 🔒 | `/api/v1/approvals/{action_id}/decision` | `{"decision": "approve"\|"reject", "params_hash": "<64 hex>", "decided_by", "comment"}` |

Approval tokens (C0-H2) also carry the minting execution owner's epoch and lock-session PID; the action server's claim
transaction refuses a token whose owner is no longer current, and tokens without an owner binding.

Decision validation (all server-side): action is `pending`; `params_hash` equals the stored hash and the
hash recomputed from stored parameters; the workflow is paused on this action; not currently executing;
compare-and-set `pending → approved|rejected`. OIDC mode (v0.17) also requires the approver role and that the
approver's `sub` differs from the `requested_by_sub` of the investigation (`403` otherwise, audited as
`action.decision_refused`). The decision and its delivery command are committed
together (outbox). At delivery an HMAC token (TTL `APPROVAL_TOKEN_TTL_SECONDS`) bound to
`(action_id, params_hash)` is minted; the MCP action server verifies it, then claims the action
(`approved → executing`) under a row lock before executing. Action status adds `executing`.

## MCP tools (internal contract)

Read server `opspilot-ops-read` (all `readOnlyHint=true`): `get_incident`, `search_logs`, `query_metrics`,
`get_service_health`, `list_recent_deployments`, `get_config_changes`, `get_service_dependencies`,
`search_runbooks`, `get_historical_incidents`.
Action server `opspilot-ops-actions`: `execute_remediation(action_id, approval_token)` (`destructiveHint=true`;
no parameter arguments — parameters come from the persisted request), `get_action_execution(action_id)`.
Bounds: service names `^[a-z][a-z0-9-]{1,62}$`, windows ≤ 24 h, `limit ≤ 500`, `top_k ≤ 10`, query ≤ 500 chars,
`search_runbooks.expand_sections ≤ 4` (default 0: further sections of the top current runbook, returned in `context`;
C0-F3). Both knowledge tools exclude superseded/withdrawn documents and return lifecycle-validated passages (C0-G3).

## Pass A: saved history and bounded search (2026-11-24)

`GET /api/v1/incidents/search` searches every stored incident before pagination.

| Parameter | Contract |
|---|---|
| `q` | Optional, maximum 200 characters; trimmed, literal case-insensitive substring of reference, title or service |
| `source` | Optional `simulator`, `upload` or `connector` |
| `status` | Optional existing incident status enum |
| `limit` | 1–100, default 50 |
| `offset` | 0–100000, default 0 |

Invalid parameters return 422. The result is `{items: Incident[], total, limit, offset}`.
Sorting is `created_at DESC, id DESC`. Page and matching count are read in one SQL statement/snapshot;
empty and out-of-range pages retain the matching total. `%`, `_` and `!` are literal search characters,
escaped with `!`, and every parameter is bound. Offset pages may shift when history changes concurrently.
The legacy incident array remains available. `system/overview.incident_sources` aggregates all stored incidents,
independently of the legacy array's limit.

Every action response on approval list/detail/decision and investigation actions adds nullable
`authorization: {decision: "approve" | "reject" | "expired", decided_by: string, decided_at: aware datetime}`.
It comes only from the persisted `approval_decision` workflow command with matching action ID, investigation ID,
payload action ID and parameter hash. Actor and timezone-aware ISO decision time are required. Only those three
fields leave the API; command delivery metadata, tokens and other payload fields are not exposed.
Missing or malformed legacy history returns null. Mutable action status and execution timestamps do not establish
an authorization decision. This is a read contract; write paths, approval enforcement and database schema are unchanged.

Activation correction (2026-11-25): the same three-field metadata is also returned as nullable `decision_history`.
The existing `authorization` field remains compatible for direct API clients. The BFF's unchanged credential
policy redacts keys containing `authorization`; browser action readers normalize `decision_history` into the
presentation model. Explicit null stays unknown, and a redacted legacy string is never treated as a decision.
No redaction exemption, credential field or raw command payload is exposed.
