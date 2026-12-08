#!/usr/bin/env bash
# v0.16: start a local Prometheus Alertmanager whose webhook receiver is the OpsPilot API on this machine. Writes a fresh
# webhook token and the API settings to var/alerts/alerts.env (never printed); restart the API with that file sourced.
# Loopback only; notification state in tmpfs. Usage: scripts/alerts-up.sh [api-port]
source "$(dirname "$0")/lib.sh"
load_env
docker_ready || { fail "no working Docker engine (run make infra-up first)"; exit 1; }
PORT="${ALERTMANAGER_PORT:-9093}"
uv run python scripts/alerts_setup.py --api-port "${1:-${API_PORT:-8000}}"
compose --profile alerts up -d --force-recreate alertmanager
info "waiting for Alertmanager on 127.0.0.1:$PORT"
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$PORT/-/ready" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/-/ready" >/dev/null 2>&1 || { fail "Alertmanager did not start"; compose logs --tail 30 alertmanager; exit 1; }
ok "Alertmanager ready on 127.0.0.1:$PORT. Start the API with var/alerts/alerts.env sourced, then: make alerts-send"
