#!/usr/bin/env bash
# v0.17: remove the local test Keycloak (in-memory; no volumes exist) and its generated settings and passwords.
source "$(dirname "$0")/lib.sh"
load_env
compose --profile oidc rm -sf keycloak
rm -f "$ROOT_DIR/var/oidc/realm.json" "$ROOT_DIR/var/oidc/oidc.env" "$ROOT_DIR/var/oidc/users.env"
ok "Keycloak test container and its settings removed"
