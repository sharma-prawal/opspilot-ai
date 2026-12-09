"""v0.17: a local Keycloak realm for OIDC sign-in (``make oidc-up``). Test identities only; not for production.

Writes, under ``var/oidc/`` (git-ignored):

- ``realm.json``: realm ``opspilot`` with the roles ``opspilot-viewer``, ``opspilot-operator`` and
  ``opspilot-approver``; a confidential client ``opspilot-web`` (authorization code + PKCE S256 only; no password
  grant) whose access tokens carry the audience ``opspilot-api``; and three test users:
    alice: operator and approver (starts investigations; separation of duties stops her approving her own)
    bob:   approver
    carol: viewer
- ``oidc.env``: the API (``AUTH_MODE=oidc``, ``OIDC_*``) and web (``OPSPILOT_WEB_AUTH_MODE=oidc``,
  ``OPSPILOT_WEB_OIDC_*``) settings. Source it when starting the API and the web server.
- ``users.env``: the test users' generated passwords (``OIDC_USER_<NAME>_PASSWORD``), for the browser and the E2E.

Every run issues a new client secret and new passwords; nothing is printed. ``make oidc-down`` deletes the files.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "var" / "oidc"
REALM = "opspilot"
ROLES = {
    "opspilot-viewer": "Read incidents, investigations and approvals",
    "opspilot-operator": "Start and cancel investigations, create incidents, dismiss alerts",
    "opspilot-approver": "Approve or reject proposed actions (not on investigations they started)",
}
USERS = {
    "alice": ["opspilot-viewer", "opspilot-operator", "opspilot-approver"],
    "bob": ["opspilot-viewer", "opspilot-approver"],
    "carol": ["opspilot-viewer"],
}


def write(path: Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def realm(client_secret: str, passwords: dict[str, str], web_ports: list[int]) -> dict[str, Any]:
    hosts = [f"http://{h}:{p}" for p in web_ports for h in ("127.0.0.1", "localhost")]
    return {
        "realm": REALM,
        "enabled": True,
        "displayName": "OpsPilot (local test)",
        "sslRequired": "external",  # http is accepted only from loopback/private addresses
        "registrationAllowed": False,
        "bruteForceProtected": True,
        "accessTokenLifespan": 300,
        "ssoSessionIdleTimeout": 1800,
        "roles": {"realm": [{"name": name, "description": d} for name, d in ROLES.items()]},
        "clients": [
            {
                "clientId": "opspilot-web",
                "name": "OpsPilot web",
                "enabled": True,
                "protocol": "openid-connect",
                "publicClient": False,
                "clientAuthenticatorType": "client-secret",
                "secret": client_secret,
                "standardFlowEnabled": True,
                "implicitFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "serviceAccountsEnabled": False,
                "redirectUris": [f"{h}/api/auth/oidc/callback" for h in hosts],
                "webOrigins": ["+"],
                "attributes": {
                    "pkce.code.challenge.method": "S256",
                    "post.logout.redirect.uris": "##".join(f"{h}/login" for h in hosts),
                },
                "protocolMappers": [
                    {
                        "name": "opspilot-api audience",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": "opspilot-api",
                            "access.token.claim": "true",
                            "id.token.claim": "false",
                        },
                    }
                ],
            }
        ],
        "users": [
            {
                "username": name,
                "enabled": True,
                "emailVerified": True,
                "firstName": name.capitalize(),
                "lastName": "Test",
                "email": f"{name}@opspilot.test",
                "credentials": [{"type": "password", "value": passwords[name], "temporary": False}],
                "realmRoles": roles,
            }
            for name, roles in USERS.items()
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("KEYCLOAK_PORT", "8180")))
    parser.add_argument("--web-port", type=int, action="append", help="web server port(s) for redirect URIs")
    args = parser.parse_args()
    web_ports = sorted(set(args.web_port or [int(os.environ.get("WEB_PORT", "3000")), 3100]))
    for p in [args.port, *web_ports]:
        if not 1 <= p <= 65535:
            raise SystemExit("ports must be TCP ports")
    OUT.mkdir(parents=True, exist_ok=True)
    client_secret = secrets.token_urlsafe(32)
    passwords = {name: secrets.token_urlsafe(18) for name in USERS}
    issuer = f"http://127.0.0.1:{args.port}/realms/{REALM}"
    # Owner-only on macOS (Docker Desktop's file sharing lets the container read it). A native Linux engine enforces the
    # mode against the container's user, so there it is world-readable; var/ is git-ignored and oidc-down removes it.
    realm_mode = 0o600 if sys.platform == "darwin" else 0o644
    write(OUT / "realm.json", json.dumps(realm(client_secret, passwords, web_ports), indent=2), realm_mode)
    write(
        OUT / "oidc.env",
        "# Written by scripts/oidc_setup.py (make oidc-up). Local test settings only; never commit.\n"
        "# API: verify the users' access tokens (D189)\n"
        "AUTH_MODE=oidc\n"
        f"OIDC_ISSUER={issuer}\n"
        "OIDC_AUDIENCE=opspilot-api\n"
        "OIDC_ROLES_CLAIM=realm_access.roles\n"
        "# web server: authorization code + PKCE sign-in\n"
        "OPSPILOT_WEB_AUTH_MODE=oidc\n"
        f"OPSPILOT_WEB_OIDC_ISSUER={issuer}\n"
        "OPSPILOT_WEB_OIDC_CLIENT_ID=opspilot-web\n"
        f"OPSPILOT_WEB_OIDC_CLIENT_SECRET={client_secret}\n",
        0o600,
    )
    write(
        OUT / "users.env",
        "# Written by scripts/oidc_setup.py: local Keycloak test users\n"
        "# (alice operator+approver, bob approver, carol viewer)\n"
        + "".join(f"OIDC_USER_{n.upper()}_PASSWORD={pw}\n" for n, pw in passwords.items()),
        0o600,
    )
    print(f"wrote var/oidc/realm.json (issuer {issuer}, web ports {web_ports}), oidc.env and users.env")


if __name__ == "__main__":
    main()
