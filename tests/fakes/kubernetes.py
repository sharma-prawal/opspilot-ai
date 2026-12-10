"""The synthetic Kubernetes API fixture (``scripts/kubernetes_fixture.py``) on a loopback port (v0.21).

Tests run the same fixture server that the local demo uses, through the real connector and ``ReadOnlyHttp``. Contract
testing only: no cluster, kubeconfig or token is contacted.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opspilot_shared.config import Settings
from opspilot_shared.connectors.registry import ConnectorRegistry

ROOT = Path(__file__).resolve().parents[2]
_FIX = ROOT / "scripts/kubernetes_fixture.py"
_spec = importlib.util.spec_from_file_location("kubernetes_fixture", _FIX)
assert _spec and _spec.loader
kf = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("kubernetes_fixture", kf)
_spec.loader.exec_module(kf)

K8S_TOKEN = "k8s-fixture-readonly"


class K8sServer:
    def __init__(self) -> None:
        self.httpd = kf.serve(0)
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
def k8s_server() -> Iterator[K8sServer]:
    srv = K8sServer()
    try:
        yield srv
    finally:
        srv.close()


def k8s_settings(url: str, sources: Path, **over: Any) -> Settings:
    base: dict[str, Any] = {"kubernetes_url": url, "kubernetes_token": K8S_TOKEN, "change_sources_file": sources}
    return Settings(_env_file=None, **{**base, **over})  # type: ignore[call-arg]


def k8s_registry(url: str, sources: Path, **over: Any) -> ConnectorRegistry:
    return ConnectorRegistry.from_settings(k8s_settings(url, sources, **over))
