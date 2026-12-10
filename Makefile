# OpsPilot AI developer commands. Run `make help`.
SHELL := /bin/bash
.DEFAULT_GOAL := help
PROFILES ?=
ARGS ?=
TRIALS ?= 2
TEST_DB ?= opspilot_test
BENCH_DB ?= $(TEST_DB)

help: ## Show available commands
	@awk 'BEGIN{FS=":.*## "} /^[a-zA-Z_-]+:.*## /{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

bootstrap: ## Install/verify everything, start infra, migrate, ingest, seed (ARGS=--install allows brew installs; models: make models)
	./scripts/bootstrap.sh $(ARGS)

models: ## Download the configured LLM_MODEL and EMBEDDING_MODEL (explicit opt-in, several GB) and check them
	./scripts/pull-models.sh

doctor: ## Check toolchain, models, ports, database and configuration
	./scripts/doctor.sh

infra-up: ## Start Colima (if needed) and PostgreSQL (PROFILES="observability tools" for extras)
	PROFILES="$(PROFILES)" ./scripts/infra-up.sh

infra-down: ## Stop project containers (volumes are preserved)
	./scripts/infra-down.sh

db-roles: ## Create/refresh least-privilege DB roles for the MCP servers (idempotent, additive)
	./scripts/db-roles.sh

migrate: ## Apply Alembic migrations + LangGraph checkpointer setup (app and test DBs)
	uv run opspilot migrate
	uv run opspilot migrate --database $(TEST_DB)

ingest: ## Ingest the synthetic knowledge base (incremental; ARGS=--reindex to rebuild)
	uv run opspilot ingest $(ARGS)

simulate: ## Create a simulated INC-001 incident
	uv run opspilot simulate --scenario INC-001

investigate: ## End-to-end CLI run: simulate, investigate, approve, print RCA report
	uv run opspilot investigate --scenario INC-001 --decision approve

telemetry-up: ## Start local Loki, Prometheus, Tempo, Jaeger and Grafana with synthetic telemetry (127.0.0.1, tmpfs)
	./scripts/telemetry-up.sh

telemetry-down: ## Remove the local Loki, Prometheus, Tempo, Jaeger and Grafana test containers (no volumes exist)
	./scripts/telemetry-down.sh

oidc-up: ## Start a local Keycloak (realm opspilot, test users alice/bob/carol) for OIDC sign-in (127.0.0.1:8180)
	./scripts/oidc-up.sh

oidc-down: ## Remove the local test Keycloak and its generated client secret and passwords
	./scripts/oidc-down.sh

search-up: ## Start a local Elasticsearch (or ENGINE=opensearch) with the synthetic logs for the v0.15 plugin (127.0.0.1, tmpfs)
	./scripts/search-up.sh $(ENGINE)

search-down: ## Remove the local Elasticsearch / OpenSearch test containers (no volumes exist)
	./scripts/search-down.sh

alerts-up: ## Start a local Alertmanager whose webhook is the OpsPilot API on this machine; writes var/alerts/alerts.env (127.0.0.1, tmpfs)
	./scripts/alerts-up.sh $(API_PORT)

alerts-down: ## Remove the local Alertmanager test container and its webhook token (no volumes exist)
	./scripts/alerts-down.sh

alerts-send: ## Post synthetic alerts to the local Alertmanager (SCENARIOS="checkout latency unmapped", RESOLVE=1 to resolve)
	uv run python scripts/send_alerts.py $(SCENARIOS) $(if $(RESOLVE),--resolve,)

datadog-fixture: ## Serve the synthetic Datadog API fixture on 127.0.0.1:8126 for the v0.9 connector (foreground)
	uv run python scripts/datadog_fixture.py --port 8126

azure-fixture: ## Serve the synthetic Azure Monitor Logs API fixture on 127.0.0.1:8128 for the v0.10 connector (foreground)
	uv run python scripts/azure_monitor_fixture.py --port 8128

