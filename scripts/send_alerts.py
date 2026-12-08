"""v0.16: post synthetic alerts to the local test Alertmanager (``make alerts-send``), which forwards them to OpsPilot.

Scenarios match the local synthetic telemetry (``make telemetry-up``), whose incident fired on 2026-11-12 at 09:16 UTC:

- ``checkout``: CheckoutErrors for checkout-api (mapped by ``infra/alerts/sources.local.yaml``);
- ``latency``: CheckoutLatency for checkout-api a few minutes later (joins the same incident within merge_minutes);
- ``unmapped``: DiskFull for a service the routing file does not list (stays in the inbox as unmapped).

``--resolve`` sends the same alerts with an end time, so Alertmanager sends a *resolved* notification. Only
127.0.0.1 is contacted.
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from datetime import UTC, datetime, timedelta

SCENARIOS: dict[str, dict[str, object]] = {
    "checkout": {
        "labels": {"alertname": "CheckoutErrors", "service": "checkout-api", "severity": "critical", "env": "local"},
        "annotations": {
            "summary": "checkout-api 5xx ratio above 5%",
            "description": "Synthetic alert for the local telemetry incident (payments failing after a pool change).",
        },
        "startsAt": "2026-11-12T09:16:00Z",
    },
    "latency": {
        "labels": {"alertname": "CheckoutLatency", "service": "checkout-api", "severity": "warning", "env": "local"},
        "annotations": {"summary": "checkout-api p95 latency above 1 s"},
        "startsAt": "2026-11-12T09:21:00Z",
    },
    "unmapped": {
        "labels": {"alertname": "DiskFull", "service": "billing-batch", "severity": "warning", "env": "local"},
        "annotations": {"summary": "billing-batch disk 92% full"},
        "startsAt": "2026-11-12T09:30:00Z",
    },
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scenarios", nargs="*", metavar="SCENARIO", help=f"one or more of {sorted(SCENARIOS)}")
    parser.add_argument("--resolve", action="store_true", help="send the alerts as resolved")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ALERTMANAGER_PORT", "9093")))
    args = parser.parse_args()
    unknown = [s for s in args.scenarios if s not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s) {unknown}; choose from {sorted(SCENARIOS)}")
    now = datetime.now(UTC)
    ends = now - timedelta(seconds=1) if args.resolve else now + timedelta(hours=1)
    end = ends.isoformat().replace("+00:00", "Z")
    alerts = [
        {**SCENARIOS[name], "endsAt": end, "generatorURL": "http://127.0.0.1:3320/explore"}
        for name in args.scenarios or ["checkout"]
    ]
    req = urllib.request.Request(
        f"http://127.0.0.1:{args.port}/api/v2/alerts",
        data=json.dumps(alerts).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as res:  # noqa: S310 - fixed loopback URL
        kind = "resolved" if args.resolve else "firing"
        print(f"Alertmanager accepted {len(alerts)} alert(s) ({kind}): HTTP {res.status}")


if __name__ == "__main__":
    main()
