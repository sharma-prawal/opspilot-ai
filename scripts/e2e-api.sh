#!/usr/bin/env bash
# API for the isolated E2E stack (audit finding 10). Started by Playwright's webServer, never by hand.
# Pinned to the dedicated test database; refuses to start against anything else.
source "$(dirname "$0")/lib.sh"
cd "$ROOT_DIR"; load_env
export DB_NAME="${TEST_DB_NAME:-opspilot_test}" OPSPILOT_INSTANCE=e2e
# Uploaded files of the E2E stack never mix with the dev stack's; E2E_LLM_MODEL tries a model for this process only.
export UPLOAD_DIR="${E2E_UPLOAD_DIR:-$ROOT_DIR/var/e2e-uploads}"
if [[ -n "${E2E_LLM_MODEL:-}" ]]; then export LLM_MODEL="$E2E_LLM_MODEL"; fi
# v0.6: E2E_TELEMETRY=1 connects this process (only) to the local synthetic Loki/Prometheus of `make telemetry-up`.
if [[ -n "${E2E_TELEMETRY:-}" ]]; then
  export LOKI_URL="http://127.0.0.1:${LOKI_PORT:-3310}" LOKI_TENANT_ID="${TELEMETRY_DEMO_TENANT:-opspilot-demo}"
  export PROMETHEUS_URL="http://127.0.0.1:${PROMETHEUS_PORT:-9390}"
  export TELEMETRY_TEMPLATES_FILE="infra/telemetry/query-templates.json"
fi
# v0.9: E2E_DATADOG=1 connects this process (only) to the synthetic Datadog fixture that Playwright starts on loopback
# (scripts/datadog_fixture.py), with the fixture's synthetic keys. The E2E stack never uses a real Datadog site or key.
if [[ -n "${E2E_DATADOG:-}" ]]; then
  export DATADOG_ENABLED=true DATADOG_SITE=datadoghq.com
  export DATADOG_LOCAL_API_URL="http://127.0.0.1:${E2E_DATADOG_PORT:-8127}"
  export DATADOG_API_KEY=fixture-api-key DATADOG_APP_KEY=fixture-app-key DATADOG_ENV= DATADOG_LOG_INDEXES=
else
  export DATADOG_ENABLED=false  # never inherit a developer's Datadog settings from .env
fi
# v0.10: E2E_AZURE=1 connects this process (only) to the synthetic Azure Monitor fixture on loopback, with the fixture
# credential (no Microsoft Entra call). The E2E stack never uses a real tenant, workspace or secret.
if [[ -n "${E2E_AZURE:-}" ]]; then
  export AZURE_MONITOR_ENABLED=true AZURE_MONITOR_AUTH_MODE=fixture
  export AZURE_MONITOR_LOCAL_API_URL="http://127.0.0.1:${E2E_AZURE_PORT:-8129}"
  export AZURE_MONITOR_WORKSPACE_ID="${E2E_AZURE_WORKSPACE:-6f1c2a9e-4b7d-4e2a-9c3b-0a5d7e8f1001}"
  export AZURE_TENANT_ID= AZURE_CLIENT_ID= AZURE_CLIENT_SECRET=
else
  export AZURE_MONITOR_ENABLED=false  # never inherit a developer's Azure settings from .env
fi
# v0.11: E2E_CLOUDWATCH=1 connects this process (only) to the synthetic AWS CloudWatch fixture on loopback with the
# fixture's synthetic keys. The E2E stack never uses a real AWS account, profile, role or key.
if [[ -n "${E2E_CLOUDWATCH:-}" ]]; then
  export CLOUDWATCH_ENABLED=true CLOUDWATCH_AUTH_MODE=fixture CLOUDWATCH_REGION=us-east-1
  export CLOUDWATCH_LOCAL_ENDPOINT_URL="http://127.0.0.1:${E2E_CLOUDWATCH_PORT:-8133}"
  export CLOUDWATCH_RESOURCES_FILE="infra/cloudwatch/resources.fixture.yaml"
  export CLOUDWATCH_AWS_PROFILE= CLOUDWATCH_ACCESS_KEY_ID= CLOUDWATCH_SECRET_ACCESS_KEY= CLOUDWATCH_SESSION_TOKEN=
  export CLOUDWATCH_ROLE_ARN= CLOUDWATCH_ACCOUNT_ID=
