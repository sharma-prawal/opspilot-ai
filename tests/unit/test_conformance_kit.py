"""v0.15 conformance kit: known-good adapters pass it, and each deliberately broken adapter is caught by its check."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from opspilot_shared.connectors.base import Limits, epoch_ns
from opspilot_shared.connectors.conformance import (
    ConformanceCase,
    ConformanceSuite,
    Harness,
    Scenario,
    check_cancellation,
    check_read_only,
    check_redaction,
    check_redirects,
    check_request_values,
    check_typed_errors,
    check_window_and_service,
)
from opspilot_shared.connectors.contract import FetchResult, FetchWindow, QueryTemplate
from opspilot_shared.connectors.declarative import AdapterSpec, DeclarativeConnector, _custom_spec
from opspilot_shared.connectors.loki import LokiConnector
from opspilot_shared.connectors.plugins import PluginContext
from opspilot_shared.connectors.templates import BUILT_IN

SECRET = "conformance-secret-token-0123456789"


# -- Loki (a built-in connector): the kit must accept it ------------------------------------------------------------
def loki_backend(req: httpx.Request, s: Scenario) -> httpx.Response:
    path = req.url.path
    q = parse_qs(req.url.query.decode())
    if path.endswith("/status/buildinfo"):
        return httpx.Response(200, json={"version": "3.5.0"})
    if path.endswith("/labels"):
        return httpx.Response(200, json={"status": "success", "data": ["service_name"]})
    if "/label/" in path:
        return httpx.Response(200, json={"status": "success", "data": ["checkout-api", "payment-service"]})
    query = q.get("query", [""])[0]
    svc = query.split('"')[1]
    n = min(s.records, int(q.get("limit", ["100"])[0]))
    step = (s.end - s.start) / max(n, 1)
    values = [[epoch_ns(s.start + step * i), f'level=error msg="failed {i}" {s.echo}'.strip()] for i in range(n)]
    result = [{"stream": {"service_name": svc}, "values": values}] if values else []
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": result}})


def build_loki(transport: httpx.AsyncBaseTransport, limits: Limits) -> LokiConnector:
    return LokiConnector(
        url="https://loki.conformance.test",
        service_label="service_name",
        templates=list(BUILT_IN),
        limits=limits,
        transport=transport,
    )


class TestLokiPassesTheKit(ConformanceSuite):
    @pytest.fixture
    def conformance_case(self) -> ConformanceCase:
        return ConformanceCase(build=build_loki, respond=loki_backend)


# -- a declarative adapter ------------------------------------------------------------------------------------------
ADAPTER = {
    "kind": "orders_api",
    "name": "Orders log API",
    "base_url": "https://orders.conformance.test/api",
    "auth": {"type": "bearer", "token_env": "ORDERS_API_TOKEN"},
    "time_format": "epoch_ms",
    "test": {"path": "/health", "version": "$.version"},
    "services": {"path": "/services", "params": {"from": "${start}", "to": "${end}"}, "items": "$.services[*]"},
    "templates": [
        {
            "id": "errors",
            "label": "Errors and warnings",
            "signal": "log",
            "path": "/logs/search",
            "params": {"service": "${service}", "from": "${start}", "to": "${end}", "limit": "${limit}"},
            "items": "$.results[*]",
            "fields": {"time": "$.ts", "message": "$.msg", "level": "$.level", "service": "$.svc"},
        },
        {
            "id": "error_ratio",
            "label": "5xx ratio",
            "signal": "metric",
            "metric": "http_5xx_ratio",
            "unit": "ratio",
            "path": "/metrics/error-ratio",
            "params": {"service": "${service}", "from": "${start}", "to": "${end}"},
            "items": "$.points[*]",
            "fields": {"time": "$.t", "value": "$.v"},
        },
    ],
}


def orders_backend(req: httpx.Request, s: Scenario) -> httpx.Response:
    q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
    if req.url.path.endswith("/health"):
        return httpx.Response(200, json={"status": "ok", "version": "1.4.2"})
    if req.url.path.endswith("/services"):
        return httpx.Response(200, json={"services": ["checkout-api", "payment-service", "Bad Name"]})
    start, end = int(q["from"]), int(q["to"])
    step = (end - start) // max(s.records, 1)
    if req.url.path.endswith("/logs/search"):
        n = min(s.records, int(q["limit"]))
        rows = [
            {"ts": start + step * i, "msg": f"payment declined {i} {s.echo}", "level": "error", "svc": q["service"]}
            for i in range(n)
        ]
        return httpx.Response(200, json={"results": rows})
    return httpx.Response(200, json={"points": [{"t": start + step * i, "v": 0.1 * i} for i in range(s.records)]})


def build_orders(transport: httpx.AsyncBaseTransport, limits: Limits) -> DeclarativeConnector:
    spec = AdapterSpec.model_validate(ADAPTER)
    custom = _custom_spec(spec, "adapters.yaml")
    ctx = PluginContext(
        kind=spec.kind,
        env={"ORDERS_API_TOKEN": SECRET},
        limits=limits,
        templates=custom.templates,
        transport=transport,
    )
    return DeclarativeConnector(spec, ctx)


class TestDeclarativeAdapterPassesTheKit(ConformanceSuite):
    @pytest.fixture
    def conformance_case(self) -> ConformanceCase:
        return ConformanceCase(build=build_orders, respond=orders_backend, secrets=[SECRET])


# -- broken adapters: each check catches its own failure ------------------------------------------------------------
class Broken:
    """A minimal adapter whose behaviour each test switches off one rule at a time."""

    def __init__(self, transport: httpx.AsyncBaseTransport, limits: Limits, **flaws: bool) -> None:
        self.flaws = flaws
        self.limits = limits
        self.client = httpx.AsyncClient(
            base_url="https://broken.conformance.test",
            transport=transport,
            follow_redirects=flaws.get("follows_redirects", False),
            headers={"Authorization": f"Bearer {SECRET}"},
        )
        self.t = QueryTemplate(id="logs", connector="broken", label="Logs", query="logs", signal="log", source="plugin")

    id = kind = "broken"
    signal = "log"
    signals = ("log",)

    def info(self) -> dict[str, Any]:
        return {"id": "broken", "kind": "broken", "name": "Broken", "signal": "log", "templates": []}

    def templates(self) -> list[QueryTemplate]:
        return [self.t]

    async def test(self) -> Any:
        from datetime import UTC, datetime

        from opspilot_shared.connectors.contract import ConnectionStatus

        try:
            resp = await self.client.get("/health")
        except httpx.HTTPError:
            return ConnectionStatus(
                connector="broken", status="unavailable", message="down", checked_at=datetime.now(UTC)
            )
        status = "ok" if resp.status_code < 300 else "error"
        return ConnectionStatus(connector="broken", status=status, message=status, checked_at=datetime.now(UTC))

    async def services(self, window: FetchWindow) -> list[str]:
        return []

    async def fetch(self, template: QueryTemplate, service: str, window: FetchWindow) -> FetchResult:
        from datetime import UTC, datetime

        from opspilot_shared.connectors.contract import ConnectorError, QueryProvenance
        from opspilot_shared.uploads.model import LogRecord

        if not self.flaws.get("no_validation"):
            if window.end <= window.start or window.end - window.start > self.limits.max_window:
                raise ConnectorError("invalid_request", "bad window")
            if window.start.tzinfo is None or window.end > datetime.now(UTC):
                raise ConnectorError("invalid_request", "bad window")
            if not service.replace("-", "").isalnum() or not service.islower() or len(service) > 63:
                raise ConnectorError("invalid_request", "bad service")
            if service.startswith("-"):
                raise ConnectorError("invalid_request", "bad service")
        prov = QueryProvenance(
            id=f"broken/logs/{service}",
            connector="broken",
            connector_name="Broken",
            signal="log",
            endpoint="/logs",
            template="logs",
            template_label="Logs",
            service=service,
            query=f"service={service}",
            start=window.start,
            end=window.end,
            status="empty",
            fetched_at=datetime.now(UTC),
        )
        try:
            if self.flaws.get("deletes"):
                await self.client.delete("/logs")
            resp = await self.client.get("/logs", params={"service": service})
            if resp.status_code >= 300:
                kind = (
                    "untyped"
                    if self.flaws.get("untyped")
                    else "redirect_refused"
                    if resp.status_code < 400
                    else "unavailable"
                )
                prov.status, prov.error = "error", {"kind": kind, "message": resp.text}
                return FetchResult(provenance=prov)
            rows = resp.json()["results"]
        except httpx.HTTPError as exc:
            prov.status, prov.error = "error", {"kind": "unavailable", "message": str(exc)}
            return FetchResult(provenance=prov)
        except (KeyError, ValueError):
            prov.status, prov.error = "error", {"kind": "invalid_response", "message": "bad body"}
            return FetchResult(provenance=prov)
        logs = [
            LogRecord(
                ts=window.start + timedelta(seconds=i),
                ts_original=str(i),
                tz="UTC",
                service=service,
                service_source="query",
                source=f"{prov.id}:entry {i + 1}",
                level="ERROR",
                message=str(r),
            )
            for i, r in enumerate(rows)
        ]
        prov.returned, prov.status = len(logs), "ok" if logs else "empty"
        return FetchResult(provenance=prov, logs=logs)


def broken_backend(req: httpx.Request, s: Scenario) -> httpx.Response:
    return httpx.Response(200, json={"results": [f"line {i} {s.echo}" for i in range(s.records)]})


def broken_case(**flaws: bool) -> Harness:
    return Harness(
        ConformanceCase(
            build=lambda transport, limits: Broken(transport, limits, **flaws),  # type: ignore[arg-type,return-value]
            respond=broken_backend,
            secrets=[SECRET],
        )
    )


def test_a_write_request_is_caught() -> None:
    with pytest.raises(AssertionError, match="only GET"):
        check_read_only(broken_case(deletes=True))


def test_following_a_redirect_is_caught() -> None:
    with pytest.raises(AssertionError, match="redirect"):
        check_redirects(broken_case(follows_redirects=True))


def test_missing_validation_is_caught() -> None:
    with pytest.raises(BaseException):  # noqa: B017 - pytest.raises(ConnectorError) failing inside the check
        check_window_and_service(broken_case(no_validation=True))


def test_an_untyped_error_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"untyped|error kind"):
        check_typed_errors(broken_case(untyped=True))


def test_an_echoed_secret_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"secret|redacted"):
        check_redaction(broken_case())


def test_values_beyond_the_service_reaching_the_request_are_caught() -> None:
    calls: list[int] = []

    def build(transport: httpx.AsyncBaseTransport, limits: Limits) -> Any:
        b = Broken(transport, limits)
        original = b.client.get

        async def get(url: str, params: dict[str, str]) -> httpx.Response:  # a request that varies per call
            calls.append(1)
            return await original(url, params={**params, "n": str(len(calls))})

        b.client.get = get  # type: ignore[method-assign]
        return b

    h = broken_case()
    h.case.build = build
    with pytest.raises(AssertionError, match="differ"):
        check_request_values(h)


def test_cancellation_check_passes_for_a_well_behaved_adapter() -> None:
    check_cancellation(broken_case())


def test_the_happy_responders_return_records_in_the_window() -> None:
    h = Harness(ConformanceCase(build=build_orders, respond=orders_backend, secrets=[SECRET]))
    c, rec = h.happy(records=4)
    import asyncio

    res = asyncio.run(c.fetch(c.templates()[0], "checkout-api", h.window))
    assert res.provenance.status == "ok" and res.provenance.returned == 4
    assert json.loads(json.dumps(res.provenance.model_dump(mode="json")))["id"] == "orders_api/errors/checkout-api"
    assert rec.requests[0].headers["Authorization"] == f"Bearer {SECRET}"
