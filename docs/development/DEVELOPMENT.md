# Development Guide

## Environment variables

All configuration is in `.env` (created by `make bootstrap` from `.env.example` with random local
secrets) and read through `opspilot_shared.config.Settings`. `.env.example` documents every variable.
The secrets that matter:

| Variable | Used by | Notes |
|---|---|---|
| `POSTGRES_SUPERUSER_PASSWORD` | container init + `scripts/db-ensure.sh` only | the app never uses the superuser |
| `DB_PASSWORD` | API, MCP servers, migrations | non-superuser role `opspilot_app` |
| `OPERATOR_TOKEN` | API (approval/cancel/ingest), web BFF (server side) | operator endpoints are disabled if shorter than 16 chars |
| `ACTION_SIGNING_KEY` | API (issues) + MCP action server (verifies) | HMAC key for approval tokens |

## Workflow

```bash
make dev                 # API :8000 (logs .run/api.log), web :3000 (logs .run/web.log); worker too if EXECUTION_MODE=worker
make worker              # v0.17: run the investigation worker in the foreground (EXECUTION_MODE=worker)
make test                # 72 deterministic Python tests + web unit tests; needs only Postgres
make lint                # ruff, mypy --strict, import-linter, eslint, tsc
make test-live           # real-model tests (Ollama)
make e2e                 # Playwright against the running stack
make evaluate            # measured benchmark → docs/evaluation/BASELINE.md
```

Always start the stack with `make dev` (or `scripts/start.sh`), not a bare `pnpm dev` in `apps/web`. The
launcher loads the repository-root `.env` and starts the web server detached through
`packages/shared/opspilot_shared/web_env.py`, which passes it only an allowlist: the BFF settings (API URL,
operator token, session secret and passphrases, origin) and basic process variables. Database and MCP role
passwords, `ACTION_SIGNING_KEY` and model/connector settings stay with the API (`tests/security/test_web_process_env.py`).
Next.js itself only reads `.env*` files from `apps/web`, so a bare `pnpm dev` runs without auth configuration
and the BFF fails closed. To add a variable the web needs, add it to the allowlist in `web_env.py`.

Tests run against the separate `opspilot_test` database (the conftest refuses any database whose name
does not end in `_test`). Deterministic tests use a feature-hashing embedder and a scripted chat model,
but real PostgreSQL, the real LangGraph checkpointer and the real MCP protocol (in-process and stdio).

## Test map