else
  export CLOUDWATCH_ENABLED=false  # never inherit a developer's CloudWatch settings from .env
fi
# v0.13: E2E_CHANGES=1 connects this process (only) to the synthetic GitHub / Argo CD fixture on loopback with the
# fixture's synthetic tokens. The E2E stack never uses a real GitHub token, repository or Argo CD.
if [[ -n "${E2E_CHANGES:-}" ]]; then
  export GITHUB_CHANGES_ENABLED=true GITHUB_CHANGES_API_URL="http://127.0.0.1:${E2E_CHANGES_PORT:-8137}"
  export GITHUB_CHANGES_TOKEN=github_pat_fixture_readonly
  export ARGOCD_URL="http://127.0.0.1:${E2E_CHANGES_PORT:-8137}" ARGOCD_TOKEN=argocd-fixture-readonly
  export CHANGE_SOURCES_FILE="infra/changes/sources.fixture.yaml" CHANGE_LOOKBACK_HOURS=24
else
  export GITHUB_CHANGES_ENABLED=false ARGOCD_URL=  # never inherit a developer's change-history settings from .env
fi
# v0.14: E2E_TRACES=1 connects this process (only) to the synthetic Tempo / Jaeger fixture on loopback.
if [[ -n "${E2E_TRACES:-}" ]]; then
  export TEMPO_URL="http://127.0.0.1:${E2E_TRACES_PORT:-8141}" JAEGER_URL="http://127.0.0.1:${E2E_TRACES_PORT:-8141}"
  export TEMPO_TENANT_ID= TEMPO_BEARER_TOKEN=tempo-fixture-readonly JAEGER_BEARER_TOKEN=jaeger-fixture-readonly
else
  export TEMPO_URL= JAEGER_URL=  # never inherit a developer's trace settings from .env
