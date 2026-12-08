"""v0.16: configuration for the local test Alertmanager (``make alerts-up``).

Writes, under ``var/alerts/`` (git-ignored):

- ``alertmanager.yml``: one route to one webhook receiver, the OpsPilot API on this machine
  (``http://host.docker.internal:<port>/api/v1/alerts/alertmanager``), with resolved notifications on;
- ``webhook-token``: a fresh random bearer token that Alertmanager reads with ``credentials_file``;
- ``alerts.env``: the API settings that accept it (``ALERTS_ENABLED``, ``ALERTMANAGER_WEBHOOK_TOKEN``, the local routing
  file and the age limit the historical synthetic incident needs). Source it when starting the API.

The token is never printed. Each run issues a new one, so restart the API after ``make alerts-up``.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "var" / "alerts"

CONFIG = """\
# Written by scripts/alerts_setup.py for the local test Alertmanager (make alerts-up). Not for production use.
route:
  receiver: opspilot
  group_by: [alertname, service]
  group_wait: 5s
  group_interval: 30s
  repeat_interval: 4h
receivers:
  - name: opspilot
    webhook_configs:
      - url: http://host.docker.internal:{port}/api/v1/alerts/alertmanager
        send_resolved: true
        max_alerts: 100
        http_config:
          authorization:
            type: Bearer
            credentials_file: /etc/alertmanager/secrets/webhook-token
"""


def write(path: Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-port", type=int, default=int(os.environ.get("API_PORT", "8000")))
    args = parser.parse_args()
    if not 1 <= args.api_port <= 65535:
        raise SystemExit("--api-port must be a TCP port")
    OUT.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(36)  # 48 characters; the API requires at least 32
    write(OUT / "alertmanager.yml", CONFIG.format(port=args.api_port), 0o644)
    # Owner-only on macOS (Docker Desktop's file sharing lets the container read it). A native Linux engine enforces the
    # mode against the container's "nobody" user, so there it is world-readable; var/ is git-ignored and
    # `make alerts-down` removes the file.
    write(OUT / "webhook-token", token, 0o600 if sys.platform == "darwin" else 0o644)
    write(
        OUT / "alerts.env",
        "# Written by scripts/alerts_setup.py (make alerts-up). Local test settings only; never commit.\n"
        "ALERTS_ENABLED=true\n"
        f"ALERTMANAGER_WEBHOOK_TOKEN={token}\n"
        "ALERT_SOURCES_FILE=infra/alerts/sources.local.yaml\n"
        "# the synthetic incident is historical (2026-11-12); real alerts use the default of 24 h\n"
        "ALERT_MAX_AGE_HOURS=2160\n",
        0o600,
    )
    print(f"wrote var/alerts/alertmanager.yml (webhook → API port {args.api_port}), webhook-token and alerts.env")


if __name__ == "__main__":
    main()
