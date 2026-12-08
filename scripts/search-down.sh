#!/usr/bin/env bash
# v0.15: remove the local Elasticsearch / OpenSearch test containers (their tmpfs data goes with them; no volumes exist).
source "$(dirname "$0")/lib.sh"
load_env
compose --profile search rm -sf elasticsearch opensearch
rm -f "$ROOT_DIR/var/telemetry/elasticsearch.env" "$ROOT_DIR/var/telemetry/opensearch.env"  # keys of removed clusters
ok "search test containers removed"
