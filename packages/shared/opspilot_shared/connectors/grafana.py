"""Grafana datasource proxy mode (v0.14): Loki, Prometheus, Tempo and Jaeger through the Grafana a team already runs.

Many teams reach their backends only through Grafana. In proxy mode a connector's base URL is
``<GRAFANA_URL>/api/datasources/proxy/uid/<uid>`` and its only credential is one Grafana service-account token
(``GRAFANA_TOKEN``, Viewer role). The backend's own URL, tenant and credentials stay in the Grafana datasource;
OpsPilot never sees them. The backend connector is unchanged: the same allowlisted GET paths, now below the proxy
prefix, so nothing but those read endpoints of the configured datasources is reachable.

Datasource UIDs are configured (``GRAFANA_LOKI_UID`` …), never discovered. A backend is configured either directly
(``LOKI_URL`` …) or through Grafana, never both. The connection test adds three Grafana checks to the backend's own:
Grafana answers (``/api/health``), the UID names a datasource of the expected type (``/api/datasources/uid/<uid>``),
and the token holds no write permission (``/api/access-control/user/permissions``; a write-capable token is flagged,
not refused, as for classic GitHub tokens).

Verified against grafana/grafana:13.3.2 in ``make telemetry-up`` with a Viewer service-account token.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from opspilot_shared.connectors.contract import (
    ConnectionStatus,
    ConnectorError,
    ConnectorKind,
    FetchResult,
    FetchWindow,
    QueryTemplate,
    Signal,
    TelemetryConnector,
)
from opspilot_shared.connectors.http import ReadOnlyHttp, validate_base_url

GRAFANA_PROXY = "/api/datasources/proxy/uid/"
GRAFANA_HEALTH = "/api/health"
GRAFANA_PERMISSIONS = "/api/access-control/user/permissions"
_UID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")  # Grafana datasource UIDs: at most 40 of these characters
_WRITE = re.compile(r":(write|create|delete)$")

# connector -> Grafana datasource plugin type, and the direct settings that proxy mode leaves to the datasource
PROXIED: dict[str, dict[str, Any]] = {
    "loki": {
        "type": "loki",
        "direct": ("LOKI_URL", "LOKI_TENANT_ID", "LOKI_BEARER_TOKEN", "LOKI_USERNAME", "LOKI_PASSWORD"),
    },
    "prometheus": {
        "type": "prometheus",
        "direct": ("PROMETHEUS_URL", "PROMETHEUS_BEARER_TOKEN", "PROMETHEUS_USERNAME", "PROMETHEUS_PASSWORD"),
    },
    "tempo": {
        "type": "tempo",
        "direct": ("TEMPO_URL", "TEMPO_TENANT_ID", "TEMPO_BEARER_TOKEN", "TEMPO_USERNAME", "TEMPO_PASSWORD"),
    },
    "jaeger": {"type": "jaeger", "direct": ("JAEGER_URL", "JAEGER_BEARER_TOKEN", "JAEGER_USERNAME", "JAEGER_PASSWORD")},
}


@dataclass(frozen=True, slots=True)
class GrafanaVia:
    """Where a proxied connector goes: the validated Grafana base URL, the datasource UID and the token."""

    grafana_url: str
    uid: str
    token: str = ""

    @property
    def proxy_url(self) -> str:
        return f"{self.grafana_url}{GRAFANA_PROXY}{self.uid}"


def grafana_via(settings: Any, kind: str) -> GrafanaVia | None:
    """The proxy route for ``kind`` (``None`` when its UID is not set), or ``ConnectorError('not_configured')``."""
    uid = str(getattr(settings, f"grafana_{kind}_uid", "") or "").strip()
    if not uid:
        return None
    env = f"GRAFANA_{kind.upper()}_UID"
    if not _UID.match(uid):
        raise ConnectorError("not_configured", f"{env} must be a Grafana datasource UID (letters, digits, - and _)")
    direct = [name for name in PROXIED[kind]["direct"] if _is_set(getattr(settings, name.lower(), ""))]
    if direct:
        raise ConnectorError(
            "not_configured",
            f"{env} is set together with {', '.join(direct)}: configure {kind} either directly or through Grafana, "
            "not both (through Grafana, the datasource holds the backend's URL, tenant and credentials)",
        )
    token = settings.grafana_token.get_secret_value().strip()
    if not settings.grafana_url.strip() or not token:
        raise ConnectorError(
            "not_configured", f"{env} needs GRAFANA_URL and GRAFANA_TOKEN (a Viewer service-account token)"
        )
    return GrafanaVia(validate_base_url(settings.grafana_url, has_credentials=True), uid, token)


def _is_set(value: Any) -> bool:
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return bool(str(value or "").strip())


class GrafanaProxied:
    """A Loki, Prometheus, Tempo or Jaeger connector whose base URL is a Grafana datasource proxy.

    Queries, services and templates are the backend connector's own; this adds the Grafana checks to the connection
    test and says in the connector info how the backend is reached.
    """

    def __init__(
        self,
        inner: TelemetryConnector,
        via: GrafanaVia,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.inner = inner
        self.via = via
        self.expected_type = str(PROXIED[inner.kind]["type"])
        self.grafana = ReadOnlyHttp(
            via.grafana_url,
            allowed_paths=[GRAFANA_HEALTH, f"/api/datasources/uid/{via.uid}", GRAFANA_PERMISSIONS],
            headers={"Authorization": f"Bearer {via.token}"},
            secrets=[via.token],
            timeout=timeout,
            transport=transport,
        )
        self._writes: list[str] | None = None  # write-like permissions seen by the last connection test

    # -- TelemetryConnector: the backend's own --------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.inner.id

    @property
    def kind(self) -> ConnectorKind:
        return self.inner.kind

    @property
    def signal(self) -> Signal:
        return self.inner.signal

    @property
    def signals(self) -> tuple[Signal, ...]:
        return self.inner.signals

    def templates(self) -> list[QueryTemplate]:
        return self.inner.templates()

    async def services(self, window: FetchWindow) -> list[str]:
        return await self.inner.services(window)

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        result = await self.inner.fetch(template, service, window)
        result.provenance.via = {
            "kind": "grafana",
            "grafana": self.via.grafana_url,
            "datasource_uid": self.via.uid,
            "datasource_type": self.expected_type,
        }
        return result

    def __getattr__(self, name: str) -> Any:  # template(), limits, … of the backend connector
        return getattr(self.inner, name)

    def info(self) -> dict[str, Any]:
        info = self.inner.info()
        info["auth"] = "Grafana service-account token"
        info["via"] = {
            "kind": "grafana",
            "grafana": self.via.grafana_url,
            "datasource_uid": self.via.uid,
            "datasource_type": self.expected_type,
            **({"token_can_write": True} if self._writes else {}),
        }
        info.pop("tenant", None)  # the tenant, if any, is set in the Grafana datasource
        return info

    # -- connection test --------------------------------------------------------------------------------------------
    async def test(self) -> ConnectionStatus:
        now = datetime.now(UTC)
        t0 = time.perf_counter()
        try:
            version = await self._grafana_version()
            await self._check_datasource()
            note = await self._permission_note()
        except ConnectorError as exc:
            status = exc.kind if exc.kind in ("auth_error", "permission_denied", "unavailable") else "error"
            if exc.kind == "timeout":
                status = "unavailable"
            return ConnectionStatus(
                connector=self.id,
                status=status,  # type: ignore[arg-type]
                message=f"Grafana: {exc.message}",
                checked_at=now,
            )
        backend = await self.inner.test()
        prefix = f"through Grafana{f' {version}' if version else ''}, datasource {self.via.uid}: "
        return backend.model_copy(
            update={
                "message": prefix + backend.message + note,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1) if backend.status == "ok" else None,
            }
        )

    async def _grafana_version(self) -> str | None:
        doc, _ = await self.grafana.get_json(GRAFANA_HEALTH)
        return str(doc.get("version"))[:20] if isinstance(doc, dict) and doc.get("version") else None

    async def _check_datasource(self) -> None:
        try:
            doc, _ = await self.grafana.get_json(f"/api/datasources/uid/{self.via.uid}")
        except ConnectorError as exc:
            if exc.kind == "not_found":
                raise ConnectorError(
                    "not_found", f"no datasource with UID {self.via.uid!r} is visible to this token"
                ) from exc
            if exc.kind in ("auth_error", "permission_denied") and exc.status == 403:
                return  # the token may query but not read datasource settings: the type is not checked
            raise
        found = str(doc.get("type") or "") if isinstance(doc, dict) else ""
        if found != self.expected_type:
            raise ConnectorError(
                "invalid_response",
                f"datasource {self.via.uid!r} is a {found or 'unknown'} datasource, not {self.expected_type}",
            )

    async def _permission_note(self) -> str:
        try:
            doc, _ = await self.grafana.get_json(GRAFANA_PERMISSIONS)
        except ConnectorError as exc:
            if exc.kind in ("unavailable", "timeout") or (exc.kind == "auth_error" and exc.status != 403):
                raise
            self._writes = None
            return " The token's permissions could not be read; use a Viewer service account."
        actions = doc if isinstance(doc, dict) else {}
        self._writes = sorted(a for a in actions if isinstance(a, str) and _WRITE.search(a))
        if not self._writes:
            return ""
        return (
            f" The token can change Grafana ({len(self._writes)} write permission(s), e.g. {self._writes[0]}): "
            "OpsPilot only reads, but prefer a Viewer service account."
        )
