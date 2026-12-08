"""The synthetic Tempo / Jaeger trace fixture (``scripts/trace_fixture.py``) on a loopback port.

Tests run the same fixture server that browser journeys use, through the real connectors and ``ReadOnlyHttp``. The
traces are the ones ``make telemetry-up`` sends to real Tempo and Jaeger containers. Contract testing only: no
tracing backend is contacted.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from opspilot_shared.config import Settings
from opspilot_shared.connectors.contract import FetchWindow
from opspilot_shared.connectors.registry import ConnectorRegistry

ROOT = Path(__file__).resolve().parents[2]
_FIX = ROOT / "scripts/trace_fixture.py"
_spec = importlib.util.spec_from_file_location("trace_fixture", _FIX)
assert _spec and _spec.loader
tf = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("trace_fixture", tf)
_spec.loader.exec_module(tf)

TEMPO_TOKEN = "tempo-fixture-readonly"
JAEGER_TOKEN = "jaeger-fixture-readonly"
SERVICES = ["checkout-api", "payment-service", "search-api"]
INCIDENT_TIME = "2026-11-12T09:14:00Z"
# Around the onset: payment-service 2.14.0 starts at 09:12:20Z, payments fail from 09:14Z.
W = FetchWindow(
    start=datetime.fromisoformat("2026-11-12T09:00:00+00:00"), end=datetime.fromisoformat("2026-11-12T09:40:00+00:00")
)
WINDOW = {"start": "2026-11-12T09:00:00Z", "end": "2026-11-12T09:40:00Z"}


class FixtureServer:
    def __init__(self) -> None:
        self.httpd = tf.serve(0)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def calls(self) -> list[dict[str, Any]]:
        with urllib.request.urlopen(f"{self.url}/_fixture/state", timeout=5) as r:
            return json.loads(r.read())["calls"]  # type: ignore[no-any-return]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@contextmanager
def fixture_server() -> Iterator[FixtureServer]:
    srv = FixtureServer()
    try:
        yield srv
    finally:
        srv.close()


def settings(url: str, **over: Any) -> Settings:
    return Settings(_env_file=None, **{"tempo_url": url, "jaeger_url": url, **over})  # type: ignore[call-arg]


def registry(url: str, **over: Any) -> ConnectorRegistry:
    return ConnectorRegistry.from_settings(settings(url, **over))
