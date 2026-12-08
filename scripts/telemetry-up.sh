#!/usr/bin/env bash
# Start the local Loki + Prometheus (v0.6), Tempo + Jaeger and Grafana (v0.14) test setup with synthetic telemetry. Nothing
# here reaches a real system: every container listens on 127.0.0.1 only and keeps its data in tmpfs or memory (no
# volumes).
source "$(dirname "$0")/lib.sh"
load_env
docker_ready || { fail "no working Docker engine (run make infra-up first)"; exit 1; }
LOKI="http://127.0.0.1:${LOKI_PORT:-3310}"
PROM="http://127.0.0.1:${PROMETHEUS_PORT:-9390}"
TENANT="${TELEMETRY_DEMO_TENANT:-opspilot-demo}"
TEMPO="http://127.0.0.1:${TEMPO_PORT:-3320}"
JAEGER="http://127.0.0.1:${JAEGER_PORT:-16696}"
TEMPO_OTLP="http://127.0.0.1:${TEMPO_OTLP_PORT:-4328}"
JAEGER_OTLP="http://127.0.0.1:${JAEGER_OTLP_PORT:-4338}"
GRAFANA="http://127.0.0.1:${GRAFANA_PORT:-3330}"
# A fresh admin password for each run of the local Grafana: used once below to create a Viewer service account, never
# stored or printed.
GRAFANA_ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
export GRAFANA_ADMIN_PASSWORD

uv run python scripts/generate_telemetry.py
# Recreate so Prometheus backfills the freshly generated history into its empty tmpfs.
# Tempo and Jaeger are recreated too: both keep traces only in tmpfs/memory.
compose --profile telemetry up -d --force-recreate loki prometheus tempo jaeger-telemetry grafana
info "waiting for Loki, Prometheus, Tempo and Jaeger"
for _ in $(seq 1 60); do
  curl -fsS "$LOKI/ready" >/dev/null 2>&1 && curl -fsS "$PROM/-/ready" >/dev/null 2>&1 \
    && curl -fsS "$TEMPO/ready" >/dev/null 2>&1 && curl -fsS "$JAEGER/api/v3/services" >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS "$LOKI/ready" >/dev/null || { fail "Loki not ready"; compose logs --tail 30 loki; exit 1; }
curl -fsS "$PROM/-/ready" >/dev/null || { fail "Prometheus not ready"; compose logs --tail 30 prometheus; exit 1; }
curl -fsS "$TEMPO/ready" >/dev/null || { fail "Tempo not ready"; compose logs --tail 30 tempo; exit 1; }
curl -fsS "$JAEGER/api/v3/services" >/dev/null || { fail "Jaeger not ready"; compose logs --tail 30 jaeger-telemetry; exit 1; }
uv run python scripts/generate_telemetry.py --push "$LOKI" --tenant "$TENANT" --otlp "$TEMPO_OTLP" --otlp "$JAEGER_OTLP"
# Tempo searches old-dated traces only once their block is flushed (about 10-30 s); wait for one to be findable.
info "waiting for Tempo to make the traces searchable"
found=""
for _ in $(seq 1 45); do
  if curl -fsS -G "$TEMPO/api/search" --data-urlencode 'q={ resource.service.name = "payment-service" && status = error }' \
    --data-urlencode start=1794470400 --data-urlencode end=1794477600 --data-urlencode limit=1 2>/dev/null \
    | grep -q traceID; then
    found=1
    break
  fi
  sleep 2
done
[ -n "$found" ] || { fail "Tempo did not make the synthetic traces searchable"; compose logs --tail 30 tempo; exit 1; }
info "waiting for Grafana and creating its read-only service account"
for _ in $(seq 1 45); do curl -fsS "$GRAFANA/api/health" >/dev/null 2>&1 && break; sleep 2; done
curl -fsS "$GRAFANA/api/health" >/dev/null || { fail "Grafana not ready"; compose logs --tail 30 grafana; exit 1; }
uv run python scripts/grafana_setup.py --url "$GRAFANA" || { fail "Grafana service account setup failed"; exit 1; }
unset GRAFANA_ADMIN_PASSWORD
ok "Loki $LOKI (tenant $TENANT), Prometheus $PROM, Tempo $TEMPO and Jaeger $JAEGER are seeded with the synthetic incident of 2026-11-12 08:00-10:00Z"
cat <<MSG
To use them, add to .env (or the API process environment) and restart the API:
  LOKI_URL=$LOKI
  LOKI_TENANT_ID=$TENANT
  PROMETHEUS_URL=$PROM
  TEMPO_URL=$TEMPO
  JAEGER_URL=$JAEGER
  TELEMETRY_TEMPLATES_FILE=infra/telemetry/query-templates.json
Or, to reach all four through Grafana ($GRAFANA, datasource proxy), use the GRAFANA_* lines of
var/telemetry/grafana.env instead of the LOKI_*, PROMETHEUS_URL, TEMPO_URL and JAEGER_URL lines (the file holds a
Viewer token of this local Grafana; it is not printed here).
MSG