| Concern | Tests |
|---|---|
| Parsing, normalisation, chunking, RRF, tsquery sanitisation | `tests/unit/test_chunking_parsing.py`, `test_retrieval_logic.py` |
| Onset detection, log clustering, change correlation | `tests/unit/test_analysis.py` |
| Remediation validation, routing, budgets, plan policy, approval payload checks | `tests/unit/test_nodes_policy.py` |
| Approval token crypto | `tests/unit/test_approval_tokens.py` |
| Schema inlining regression, simulator determinism, answer-key isolation | `tests/unit/test_schema_and_simulator.py` |
| Ingestion (dedup, incremental, versioning, failures, dim guard), retrieval modes/filters/traces | `tests/integration/test_ingestion_retrieval.py` |
| MCP protocol (listing, schemas, structured results, errors, stdio transport) | `tests/integration/test_mcp_protocol.py` |
| Checkpoint persistence across "restart", rejection path | `tests/integration/test_checkpoint_resume.py` |
| HTTP contract incl. 401/409 approval cases, cancel, report citations, token redaction | `tests/integration/test_api.py` |
| Action-server enforcement (pending, forged/expired/mismatched tokens, idempotent replay) | `tests/security/test_action_enforcement.py` |
| Prompt injection (fencing, fabricated citations, out-of-scope targets, human gate) | `tests/security/test_prompt_injection.py` |
| Live model: embedding dim, structured output, full real-model investigation | `tests/integration/test_live_llm.py` |
| UI critical path | `apps/web/e2e/investigation.spec.ts` |
| AWS CloudWatch connector (v0.11): auth isolation, region/endpoint checks, mapping validation, Logs Insights lifecycle (polling ceiling, StopQuery cleanup, cancellation, concurrency), metrics (exact dimensions, pagination, gaps, units), web-env isolation | `tests/unit/test_cloudwatch_connector.py` (botocore `Stubber` + `scripts/cloudwatch_fixture.py` through the real SDK) |
| CloudWatch snapshot investigation and HTTP contract | `tests/unit/test_cloudwatch_investigation.py`, `tests/integration/test_cloudwatch_api.py` |
| CloudWatch browser journeys (`E2E_CLOUDWATCH=1`) | `apps/web/e2e/cloudwatch.spec.ts` |
| GitHub / Argo CD change history (v0.13): mapping validation, GET-only fixed paths, look-back, not-queried vs empty, 403/404, rollback inference, snapshot coverage, env isolation | `tests/unit/test_change_connectors.py` (`scripts/change_history_fixture.py` on loopback) |
| Change history in the investigation, report and HTTP contract | `tests/unit/test_change_investigation.py`, `tests/integration/test_change_history_api.py` |
| Change-history browser journey (`E2E_CHANGES=1 E2E_CLOUDWATCH=1`) | `apps/web/e2e/changes.spec.ts` |
| Tempo / Jaeger traces (v0.14): GET-only allowlisted paths, TraceQL/api_v3 parameters, base64 and hex IDs, whole-trace reads, trace and span caps, `matched`/`parent_missing`, 404 as empty, auth errors, env isolation | `tests/unit/test_trace_connectors.py` (`scripts/trace_fixture.py` on loopback) |
| Traces in the investigation, report and HTTP contract | `tests/unit/test_trace_investigation.py`, `tests/integration/test_traces_api.py` |
| Traces browser journey (`E2E_TRACES=1`) | `apps/web/e2e/traces.spec.ts` |
| Grafana proxy mode (v0.14): proxy base URL per datasource, direct-or-Grafana conflicts, datasource type and token permission checks, allowlisted paths only, provenance `via`, no token in responses | `tests/unit/test_grafana_proxy.py` (`tests/fakes/grafana.py`) |
| Grafana proxy browser journey (`E2E_GRAFANA=1`, after `make telemetry-up`) | `apps/web/e2e/grafana.spec.ts` |
| Custom adapters (v0.15): plugin allowlist and loading, kind admission, the run-time guard, declarative YAML validation and JSONPath, web-env isolation | `tests/unit/test_custom_adapters.py` |
| Conformance kit: built-in Loki and the declarative adapter pass, a deliberately broken adapter fails each check | `tests/unit/test_conformance_kit.py` |
| Custom adapters in the prompt note and the report | `tests/unit/test_custom_report.py` |
| Example Elasticsearch/OpenSearch plugin: conformance for both engines, queries, records, errors, entry-point loading | `plugins/opspilot-elasticsearch/tests/test_es_plugin.py` (run by `make test`) |
| Custom adapter browser journeys (`E2E_ADAPTERS=1`; `E2E_SEARCH=1` after `make search-up`) | `apps/web/e2e/custom.spec.ts` |
| Alert intake (v0.16): Alertmanager payload parsing, cleaning and redaction, severity, routing rules and allowlist, routing-file validation, snapshot window, web-env isolation | `tests/unit/test_alerts.py` |
| Alert webhook and inbox HTTP contract: disabled/401/413/422/429, de-duplication, resolved audit, snapshot incidents and merging, failed snapshots, investigate mode, opening an incident from an alert, dismiss | `tests/integration/test_alerts_api.py` |
| Alerts in the BFF (inbox readable, dismiss operator-only, webhook never proxied) and the web helpers | `apps/web/tests/bff-alerts.test.ts`, `apps/web/lib/alerts.test.ts` |
| Alert browser journey with a real Alertmanager (`E2E_ALERTS=1 E2E_TELEMETRY=1`, after `make alerts-up API_PORT=8100`) | `apps/web/e2e/alerts.spec.ts` |

### Connector fixtures for E2E

`make e2e` starts only the API, the web server and the database checks. Opt-in variables add synthetic providers to
the isolated E2E API process only (never a real account): `E2E_TELEMETRY=1` (after `make telemetry-up`),
`E2E_DATADOG=1`, `E2E_AZURE=1`, `E2E_CLOUDWATCH=1` (fixture on 127.0.0.1:8133, mapping
`infra/cloudwatch/resources.fixture.yaml`), `E2E_CHANGES=1` (GitHub and Argo CD fixture on 127.0.0.1:8137, mapping
`infra/changes/sources.fixture.yaml`), `E2E_TRACES=1` (Tempo and Jaeger fixture on 127.0.0.1:8141), `E2E_GRAFANA=1` (Loki, Prometheus, Tempo and Jaeger through
the local Grafana of `make telemetry-up`, with the token of `var/telemetry/grafana.env`), `E2E_ADAPTERS=1` (the example
declarative adapter against the JSON log API fixture on 127.0.0.1:8145) and `E2E_SEARCH=1` (the example
Elasticsearch/OpenSearch plugin against the engine of `make search-up`, settings from `var/telemetry/<engine>.env`;
`E2E_SEARCH_ENGINE` picks one when both files exist). Without them those providers show as not configured, and no
custom adapter is loaded whatever `.env` says. `E2E_ALERTS=1` (v0.16) accepts the webhook of the local Alertmanager of
`make alerts-up API_PORT=8100`, with the settings in `var/alerts/alerts.env`; `E2E_ALERT_MODE` picks `inbox`,
`snapshot` (default) or `investigate`. Without it alert intake is off.

