"""Create the read-only service account of the local Grafana (v0.14 proxy mode test setup) and write its settings.

Run by ``make telemetry-up`` after the ``grafana`` container is healthy. It signs in as the local admin with the
password generated for this run (``GRAFANA_ADMIN_PASSWORD``, never stored), creates the service account
``opspilot-readonly`` with the **Viewer** role, issues a token and writes ``var/telemetry/grafana.env`` (mode 0600,
git-ignored) with GRAFANA_URL, GRAFANA_TOKEN and the four datasource UIDs provisioned by
``infra/telemetry/grafana/datasources.yaml``. The token is never printed. Loopback only.

Usage::

    GRAFANA_ADMIN_PASSWORD=... uv run python scripts/grafana_setup.py --url http://127.0.0.1:3330
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "var/telemetry/grafana.env"
ACCOUNT = "opspilot-readonly"
UIDS = {
    "GRAFANA_LOKI_UID": "opspilot-loki",
    "GRAFANA_PROMETHEUS_UID": "opspilot-prometheus",
    "GRAFANA_TEMPO_UID": "opspilot-tempo",
    "GRAFANA_JAEGER_UID": "opspilot-jaeger",
}


def _call(url: str, auth: str, method: str = "GET", body: dict[str, object] | None = None) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(  # noqa: S310 - loopback URL checked in main()
        url, method=method, data=data, headers={"Authorization": auth, "Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - loopback URL checked in main()
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--url", default="http://127.0.0.1:3330")
    args = ap.parse_args()
    base = args.url.rstrip("/")
    host = urllib.parse.urlsplit(base).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("refusing: the local Grafana setup only talks to a loopback address", file=sys.stderr)
        return 2
    password = os.environ.get("GRAFANA_ADMIN_PASSWORD", "")
    if not password:
        print("GRAFANA_ADMIN_PASSWORD is not set", file=sys.stderr)
        return 2
    admin = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()

    status, found = _call(f"{base}/api/serviceaccounts/search?query={ACCOUNT}", admin)
    if status != 200 or not isinstance(found, dict):
        print(f"cannot list service accounts (HTTP {status})", file=sys.stderr)
        return 1
    match = [a for a in found.get("serviceAccounts", []) if isinstance(a, dict) and a.get("name") == ACCOUNT]
    if match:
        account = match[0]["id"]
    else:
        status, created = _call(f"{base}/api/serviceaccounts", admin, "POST", {"name": ACCOUNT, "role": "Viewer"})
        if status not in (200, 201) or not isinstance(created, dict):
            print(f"cannot create the service account (HTTP {status})", file=sys.stderr)
            return 1
        account = created["id"]
    key = ""
    for attempt in range(5):  # Grafana occasionally refuses a token right after creating the account
        status, token = _call(
            f"{base}/api/serviceaccounts/{account}/tokens", admin, "POST", {"name": f"opspilot-{secrets.token_hex(4)}"}
        )
        if status == 200 and isinstance(token, dict) and token.get("key"):
            key = str(token["key"])
            break
        time.sleep(1 + attempt)
    if not key:
        print(f"cannot issue a token (HTTP {status})", file=sys.stderr)
        return 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Written by `make telemetry-up` (scripts/grafana_setup.py): Grafana proxy mode for the local test setup.",
        "# A Viewer service-account token of the local Grafana only. Use these instead of LOKI_URL/LOKI_TENANT_ID,",
        "# PROMETHEUS_URL, TEMPO_URL and JAEGER_URL (a backend is configured directly or through Grafana, not both).",
        f"GRAFANA_URL={base}",
        f"GRAFANA_TOKEN={key}",
        *(f"{k}={v}" for k, v in UIDS.items()),
    ]
    fd = os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    OUT.chmod(0o600)
    print(f"Viewer service account {ACCOUNT!r} ready; settings written to {OUT.relative_to(OUT.parents[2])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
