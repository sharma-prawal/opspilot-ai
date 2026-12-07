"""The synthetic GitHub / Argo CD change-history fixture (``scripts/change_history_fixture.py``) on a loopback port.

Tests run the same fixture server that browser journeys use, through the real connectors and ``ReadOnlyHttp``.
Contract testing only: no GitHub or Argo CD account, token or endpoint is contacted.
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
_FIX = ROOT / "scripts/change_history_fixture.py"
_spec = importlib.util.spec_from_file_location("change_history_fixture", _FIX)
assert _spec and _spec.loader
ch = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("change_history_fixture", ch)
_spec.loader.exec_module(ch)

STORY = ROOT / "infra/changes/sources.fixture.yaml"
SCENARIOS = ROOT / "infra/changes/sources.scenarios.yaml"
GITHUB_TOKEN = "github_pat_fixture_readonly"
CLASSIC_TOKEN = "ghp_fixture_classic_token"
ARGOCD_TOKEN = "argocd-fixture-readonly"
# The same incident window as the CloudWatch fixture: 2026-11-18 13:30Z to 15:30Z.
W = FetchWindow(
    start=datetime.fromisoformat("2026-11-18T13:30:00+00:00"), end=datetime.fromisoformat("2026-11-18T15:30:00+00:00")
)


class FixtureServer:
    def __init__(self) -> None:
        self.httpd = ch.serve(0)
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


def settings(url: str, sources: Path = STORY, **over: Any) -> Settings:
    base: dict[str, Any] = {
        "github_changes_enabled": True,
        "github_changes_api_url": url,
        "github_changes_token": GITHUB_TOKEN,
        "argocd_url": url,
        "argocd_token": ARGOCD_TOKEN,
        "change_sources_file": sources,
    }
    return Settings(_env_file=None, **{**base, **over})  # type: ignore[call-arg]


def registry(url: str, sources: Path = STORY, **over: Any) -> ConnectorRegistry:
    return ConnectorRegistry.from_settings(settings(url, sources, **over))
