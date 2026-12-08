"""In-process fake Grafana (v0.14 proxy mode tests), served through ``httpx.MockTransport``.

Answers the Grafana endpoints OpsPilot calls, in the shapes grafana/grafana:13.3.2 returned to a Viewer
service-account token (``make telemetry-up``): ``/api/health``, ``/api/datasources/uid/<uid>``,
``/api/access-control/user/permissions`` and ``/api/datasources/proxy/uid/<uid>/<path>``. Proxy requests are forwarded
the way Grafana does: the caller's ``Authorization`` is dropped, the datasource's own settings are applied (the Loki
tenant header) and the request goes to the backend fake: ``FakeTelemetry`` for Loki and Prometheus, the synthetic trace
fixture on loopback for Tempo and Jaeger. Every request is recorded.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from opspilot_shared.config import Settings
from opspilot_shared.connectors.registry import ConnectorRegistry
from tests.fakes.telemetry import TENANT, FakeTelemetry

GRAFANA_URL = "https://grafana.test"
VIEWER_TOKEN = "glsa_fakeViewer0123456789abcdefABCDEF_1a2b3c4d"
EDITOR_TOKEN = "glsa_fakeEditor0123456789abcdefABCDEF_5e6f7a8b"
UIDS = {
    "loki": "opspilot-loki",
    "prometheus": "opspilot-prometheus",
    "tempo": "opspilot-tempo",
    "jaeger": "opspilot-jaeger",
}
VIEWER_PERMISSIONS = {
    "datasources:query": ["datasources:*"],
    "datasources:read": ["datasources:*"],
    "dashboards:read": ["dashboards:*"],
    "folders:read": ["folders:*"],
}
EDITOR_PERMISSIONS = {
    **VIEWER_PERMISSIONS,
    "dashboards:write": ["dashboards:*"],
    "dashboards:create": ["folders:*"],
    "alert.rules:delete": ["folders:*"],
}
_PROXY = re.compile(r"^/api/datasources/proxy/uid/([^/]+)(/.*)$")
_DATASOURCE = re.compile(r"^/api/datasources/uid/([^/]+)$")


@dataclass
class Seen:
    method: str
    path: str
    params: dict[str, str]
    authorization: str | None


@dataclass
class FakeGrafana:
    telemetry: FakeTelemetry = field(default_factory=FakeTelemetry)
    traces_url: str | None = None  # the trace fixture server, for Tempo and Jaeger datasources
    types: dict[str, str] = field(default_factory=lambda: {uid: kind for kind, uid in UIDS.items()})
    permissions_status: int = 200
    datasource_status: int = 200  # 403: the token may query a datasource but not read its settings
    requests: list[Seen] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def settings(self, **over: Any) -> Settings:
        base: dict[str, Any] = {
            "grafana_url": GRAFANA_URL,
            "grafana_token": VIEWER_TOKEN,
            "grafana_loki_uid": UIDS["loki"],
            "grafana_prometheus_uid": UIDS["prometheus"],
            "telemetry_templates_file": str(
                Path(__file__).resolve().parents[2] / "infra/telemetry/query-templates.json"
            ),
        }
        if self.traces_url:
            base |= {"grafana_tempo_uid": UIDS["tempo"], "grafana_jaeger_uid": UIDS["jaeger"]}
        return Settings(_env_file=None, **(base | over))  # type: ignore[call-arg]

    def registry(self, **over: Any) -> ConnectorRegistry:
        t = self.transport()
        kinds = ("grafana", "loki", "prometheus", "tempo", "jaeger")
        return ConnectorRegistry.from_settings(self.settings(**over), transports=dict.fromkeys(kinds, t))

    # -- Grafana ------------------------------------------------------------------------------------------------
    def _handle(self, request: httpx.Request) -> httpx.Response:
        path, auth = request.url.path, request.headers.get("authorization")
        self.requests.append(Seen(request.method, path, dict(request.url.params), auth))
        if path == "/api/health":
            return httpx.Response(200, json={"database": "ok", "version": "13.3.2", "commit": "fake"})
        if auth not in (f"Bearer {VIEWER_TOKEN}", f"Bearer {EDITOR_TOKEN}"):
            return httpx.Response(401, json={"message": "Invalid API key", "traceID": ""})
        if request.method != "GET":
            return httpx.Response(405, json={"message": "only GET in this fake"})
        if path == "/api/access-control/user/permissions":
            if self.permissions_status != 200:
                return httpx.Response(self.permissions_status, json={"message": "forbidden"})
            return httpx.Response(200, json=EDITOR_PERMISSIONS if auth.endswith(EDITOR_TOKEN) else VIEWER_PERMISSIONS)
        if (m := _DATASOURCE.match(path)) and self.datasource_status != 200:
            return httpx.Response(self.datasource_status, json={"message": "Permission denied"})
        if m := _DATASOURCE.match(path):
            kind = self.types.get(m.group(1))
            if kind is None:
                return httpx.Response(404, json={"message": "Data source not found"})
            return httpx.Response(
                200, json={"uid": m.group(1), "type": kind, "name": f"{kind} (fake)", "access": "proxy"}
            )
        if m := _PROXY.match(path):
            kind = self.types.get(m.group(1))
            if kind is None:
                return httpx.Response(404, json={"message": "Unable to find datasource", "traceID": ""})
            return self._forward(kind, m.group(2), request)
        return httpx.Response(404, json={"message": "Not found"})

    def _forward(self, kind: str, rest: str, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if kind in ("loki", "prometheus"):
            headers = {"X-Scope-OrgID": TENANT} if kind == "loki" else {}  # the datasource's tenant header
            backend = httpx.Request("GET", f"http://{kind}.test{rest}", params=params, headers=headers)
            return self.telemetry.transport().handle_request(backend)
        if not self.traces_url:
            return httpx.Response(502, json={"message": "no trace backend in this fake"})
        r = httpx.get(f"{self.traces_url}{rest}", params=params, timeout=10)
        return httpx.Response(
            r.status_code, content=r.content, headers={"content-type": r.headers.get("content-type", "")}
        )