cloudwatch-fixture: ## Serve the synthetic AWS CloudWatch API fixture on 127.0.0.1:8131 for the v0.11 connector (foreground)
	uv run python scripts/cloudwatch_fixture.py --port 8131

change-fixture: ## Serve the synthetic GitHub / Argo CD change-history fixture on 127.0.0.1:8135 for the v0.13 connectors (foreground)
	uv run python scripts/change_history_fixture.py --port 8135

k8s-fixture: ## Serve the synthetic Kubernetes API fixture on 127.0.0.1:8147 for the v0.21 connector (foreground)
	uv run python scripts/kubernetes_fixture.py --port 8147

trace-fixture: ## Serve the synthetic Tempo / Jaeger trace fixture on 127.0.0.1:8139 for the v0.14 connectors (foreground)
	uv run python scripts/trace_fixture.py --port 8139

json-api-fixture: ## Serve the synthetic internal log API on 127.0.0.1:8143 for the v0.15 declarative adapter example (foreground)
	uv run python scripts/json_api_fixture.py --port 8143

uploads-purge: ## Delete uploaded incidents older than UPLOAD_RETENTION_DAYS (files, records, checkpoints; stop the API first)
	uv run opspilot uploads purge $(ARGS)

dev: ## Start API + web in the background (skips anything already running)
	./scripts/start.sh

stop: ## Stop API + web started by `make dev`
	./scripts/stop.sh

mcp-image: ## Build the MCP server container image for MCP_ISOLATION=container (local only, labelled with a source digest)
	uv run opspilot-mcp build-image

test: ## Deterministic tests: Python (unit/integration/security) + web unit tests
	uv run pytest
	cd apps/web && pnpm test

test-live: ## Live local-model tests (needs Ollama)
	uv run pytest -m live_llm --run-live

worker: ## Run the background worker in the foreground (EXECUTION_MODE=worker; `make dev` starts it in the background)
	set -a; source .env; set +a; EXECUTION_MODE=worker uv run opspilot worker

e2e: ## Playwright UI tests on an isolated stack (API :8100 on opspilot_test, web :3100); uses the real model
	set -a; source .env; set +a; cd apps/web && pnpm e2e

lint: ## Ruff, mypy --strict, import-linter, ESLint, TypeScript
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy apps/api packages services plugins/opspilot-elasticsearch
	uv run lint-imports
	cd apps/web && pnpm lint && pnpm typecheck

format: ## Auto-format Python
	uv run ruff format .
	uv run ruff check --fix .

evaluate: ## Retrieval benchmark + agent evaluation (TRIALS=3); renders docs/evaluation/BASELINE.md
	uv run opspilot-eval all --trials $(TRIALS)

benchmark-connected: ## Read-only RCA benchmark on frozen connected/uploaded incidents (TRIALS=2, BENCH_DB=opspilot_test); renders docs/evaluation/CONNECTED_BENCHMARK.md
	set -a; source .env; set +a; DB_NAME=$(BENCH_DB) uv run opspilot ingest
	set -a; source .env; set +a; DB_NAME=$(BENCH_DB) uv run opspilot-eval connected --trials $(TRIALS) $(if $(SCENARIOS),--scenarios $(SCENARIOS),)

benchmark-capture: ## Re-capture the benchmark's frozen snapshots from the synthetic fixtures (changes its inputs; review the diff)
	uv run python scripts/capture_connected_benchmark.py

build-web: ## Production build of the web app
	cd apps/web && pnpm build

.PHONY: help bootstrap models doctor infra-up infra-down db-roles migrate ingest simulate investigate dev stop worker test test-live e2e lint format evaluate benchmark-connected benchmark-capture build-web uploads-purge telemetry-up telemetry-down oidc-up oidc-down search-up search-down alerts-up alerts-down alerts-send datadog-fixture azure-fixture cloudwatch-fixture change-fixture k8s-fixture trace-fixture json-api-fixture mcp-image
