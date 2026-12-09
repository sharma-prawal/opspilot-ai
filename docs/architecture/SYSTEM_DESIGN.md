# OpsPilot AI — System Design

## 1. Purpose

OpsPilot AI investigates failures in distributed systems. Given an incident, it collects
telemetry, change history, dependency state and operational knowledge through typed tools,
correlates that evidence, produces ranked root-cause hypotheses with citations, proposes a
remediation from a fixed catalogue, **waits for a human to approve it**, executes it in a
sandbox, verifies recovery and writes an RCA report.

The first release runs entirely on one laptop against a deterministic simulator of a small
payment-like system. No paid API and no production access is needed.

## 2. Goals and non-goals

Goals

- Evidence-grounded RCA: every hypothesis cites evidence IDs that exist in the investigation.
- Durable, inspectable, bounded agent workflows that survive process restarts.
- Hybrid retrieval with measured (not claimed) quality.
- Backend-enforced human approval for every state-changing action.
- Local-first: native Ollama, one PostgreSQL, modest memory footprint.
- Clean seams so any part (model, retriever, tool backend, UI) can be replaced.

Non-goals (for now)

- Multi-tenant auth / SSO. The system is localhost-only; approval uses a shared operator token.
- Real infrastructure integrations. The tool layer is the seam where those would plug in.
- Streaming token output to the UI. Investigations are polled.

## 3. Context

```mermaid
flowchart LR
  user([SRE / operator]) -->|browser| web[Next.js web app]
  web -->|same-origin BFF proxy| api[FastAPI API + workflow runner]
  api -->|stdio MCP| mcpr[MCP read server]
  api -->|stdio MCP| mcpa[MCP action server]
  api -->|HTTP| ollama[(Ollama: qwen3:8b,<br/>qwen3-embedding:0.6b)]
  mcpr -->|SQL| pg[(PostgreSQL 17 + pgvector)]
  mcpa -->|SQL| pg
  mcpr -->|embeddings| ollama
  api -->|SQL + checkpoints| pg
  sim[Simulator CLI / API] -->|writes sim schema| pg
```

## 4. Layering

Code is a single Python distribution split into top-level packages whose dependency direction
is enforced by `import-linter` (see `pyproject.toml`):

```
opspilot_api  ─────────────┐   presentation (FastAPI routes, DTOs) + application services
   │                       │
opspilot_agents            │   orchestration (LangGraph graph, nodes, policies)
   │                       │
opspilot_mcp ──► opspilot_rag, opspilot_simulator   tool adapters / knowledge / sandbox env
   │                       │
opspilot_shared ◄──────────┘   config, logging, tracing, domain types, ORM, LLM ports
opspilot_eval                  evaluation harness (may import anything; nothing imports it)
```

Rules

- `opspilot_agents` never imports Ollama, SQLAlchemy, FastAPI, the simulator or the RAG package.
  It depends on two ports: `ChatModel` (structured generation) and `ToolGateway` (typed tool calls).
- Route handlers only parse input, call an application service and map the result.
- `opspilot_simulator` is the only code that knows how faults are injected. Ground truth lives in
  `datasets/evaluation/` and is read only by `opspilot_eval`.
- `opspilot_shared.db` owns the ORM models for all schemas; each schema has one writer:
  `ops` → API, `kb` → RAG ingestion, `sim` → simulator (and the action server via simulator APIs).

## 5. Runtime processes

| Process | Started by | Purpose |
|---|---|---|
| Ollama | `brew services` (native) | LLM + embeddings, Metal GPU |
| PostgreSQL 17 + pgvector | Docker Compose (Colima) | all persistent state |
| FastAPI (uvicorn) | `make dev` | REST API; runs investigations itself in the default `EXECUTION_MODE=api` |
| OpsPilot worker (optional, v0.17) | `make dev` / `make worker` when `EXECUTION_MODE=worker` | runs investigations, decisions, cancellations, checkpoint cleanup, alert intake and maintenance; the API only records work and reads |
| MCP read server | child of API over stdio | read-only ops + knowledge tools |
| MCP action server | child of API over stdio | approval-gated sandbox remediation |
| Next.js | `make dev` | operator UI |
| Prometheus Alertmanager (optional, v0.16) | yours, or `make alerts-up` locally | sends alert notifications to the API's webhook |
| OIDC identity provider (optional, v0.17) | yours, or `make oidc-up` (Keycloak) locally | signs users in; the API verifies their access tokens |

In worker mode the MCP children belong to the worker, which is the database's single execution owner (advisory lock
and epoch fence, as before). The API wakes it with `NOTIFY opspilot_worker` in the same transaction that records the
work; the worker also polls every 2 s, so a lost notification only delays work. The queue is the database itself:
queued investigations without a lease, `resume_requested_at`, undelivered decision commands and
`ops.checkpoint_cleanup` rows (D185–D188).

MCP servers run as stdio children by default so no extra port is opened. Both can also be served
over Streamable HTTP on 127.0.0.1 (`opspilot-mcp --transport streamable-http`) for use by other
MCP hosts.

## 6. Key flows

### 6.1 Investigation

1. `POST /api/v1/incidents/{id}/investigations` creates an `ops.investigations` row and returns
   `202` with the investigation ID (= LangGraph `thread_id`).