fi
# v0.14: E2E_GRAFANA=1 reaches the local Loki, Prometheus, Tempo and Jaeger of `make telemetry-up` through its local
# Grafana's datasource proxy, with the Viewer token in var/telemetry/grafana.env (written by `make telemetry-up`; never
# printed). The direct settings of those four are cleared, as proxy mode requires.
if [[ -n "${E2E_GRAFANA:-}" ]]; then
  [[ -f var/telemetry/grafana.env ]] || { fail "E2E_GRAFANA needs var/telemetry/grafana.env: run make telemetry-up"; exit 1; }
  set -a; source var/telemetry/grafana.env; set +a
  [[ "$GRAFANA_URL" == http://127.0.0.1:* ]] || { fail "E2E_GRAFANA only uses the local Grafana"; exit 1; }
  export LOKI_URL= LOKI_TENANT_ID= LOKI_BEARER_TOKEN= PROMETHEUS_URL= PROMETHEUS_BEARER_TOKEN= TEMPO_URL= TEMPO_TENANT_ID=
  export TEMPO_BEARER_TOKEN= JAEGER_URL= JAEGER_BEARER_TOKEN=
  export TELEMETRY_TEMPLATES_FILE="infra/telemetry/query-templates.json"
else
  export GRAFANA_URL= GRAFANA_TOKEN= GRAFANA_LOKI_UID= GRAFANA_PROMETHEUS_UID= GRAFANA_TEMPO_UID= GRAFANA_JAEGER_UID=
fi
# v0.15: custom adapters. E2E_ADAPTERS=1 enables the example declarative adapter against the synthetic JSON API
# fixture on loopback (its base URL rewritten to the E2E port in var/e2e/adapters.yaml). E2E_SEARCH=1 enables the
# example Elasticsearch/OpenSearch plugin against the local engine of `make search-up` (settings from
# var/telemetry/<engine>.env, never printed). Otherwise no custom adapter is loaded, whatever .env says.
export CONNECTOR_PLUGINS= JSON_ADAPTERS_FILE= ORDERS_API_TOKEN=
export ELASTICSEARCH_URL= ELASTICSEARCH_API_KEY= ELASTICSEARCH_USERNAME= ELASTICSEARCH_PASSWORD=
export OPENSEARCH_URL= OPENSEARCH_USERNAME= OPENSEARCH_PASSWORD=
if [[ -n "${E2E_ADAPTERS:-}" ]]; then
  mkdir -p var/e2e
  sed "s#http://127.0.0.1:8143/api#http://127.0.0.1:${E2E_ADAPTERS_PORT:-8145}/api#" infra/adapters/example.yaml \
    > var/e2e/adapters.yaml
  export JSON_ADAPTERS_FILE="var/e2e/adapters.yaml" ORDERS_API_TOKEN=orders-api-fixture-readonly
fi
if [[ -n "${E2E_SEARCH:-}" ]]; then
  engine="${E2E_SEARCH_ENGINE:-}"
  if [[ -z "$engine" ]]; then
    for e in elasticsearch opensearch; do [[ -f "var/telemetry/$e.env" ]] && engine="$e"; done
  fi
  [[ -n "$engine" && -f "var/telemetry/$engine.env" ]] || { fail "E2E_SEARCH needs var/telemetry/<engine>.env: run make search-up"; exit 1; }
  set -a; source "var/telemetry/$engine.env"; set +a
  url_var="$(echo "$engine" | tr '[:lower:]' '[:upper:]')_URL"
  [[ "${!url_var}" == http://127.0.0.1:* ]] || { fail "E2E_SEARCH only uses the local search engine"; exit 1; }
fi
# v0.16: E2E_ALERTS=1 accepts the webhook of the local Alertmanager of `make alerts-up 8100` with the settings it wrote to
# var/alerts/alerts.env (fresh token, never printed); E2E_ALERT_MODE picks inbox, snapshot (default) or investigate.
# Otherwise alert intake is off, whatever .env says.
export ALERTS_ENABLED=false ALERTMANAGER_WEBHOOK_TOKEN= ALERT_SOURCES_FILE= ALERT_INTAKE_MODE=inbox
if [[ -n "${E2E_ALERTS:-}" ]]; then
  [[ -f var/alerts/alerts.env ]] || { fail "E2E_ALERTS needs var/alerts/alerts.env: run make alerts-up API_PORT=8100"; exit 1; }
  set -a; source var/alerts/alerts.env; set +a
  export ALERT_INTAKE_MODE="${E2E_ALERT_MODE:-snapshot}"
fi
# v0.17: E2E_WORKER=1 runs the E2E stack in worker mode: this API only records work and a separate `opspilot worker`
# (started by Playwright as `e2e-api.sh worker`, with this same environment) executes it.
if [[ -n "${E2E_WORKER:-}" ]]; then export EXECUTION_MODE=worker; else export EXECUTION_MODE=api; fi
# v0.17: E2E_OIDC=1 verifies users' access tokens from the local test Keycloak of `make oidc-up` (var/oidc/oidc.env;
# only the API's AUTH_MODE / OIDC_* lines are read). Otherwise never inherit a developer's OIDC settings from .env.
if [[ -n "${E2E_OIDC:-}" ]]; then
  [[ -f "$ROOT_DIR/var/oidc/oidc.env" ]] || { fail "E2E_OIDC=1 needs make oidc-up (var/oidc/oidc.env)"; exit 1; }
  while IFS='=' read -r key value; do
    [[ "$key" =~ ^(AUTH_MODE|OIDC_[A-Z_]+)$ ]] && export "$key=$value"
  done < "$ROOT_DIR/var/oidc/oidc.env"
else
  export AUTH_MODE=token OIDC_ISSUER=
fi
E2E_API_PORT="${E2E_API_PORT:-8100}"
[[ "$DB_NAME" == *_test ]] || { fail "E2E API refuses database '$DB_NAME' (must end in _test)"; exit 1; }
[[ "$E2E_API_PORT" != "${API_PORT:-8000}" ]] || { fail "E2E API port must differ from the dev API port"; exit 1; }
if [[ "${1:-}" == worker ]]; then
  [[ "$EXECUTION_MODE" == worker ]] || { fail "e2e-api.sh worker needs E2E_WORKER=1"; exit 1; }
  # Wait for the API's migration (it runs first); the worker refuses to start without the checkpoint fence.
  wait_for_http "http://127.0.0.1:$E2E_API_PORT/health/live" 180 || { fail "E2E API did not start"; exit 1; }
  exec uv run opspilot worker
fi
uv run opspilot migrate --database "$DB_NAME" >/dev/null
uv run opspilot ingest >/dev/null   # incremental; re-embeds test-DB documents with the real embedding model
exec env -u WEB_CONCURRENCY uv run uvicorn opspilot_api.main:app --host 127.0.0.1 --port "$E2E_API_PORT" --workers 1
