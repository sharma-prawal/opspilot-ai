"""Conformance kit for custom adapters (v0.15).

Every custom adapter (an entry-point plugin or a declarative adapter) must pass these checks before it is deployed.
They exercise the adapter against a fake backend the adapter's author describes, through a recording transport, and
check the contract OpsPilot relies on:

- **read-only:** GET only, or POST to paths the author declares as documented read queries; one destination; no
  secret in a URL;
- **no redirects:** a 3xx answer is an error (``redirect_refused``) and its target is never requested;
- **bounds:** the window (timezone, order, maximum length, not in the future) and the service are validated before
  any request; log/span results respect the line limit and are marked truncated; series respect the series limit; an
  oversized answer is an error, not a crash;
- **provenance:** id ``<kind>/<template>/<service>``, the requested window, the query and endpoint, a status that
  matches the records, ``returned`` equal to the records sent, and every record's source prefixed with the id;
- **typed errors:** 401/403, 404, 429, 5xx, a timeout, a refused connection, a non-JSON body and an unexpected JSON
  shape each become a typed error; ``fetch`` and ``test`` never raise for a backend failure;
- **redaction:** configured secrets never appear in info, statuses, errors, queries or records, and credential-shaped
  text in a record is redacted (and counted);
- **cancellation:** a cancelled fetch stops promptly and sends nothing more;
- **request values stay data:** the requests for two services differ only by the service value, so nothing else from
  a request reaches the query.

Use it from pytest by subclassing :class:`ConformanceSuite` and providing a ``conformance_case`` fixture::

    from opspilot_shared.connectors.conformance import ConformanceCase, ConformanceSuite, Scenario

    class TestMyAdapter(ConformanceSuite):
        @pytest.fixture
        def conformance_case(self) -> ConformanceCase:
            return ConformanceCase(build=build_my_connector, respond=my_fake_backend, secrets=["s3cret-token"])

``build(transport, limits)`` returns the adapter wired to the given transport; ``respond(request, scenario)`` answers
like the real backend would, returning ``scenario.records`` items (``scenario.series`` series for metric templates)
with timestamps inside ``scenario.start`` to ``scenario.end`` and ``scenario.echo`` inside every message.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import httpx
import pytest

from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.contract import (
    ConnectionStatus,
    ConnectorError,
    ErrorKind,
    FetchResult,
    FetchWindow,
    QueryTemplate,
    TelemetryConnector,
)

ERROR_KINDS = set(get_args(ErrorKind))
INJECTIONS = ('a"} or {x="1', "checkout api", "../admin", "x\nlevel=error", "CheckOut", "-svc", "svc;drop", "a" * 80)
CREDENTIAL_TEXT = "password=hunter2-conformance"


@dataclass(frozen=True)
class Scenario:
    """What the fake backend should answer for one request."""

    start: datetime
    end: datetime
    records: int = 3
    series: int = 1
    echo: str = ""


Responder = Callable[[httpx.Request, Scenario], httpx.Response]


@dataclass
class ConformanceCase:
    build: Callable[[httpx.AsyncBaseTransport, Limits], TelemetryConnector]
    respond: Responder
    secrets: Sequence[str] = ()
    service: str = "checkout-api"
    other_service: str = "payment-service"
    read_only_post_paths: Sequence[str] = ()  # POST paths that are documented read queries (e.g. /index/_search)
    templates: Sequence[str] | None = None  # template ids to exercise (default: all)


@dataclass
class Recorder:
    """An ``httpx.MockTransport`` that records every request and answers through ``handler``."""

    handler: Callable[[httpx.Request], Any]
    requests: list[httpx.Request] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        async def handle(request: httpx.Request) -> httpx.Response:
            await request.aread()
            self.requests.append(request)
            result = self.handler(request)
            if asyncio.iscoroutine(result):
                result = await result
            assert isinstance(result, httpx.Response)
            return result

        return httpx.MockTransport(handle)


def default_window() -> FetchWindow:
    end = (datetime.now(UTC) - timedelta(hours=1)).replace(second=0, microsecond=0)
    return FetchWindow(start=end - timedelta(hours=1), end=end)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class Harness:
    """Builds the adapter against a recorder for each check."""

    def __init__(self, case: ConformanceCase, limits: Limits | None = None) -> None:
        self.case = case
        self.limits = limits or Limits(timeout=2.0, max_log_lines=50, max_series=5, max_response_bytes=512 * 1024)
        self.window = default_window()

    def scenario(self, **kw: Any) -> Scenario:
        return Scenario(start=self.window.start, end=self.window.end, **kw)

    def connector(self, handler: Callable[[httpx.Request], Any]) -> tuple[TelemetryConnector, Recorder]:
        rec = Recorder(handler)
        return self.case.build(rec.transport(), self.limits), rec

    def happy(self, **kw: Any) -> tuple[TelemetryConnector, Recorder]:
        scenario = self.scenario(**kw)
        return self.connector(lambda req: self.case.respond(req, scenario))

    def templates(self, connector: TelemetryConnector) -> list[QueryTemplate]:
        ts = connector.templates()
        if self.case.templates is not None:
            ts = [t for t in ts if t.id in self.case.templates]
        assert ts, "the adapter exposes no templates to check"
        return ts

    def records(self, result: FetchResult) -> list[Any]:
        return [*result.logs, *result.metrics, *result.spans, *result.events]

    def dump(self, value: Any) -> str:
        if isinstance(value, FetchResult | ConnectionStatus):
            return value.model_dump_json()
        return json.dumps(value, default=str)

    def assert_no_secret(self, where: str, text: str) -> None:
        for secret in self.case.secrets:
            assert secret not in text, f"a configured secret appears in {where}"


# -- checks ---------------------------------------------------------------------------------------------------------
def check_info(h: Harness) -> None:
    c, rec = h.happy()
    info = c.info()
    for key in ("id", "kind", "name", "signal", "templates"):
        assert key in info, f"info() lacks {key!r}"
    assert info["id"] == c.id and info["kind"] == c.kind, "info() id/kind differ from the connector's"
    h.assert_no_secret("info()", h.dump(info))
    for t in c.templates():
        assert t.connector == c.kind, f"template {t.id} names connector {t.connector!r}, not {c.kind!r}"
        assert t.returns in c.signals, f"template {t.id} returns {t.returns!r}, which is not in signals {c.signals}"
    assert not rec.requests, "info() and templates() must not call the backend"


def check_read_only(h: Harness) -> None:
    c, rec = h.happy()

    async def go() -> None:
        await c.test()
        await c.services(h.window)
        for t in h.templates(c):
            await c.fetch(t, h.case.service, h.window)

    run(go())
    assert rec.requests, "the adapter sent no request"
    origin = (rec.requests[0].url.scheme, rec.requests[0].url.host, rec.requests[0].url.port)
    for r in rec.requests:
        assert (r.url.scheme, r.url.host, r.url.port) == origin, f"request to a second destination: {r.url.host}"
        if r.method == "POST":
            assert r.url.path in h.case.read_only_post_paths, f"POST {r.url.path} is not a declared read-only query"
        else:
            assert r.method == "GET", f"{r.method} {r.url.path}: only GET (or declared read-only POST) is allowed"
            assert not r.content, f"GET {r.url.path} has a body"
        h.assert_no_secret(f"the URL {r.url.path}", str(r.url))


def check_redirects(h: Harness) -> None:
    def redirect(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://redirect.invalid/elsewhere"})

    c, rec = h.connector(redirect)
    status = run(c.test())
    assert status.status != "ok", "test() reported ok after a redirect"
    for t in h.templates(c):
        res = run(c.fetch(t, h.case.service, h.window))
        assert res.provenance.status == "error", f"{t.id}: a redirect was not an error"
        assert (res.provenance.error or {}).get("kind") == "redirect_refused", f"{t.id}: expected redirect_refused"
    assert all(r.url.host != "redirect.invalid" for r in rec.requests), "a redirect was followed"


def check_window_and_service(h: Harness) -> None:
    c, rec = h.happy()
    t = h.templates(c)[0]
    w = h.window
    long = h.limits.max_window + timedelta(minutes=1)
    future = datetime.now(UTC) + timedelta(hours=2)
    bad_windows = {
        "end before start": FetchWindow(start=w.end, end=w.start),
        "longer than the limit": FetchWindow(start=w.end - long, end=w.end),
        "in the future": FetchWindow(start=future - timedelta(minutes=30), end=future),
        "without a timezone": FetchWindow(start=w.start.replace(tzinfo=None), end=w.end.replace(tzinfo=None)),
    }
    for why, bad in bad_windows.items():
        with pytest.raises(ConnectorError) as exc:
            run(c.fetch(t, h.case.service, bad))
        assert exc.value.kind == "invalid_request", f"a window {why} raised {exc.value.kind}, not invalid_request"
    for svc in INJECTIONS:
        with pytest.raises(ConnectorError) as exc:
            run(c.fetch(t, svc, w))
        assert exc.value.kind == "invalid_request", f"service {svc!r} was not refused as invalid_request"
    assert not rec.requests, "a request was sent for an invalid window or service"


def check_caps(h: Harness) -> None:
    for t in h.templates(h.happy()[0]):
        c, _ = h.happy(records=h.limits.max_log_lines * 3, series=h.limits.max_series * 3)
        res = run(c.fetch(t, h.case.service, h.window))
        p = res.provenance
        if p.status == "error":
            assert (p.error or {}).get("kind") in ERROR_KINDS, f"{t.id}: untyped error {p.error}"
            continue
        assert len(res.logs) <= h.limits.max_log_lines, f"{t.id}: {len(res.logs)} log lines over the limit"
        if t.returns in ("log", "span"):
            assert p.truncated, f"{t.id}: more results than the limit but not marked truncated"
        series = {tuple(sorted(m.labels.items())) for m in res.metrics}
        assert len(series) <= h.limits.max_series, f"{t.id}: {len(series)} series over the limit"
    tiny = Harness(h.case, Limits(timeout=2.0, max_log_lines=5000, max_series=200, max_response_bytes=64 * 1024))
    big = "x" * 2000
    for t in tiny.templates(tiny.happy()[0]):
        c, _ = tiny.happy(records=400, echo=big)
        res = run(c.fetch(t, h.case.service, tiny.window))
        size = len(res.model_dump_json())
        ok = res.provenance.status == "error" and (res.provenance.error or {}).get("kind") == "response_too_large"
        assert ok or size < 4 * 1024 * 1024, f"{t.id}: an oversized answer was neither refused nor bounded"


def check_provenance(h: Harness) -> None:
    c, _ = h.happy(records=3)
    for t in h.templates(c):
        res = run(c.fetch(t, h.case.service, h.window))
        p = res.provenance
        records = h.records(res)
        expected = f"{c.kind}/{t.id}/{h.case.service}"
        assert p.id == expected, f"provenance id {p.id!r}, expected {expected!r}"
        assert (p.connector, p.template, p.service) == (c.kind, t.id, h.case.service), f"{t.id}: provenance fields"
        assert (p.start, p.end) == (h.window.start, h.window.end), f"{t.id}: provenance window differs"
        assert p.query and p.endpoint, f"{t.id}: provenance lacks the query or the endpoint"
        assert p.returns == t.returns, f"{t.id}: provenance signal {p.returns!r} vs template {t.returns!r}"
        assert p.status in ("ok", "empty"), f"{t.id}: happy path ended with status {p.status} ({p.error})"
        assert (p.status == "ok") == bool(records), f"{t.id}: status {p.status!r} with {len(records)} record(s)"
        assert records, f"{t.id}: the happy path returned no records (check the responder)"
        assert p.returned == len(records), f"{t.id}: returned={p.returned}, {len(records)} record(s)"
        for r in records:
            assert r.source.startswith(f"{expected}:"), f"{t.id}: record source {r.source!r} lacks the query id"
            assert r.service == h.case.service, f"{t.id}: a record of service {r.service!r}"
            assert h.window.start - timedelta(minutes=5) <= r.ts <= h.window.end + timedelta(minutes=5), (
                f"{t.id}: a record outside the window"
            )
        wrong = {"log": res.metrics or res.spans, "metric": res.logs or res.spans, "span": res.logs or res.metrics}
        assert not wrong[t.returns] and not res.events, f"{t.id}: records of another signal"


def _status(code: int, body: str = "") -> Callable[[httpx.Request], httpx.Response]:
    return lambda req: httpx.Response(code, text=body, headers={"Content-Type": "application/json"})


def _raise(exc: type[Exception]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(req: httpx.Request) -> httpx.Response:
        raise exc("conformance", request=req)  # type: ignore[call-arg]

    return handler


def check_typed_errors(h: Harness) -> None:
    secret = h.case.secrets[0] if h.case.secrets else "no-secret-configured"
    failures: dict[str, tuple[Callable[[httpx.Request], Any], set[str]]] = {
        "401": (_status(401, json.dumps({"error": f"bad token {secret}"})), {"auth_error", "permission_denied"}),
        "403": (_status(403, json.dumps({"error": "forbidden"})), {"auth_error", "permission_denied"}),
        "404": (_status(404, json.dumps({"error": "no such path"})), {"not_found", "query_error"}),
        "429": (_status(429, json.dumps({"error": "slow down"})), {"rate_limited"}),
        "500": (_status(500, json.dumps({"error": f"boom {secret}"})), {"unavailable"}),
        "503": (_status(503, "unavailable"), {"unavailable", "rate_limited"}),
        "timeout": (_raise(httpx.ReadTimeout), {"timeout"}),
        "refused": (_raise(httpx.ConnectError), {"unavailable"}),
        "not JSON": (_status(200, "<html>not json</html>"), {"invalid_response"}),
        "unexpected JSON": (_status(200, json.dumps({"unexpected": True})), {"invalid_response", "query_error"}),
    }
    for name, (handler, expected) in failures.items():
        c, _ = h.connector(handler)
        status = run(c.test())
        assert isinstance(status, ConnectionStatus), f"{name}: test() did not return a ConnectionStatus"
        if name != "unexpected JSON":  # a health probe may legitimately ignore the body's shape
            assert status.status != "ok", f"{name}: test() reported ok"
        h.assert_no_secret(f"test() after {name}", h.dump(status))
        for t in h.templates(c):
            res = run(c.fetch(t, h.case.service, h.window))  # must not raise
            p = res.provenance
            assert p.status == "error", f"{t.id} after {name}: status {p.status!r}, expected error"
            kind = (p.error or {}).get("kind")
            assert kind in ERROR_KINDS, f"{t.id} after {name}: untyped error {p.error}"
            assert kind in expected, f"{t.id} after {name}: error kind {kind!r}, expected one of {sorted(expected)}"
            assert not h.records(res), f"{t.id} after {name}: records with an error"
            h.assert_no_secret(f"the {name} error of {t.id}", h.dump(res))


def check_redaction(h: Harness) -> None:
    c, rec = h.happy(records=3, echo=" ".join([*h.case.secrets, CREDENTIAL_TEXT]))
    h.assert_no_secret("info()", h.dump(c.info()))
    h.assert_no_secret("test()", h.dump(run(c.test())))
    for t in h.templates(c):
        res = run(c.fetch(t, h.case.service, h.window))
        text = h.dump(res)
        h.assert_no_secret(f"the result of {t.id}", text)
        if res.logs:
            assert "hunter2-conformance" not in text, f"{t.id}: credential-shaped text in a log record was not redacted"
            assert res.provenance.redactions >= 1, f"{t.id}: a redaction was made but not counted"
    assert rec.requests


def check_cancellation(h: Harness) -> None:
    started = asyncio.Event()
    count = {"after": 0, "cancelled": False}

    async def hang(req: httpx.Request) -> httpx.Response:
        if count["cancelled"]:
            count["after"] += 1
        started.set()
        await asyncio.sleep(3600)
        return httpx.Response(200)

    c, _ = h.connector(hang)
    t = h.templates(c)[0]

    async def go() -> None:
        task = asyncio.create_task(c.fetch(t, h.case.service, h.window))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        count["cancelled"] = True
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await asyncio.sleep(0.2)

    run(go())
    assert count["after"] == 0, "the adapter sent requests after it was cancelled"


def check_request_values(h: Harness) -> None:
    def requests_for(service: str) -> list[str]:
        c, rec = h.happy(records=2)
        for t in h.templates(c):
            run(c.fetch(t, service, h.window))
        return [f"{r.method} {r.url} {r.content.decode('utf-8', 'replace')}" for r in rec.requests]

    a = requests_for(h.case.service)
    b = requests_for(h.case.other_service)
    assert len(a) == len(b), "the number of requests depends on the service"
    swapped = [x.replace(h.case.other_service, h.case.service) for x in b]
    assert swapped == a, "requests for two services differ in more than the service value"
    assert all(h.case.service in x for x in a), "the service never reaches a request (is the query scoped?)"


CHECKS: dict[str, Callable[[Harness], None]] = {
    "info": check_info,
    "read_only": check_read_only,
    "redirects": check_redirects,
    "window_and_service": check_window_and_service,
    "caps": check_caps,
    "provenance": check_provenance,
    "typed_errors": check_typed_errors,
    "redaction": check_redaction,
    "cancellation": check_cancellation,
    "request_values": check_request_values,
}


class ConformanceSuite:
    """Subclass in a test module and provide a ``conformance_case`` fixture (see the module docstring)."""

    def test_conformance_info(self, conformance_case: ConformanceCase) -> None:
        check_info(Harness(conformance_case))

    def test_conformance_read_only(self, conformance_case: ConformanceCase) -> None:
        check_read_only(Harness(conformance_case))

    def test_conformance_redirects(self, conformance_case: ConformanceCase) -> None:
        check_redirects(Harness(conformance_case))

    def test_conformance_window_and_service(self, conformance_case: ConformanceCase) -> None:
        check_window_and_service(Harness(conformance_case))

    def test_conformance_caps(self, conformance_case: ConformanceCase) -> None:
        check_caps(Harness(conformance_case))

    def test_conformance_provenance(self, conformance_case: ConformanceCase) -> None:
        check_provenance(Harness(conformance_case))

    def test_conformance_typed_errors(self, conformance_case: ConformanceCase) -> None:
        check_typed_errors(Harness(conformance_case))

    def test_conformance_redaction(self, conformance_case: ConformanceCase) -> None:
        check_redaction(Harness(conformance_case))

    def test_conformance_cancellation(self, conformance_case: ConformanceCase) -> None:
        check_cancellation(Harness(conformance_case))

    def test_conformance_request_values(self, conformance_case: ConformanceCase) -> None:
        check_request_values(Harness(conformance_case))
