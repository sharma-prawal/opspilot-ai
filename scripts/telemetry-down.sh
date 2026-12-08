#!/usr/bin/env bash
# Stop and remove the synthetic Loki/Prometheus/Tempo/Jaeger/Grafana containers (their tmpfs data goes with them; no volumes exist).
source "$(dirname "$0")/lib.sh"
load_env
compose --profile telemetry rm -sf loki prometheus tempo jaeger-telemetry grafana
rm -f "$ROOT_DIR/var/telemetry/grafana.env"  # the token of the removed Grafana is useless now
ok "telemetry test containers removed"
