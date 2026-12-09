#!/usr/bin/env bash
# v0.17: start a local Keycloak with the "opspilot" realm for OIDC sign-in. Writes a fresh client secret, the API and
# web settings to var/oidc/oidc.env and the test users' passwords to var/oidc/users.env (never printed); restart the
# API and the web server with oidc.env sourced. Loopback only; in-memory database. Usage: scripts/oidc-up.sh
source "$(dirname "$0")/lib.sh"
load_env
docker_ready || { fail "no working Docker engine (run make infra-up first)"; exit 1; }
PORT="${KEYCLOAK_PORT:-8180}"
uv run python scripts/oidc_setup.py --port "$PORT"
compose --profile oidc up -d --force-recreate keycloak
info "waiting for Keycloak on 127.0.0.1:$PORT (about 20 s)"
URL="http://127.0.0.1:$PORT/realms/opspilot/.well-known/openid-configuration"
for _ in $(seq 1 90); do
  curl -fsS "$URL" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "$URL" >/dev/null 2>&1 || { fail "Keycloak did not start"; compose logs --tail 40 keycloak; exit 1; }
ok "Keycloak ready: issuer http://127.0.0.1:$PORT/realms/opspilot"
ok "Restart OpsPilot with var/oidc/oidc.env sourced; test users alice, bob, carol (passwords in var/oidc/users.env)"
