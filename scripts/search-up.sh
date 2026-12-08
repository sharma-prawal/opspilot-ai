#!/usr/bin/env bash
# v0.15: start a local Elasticsearch 9.5.7 (default) or OpenSearch 3.10.1 seeded with the synthetic incident's logs, for
# the opspilot-elasticsearch plugin. One engine at a time (about 1.2 GB of memory each): starting one removes the
# other. Loopback only, data in tmpfs. Usage: scripts/search-up.sh [elasticsearch|opensearch]
source "$(dirname "$0")/lib.sh"
load_env
docker_ready || { fail "no working Docker engine (run make infra-up first)"; exit 1; }
ENGINE="${1:-${SEARCH_ENGINE:-elasticsearch}}"
case "$ENGINE" in
  elasticsearch) PORT="${ELASTICSEARCH_PORT:-9220}"; OTHER=opensearch ;;
  opensearch) PORT="${OPENSEARCH_PORT:-9230}"; OTHER=elasticsearch ;;
  *) fail "unknown engine '$ENGINE' (elasticsearch or opensearch)"; exit 2 ;;
esac
# A fresh superuser password for each run of the local Elasticsearch: used once by search_setup.py to create a
# read-only API key, never stored or printed. OpenSearch runs with its security plugin off (loopback only).
ELASTIC_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
export ELASTIC_PASSWORD
compose --profile search rm -sf "$OTHER" >/dev/null 2>&1 || true
rm -f "$ROOT_DIR/var/telemetry/$OTHER.env"
compose --profile search up -d --force-recreate "$ENGINE"
info "waiting for $ENGINE on 127.0.0.1:$PORT and indexing the synthetic logs"
uv run python scripts/search_setup.py --engine "$ENGINE" --url "http://127.0.0.1:$PORT" || {
  fail "$ENGINE setup failed"; compose logs --tail 30 "$ENGINE"; exit 1; }
unset ELASTIC_PASSWORD
ok "$ENGINE ready on 127.0.0.1:$PORT; plugin settings in var/telemetry/$ENGINE.env (CONNECTOR_PLUGINS=$ENGINE)"