v0.17: `E2E_WORKER=1` runs the E2E stack in worker mode (Playwright also starts `opspilot worker` against
`opspilot_test` and waits for `/health/ready`); every spec should pass unchanged. `E2E_OIDC=1` signs in through the
local Keycloak of `make oidc-up` (API settings from `var/oidc/oidc.env`, test users from `var/oidc/users.env`); run
only `oidc.spec.ts` with it, because the other specs sign in with the passphrase:

```bash
make oidc-up
E2E_OIDC=1 pnpm --dir apps/web exec playwright test oidc.spec.ts
```

Without `E2E_OIDC` the E2E API and web server are forced to token/passphrase mode whatever `.env` says.

### Local stores for custom adapters (v0.15)

- `make search-up` (`ENGINE=elasticsearch`, the default, or `ENGINE=opensearch`) starts one engine on loopback
  (Elasticsearch 127.0.0.1:9220, OpenSearch 127.0.0.1:9230) in `tmpfs` with a 1280 MiB memory limit, seeds the
  synthetic incident's logs and writes `var/telemetry/<engine>.env` (0600). Only one engine runs at a time (each needs
  about 1 GiB). `make search-down` removes the container; there is no volume.
- `make json-api-fixture` serves the synthetic JSON log API on 127.0.0.1:8143 for `infra/adapters/example.yaml`.

### Local Keycloak (v0.17)

- `make oidc-up` starts `quay.io/keycloak/keycloak:26.8.2` on 127.0.0.1:8180 (in-memory database, 1 GiB, no admin
  account) with the `opspilot` realm written by `scripts/oidc_setup.py`, plus `var/oidc/oidc.env` (API and web
  settings with a fresh client secret) and `var/oidc/users.env` (passwords of alice, bob and carol); all 0600 and never
  printed. Restart the stack with `oidc.env` sourced. `make oidc-down` removes the container and the files.
  See [OIDC.md](../setup/OIDC.md).

### Local Alertmanager (v0.16)

- `make alerts-up` starts `prom/alertmanager:v0.35.1` on 127.0.0.1:9093 (`tmpfs`, 128 MiB) and writes
  `var/alerts/alertmanager.yml`, a fresh `webhook-token` and `alerts.env` (the API settings, 0600). Its receiver is
  `http://host.docker.internal:<API_PORT>/api/v1/alerts/alertmanager`; pass `API_PORT=8100` for the E2E stack. Restart
  the API with `alerts.env` sourced.
- `make alerts-send SCENARIOS="checkout latency unmapped"` posts synthetic alerts for the local telemetry incident to
  Alertmanager; `RESOLVE=1` resolves them. `make alerts-down` removes the container and the files.

## Adding things

- **A tool**: add a typed function to `packages/mcp/opspilot_mcp/read_server.py` (pydantic return type,
  bounded `Annotated` inputs), add it to `READ_TOOLS`, call it from a node via `_Calls`.
- **A scenario**: implement the `Scenario` protocol in `services/simulator/opspilot_simulator/scenarios/`,
  register it, add ground truth in `datasets/evaluation/ground_truth/`.
- **A document format**: implement `Parser` in `packages/rag/opspilot_rag/parsing.py`.
- **A connector without changing OpsPilot**: a plugin package or a declarative YAML adapter, checked with the
  conformance kit (`docs/integrations/CUSTOM_ADAPTERS.md`).
- **A model**: change `LLM_MODEL`/`EMBEDDING_MODEL`; a different embedding dimension needs a migration + `make ingest ARGS=--reindex`.

## Observability

- Logs: structured JSON on stderr with `correlation_id`, `incident_id`, `investigation_id`, `node`,
  `tool_call_id`, latency and token counts.
- Traces: OpenTelemetry spans (`http …`, `investigation.run`, `agent.node/*`, `mcp.tool/*`, `llm.*`, `rag.*`).
  `OTEL_EXPORTER=console` prints them; for a UI: `make infra-up PROFILES=observability`, `uv sync --extra otlp`,
  `OTEL_EXPORTER=otlp`, then open Jaeger at <http://127.0.0.1:16686>.
- Built-in: `ops.workflow_events`, `ops.tool_invocations`, `kb.retrieval_queries` (all exposed via the API/UI).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `docker compose` uses an old plugin | scripts use `docker-compose` (v5) automatically |
| `make dev` says port in use | `make stop`, or another process owns the port (`lsof -iTCP:8000 -sTCP:LISTEN`) |
| UI shows `web authentication is not configured`, model `unavailable`, counts `—` | the web server on :3000 was started without the launcher (e.g. a bare `pnpm dev`); stop it and run `make dev` |
| investigation shows `interrupted` after a restart | press *Resume from checkpoint* or `POST /investigations/{id}/resume` |
| slow first investigation | model cold load (~4 s) + embedding load; later runs ~25 s to approval |