2. A bounded background runner (semaphore, default 1 concurrent investigation) streams the graph
   with the Postgres checkpointer, persisting workflow events, tool calls and evidence as each node
   completes.
3. The graph pauses at `await_approval` with a LangGraph `interrupt`. The runner persists the
   `ops.action_requests` row (idempotent on a deterministic action ID) and marks the investigation
   `awaiting_approval`.
4. The operator approves/rejects via the API. The API validates the token, the action's
   parameter hash, its status and that the workflow is paused on that exact action, then resumes
   the graph with `Command(resume=...)`.
5. On approval, the action node calls the MCP action server, which **independently** re-checks the
   approval in the database and atomically claims the action before executing it.
6. Verification re-queries telemetry; the report node renders the RCA from structured state.

See `AGENT_WORKFLOWS.md` for the graph.

### 6.2 Alert intake (v0.16, optional)

1. Alertmanager posts a v4 notification to `POST /api/v1/alerts/alertmanager` with its own bearer token. The API
   checks token, size, rate, schema and age, stores each alert once in `ops.alerts` and returns. No backend or model
   call happens in the request.
2. With `ALERT_INTAKE_MODE=snapshot` or `investigate`, a background pass in the API process (started by the webhook,
   retried by the 15 s maintenance sweep) claims pending alerts, takes the read-only snapshot defined by
   `ALERT_SOURCES_FILE` through the connected-telemetry service, and opens or joins an incident.
3. In `investigate` mode it starts the investigation through the same admission queue as 6.1; a full queue leaves the
   alert waiting for the next sweep.

See `docs/integrations/ALERTS.md`.

### 6.3 Knowledge ingestion

Discover → parse → normalise → metadata → hash/dedup → chunk → embed → store → index.
See `RAG_PIPELINE.md`.

## 7. Cross-cutting concerns

- **Configuration**: one `Settings` object (`pydantic-settings`), env-driven, documented in `.env.example`.
- **Logging**: structlog JSON, with `correlation_id`, `incident_id`, `investigation_id`,
  `tool_call_id` bound via contextvars.
- **Tracing**: OpenTelemetry API spans around HTTP requests, graph nodes, tool and LLM calls.
  Exporter is `none` | `console` | `otlp` (OTLP is optional; no collector is required).
- **Built-in introspection**: `ops.workflow_events` (node, tool and LLM events with latency and
  token counts) and `kb.retrieval_queries` back the UI timeline without an external APM.
- **Resource limits**: LLM concurrency semaphore (default 1), bounded `num_ctx` / `num_predict`,
  tool-call and LLM-call budgets per investigation, timeouts on every external call.

## 8. Failure model

| Failure | Behaviour |
|---|---|
| Ollama down / timeout | LLM call retried (bounded); plan step falls back to "all capabilities" (recorded); RCA step fails the investigation with evidence retained. No heuristic RCA is substituted. |
| Tool error | Structured `is_error` result recorded as an evidence gap; transient errors retried by node retry policy. |
| Budget exhausted | Graph routes to RCA with what it has; budget exhaustion recorded. |
| API restart mid-run | Checkpoint persists; `POST /investigations/{id}/resume` continues from the last completed node. Paused (awaiting approval) runs survive untouched. |
| Worker not running (worker mode) | The API accepts work up to `MAX_PENDING_INVESTIGATIONS` queued investigations (then `429`) and reports not ready (`worker` check). A started worker picks up everything queued. |
| Worker loses ownership | It stops and exits 1 for its supervisor to restart; another owner takes over expired leases. |
| Invalid LLM output | Schema validation; fabricated evidence IDs are dropped and counted; out-of-catalogue remediations are rejected. |

## 9. Evolution path

- Replace the simulator-backed MCP server with real adapters (Prometheus, Loki, Tempo, Argo CD) —
  the agents only see the tool contracts.
- Swap the model via `LLM_MODEL` / provider; add a reranker behind the `Reranker` protocol.
- Several workers sharing one database (v0.17 added one worker process; one owner per database remains).
- Add SSE for live timeline updates. (OIDC sign-in arrived in v0.17.)


## Visual Experience 2 presentation layer

The Next.js client still reads the existing same-origin authenticated BFF with
TanStack Query. No endpoint, database or workflow contract changes. Native SVG/CSS
components (`apps/web/components/visuals.tsx`) render source counts, persisted
metric summaries, hypothesis comparisons, evidence links and decision states;
the existing React Flow dependency remains dedicated to architecture exploration.
Metric values are not interpolated into time series. Source observation chronology
and workflow execution chronology are separate. Dependency edges come from stored
`data.edge`; hypothesis links are labeled model associations rather than proven causes.
Controls require the explicit simulator source before displaying remediation;
uploaded and connector sources expose advice only. Technical payloads, full reports
and workflow depth remain available through disclosures/tabs. Runtime hooks remain
inside the existing Suspense boundaries. See [design notes](../design/VISUAL_EXPERIENCE_2.md)
and [brand usage](../design/BRAND.md).

The final UX refinement changes only presentation order and disclosure: pending
simulator approvals appear before forensic detail, review links focus the actual
approval control, provider configuration is expanded per connector, and each safety
gate retains its full criteria inside a native keyboard-accessible disclosure.
No approval decision is submitted by navigation or focus.
