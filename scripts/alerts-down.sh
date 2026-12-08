#!/usr/bin/env bash
# v0.16: remove the local test Alertmanager (its tmpfs state goes with it; no volumes exist) and its webhook token.
source "$(dirname "$0")/lib.sh"
load_env
compose --profile alerts rm -sf alertmanager
rm -f "$ROOT_DIR/var/alerts/webhook-token" "$ROOT_DIR/var/alerts/alerts.env" "$ROOT_DIR/var/alerts/alertmanager.yml"
ok "Alertmanager test container removed"
