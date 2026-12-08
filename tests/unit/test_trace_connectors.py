"""v0.14 Grafana Tempo and Jaeger connectors: OTLP decoding, the built-in templates, bounds, partial traces, read-only
access and credential safety.

Real connectors and ``ReadOnlyHttp`` against the synthetic trace fixture (``scripts/trace_fixture.py``) on loopback,
which serves the same traces ``make telemetry-up`` sends to real containers. No tracing backend is contacted.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.contract import ConnectorError, FetchWindow, QueryProvenance
from opspilot_shared.connectors.registry import ConnectorRegistry
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from opspilot_shared.connectors.templates import load_templates
from opspilot_shared.connectors.traces import TRACE_TEMPLATES, JaegerConnector, TempoConnector, _hex_id, otlp_spans
from opspilot_shared.web_env import is_backend_only
from tests.fakes import traces as tf
from tests.fakes.traces import JAEGER_TOKEN, TEMPO_TOKEN, FixtureServer, W


@pytest.fixture
def srv() -> Iterator[FixtureServer]:
    with tf.fixture_server() as s:
        yield s


def tempo(srv: FixtureServer, **kw: Any) -> TempoConnector:
    return TempoConnector(url=srv.url, limits=Limits(), **kw)


def jaeger(srv: FixtureServer, **kw: Any) -> JaegerConnector:
    return JaegerConnector(url=srv.url, limits=Limits(), **kw)


CONNECTORS = [tempo, jaeger]


def _prov() -> QueryProvenance:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    return QueryProvenance(
        id="tempo/error_spans/x",
        connector="tempo",
        connector_name="Grafana Tempo",
        endpoint="/api/search",
        template="error_spans",
        template_label="x",
        service="x",
        query="q",
        start=now,
        end=now,
        status="empty",
        fetched_at=now,
    )


def test_ids_are_read_as_hex_or_protobuf_base64() -> None:
    assert _hex_id("0b8efff798038103d269b633813fc60d", 16) == "0b8efff798038103d269b633813fc60d"
    assert _hex_id("C47/95gDgQPSabYzgT/GDQ==", 16) == "0b8efff798038103d269b633813fc60d"  # Tempo's encoding
    assert _hex_id("7uGbfsPBsXQ=", 8) == "eee19b7ec3c1b174"
    assert _hex_id("AAAAAAAAAAA=", 8) is None  # all-zero IDs are invalid in OTLP
    assert _hex_id("not an id", 16) is None and _hex_id(None, 8) is None


def test_otlp_spans_accept_enum_names_and_numbers_and_reject_malformed_spans() -> None:
    def span(**over: Any) -> dict[str, Any]:
        return {
            "traceId": "0b8efff798038103d269b633813fc60d",
            "spanId": "eee19b7ec3c1b174",
            "name": "POST /v1/authorize",
            "startTimeUnixNano": "1794475200000000000",
            "endTimeUnixNano": "1794475202000000000",
            **over,
        }

    rs = [
        {
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "payment-service"}}]},
            "scopeSpans": [
                {
                    "spans": [
                        span(kind="SPAN_KIND_SERVER", status={"code": "STATUS_CODE_ERROR", "message": "pool"}),
                        span(spanId="eee19b7ec3c1b175", kind=3, status={"code": 1}),
                        span(
                            spanId="eee19b7ec3c1b176",
                            status={"code": 2},
                            events=[
                                {
                                    "name": "exception",
                                    "attributes": [
                                        {"key": "exception.type", "value": {"stringValue": "PoolTimeout"}},
                                        {"key": "exception.message", "value": {"stringValue": "waited 2 s"}},
                                    ],
                                }
                            ],
                        ),
                        span(spanId="zz"),  # malformed: rejected and counted
                        span(startTimeUnixNano="soon"),
                    ]
                }
            ],
        }
    ]
    prov = _prov()
    spans = otlp_spans(rs, prov)
    assert prov.rejected == 2 and len(spans) == 3
    a, b, c = spans
    assert (a.kind, a.status, a.message, a.duration_ms, a.service) == (
        "server",
        "error",
        "pool",
        2000.0,
        "payment-service",
    )
    assert (b.kind, b.status) == ("client", "ok")
    assert c.message == "waited 2 s" and c.attributes["exception.type"] == "PoolTimeout"
    with pytest.raises(ConnectorError):
        otlp_spans({"not": "a list"}, prov)


@pytest.mark.parametrize("make", CONNECTORS)
async def test_error_spans_return_the_failing_call_chain_with_citations(srv: FixtureServer, make: Any) -> None:
    c = make(srv)
    res = await c.fetch(c.template("error_spans"), "payment-service", W)
    p = res.provenance
    assert p.status == "ok" and p.signal == "span" and p.returned == len(res.spans) > 0
    assert p.id == f"{c.id}/error_spans/payment-service"
    assert [s.source for s in res.spans[:2]] == [f"{p.id}:span 1", f"{p.id}:span 2"]
    assert p.traces and p.traces["traces_read"] == 20 and p.traces["matching_traces"] == 20
    assert p.truncated and any("20-trace limit" in i for i in p.issues)
    services = {s.service for s in res.spans}
    assert services == {"checkout-api", "payment-service"}  # whole traces: the caller is visible too
    matched = [s for s in res.spans if s.attributes.get("matched")]
    assert matched and all(s.service == "payment-service" and s.status == "error" for s in matched)
    pool = next(s for s in matched if s.name == "acquire connection payments-db")
    assert pool.kind == "internal" and pool.duration_ms and pool.duration_ms >= 800
    assert "pool exhausted" in (pool.status_message or "")
    assert pool.attributes["service.version"] == "2.14.0" and pool.attributes["db.system"] == "postgresql"
    by_id = {s.span_id: s for s in res.spans}
    parent = by_id[pool.parent_span_id or ""]
    assert parent.name == "POST /v1/authorize" and parent.service == "payment-service"
    caller = by_id[parent.parent_span_id or ""]
    assert caller.service == "checkout-api" and caller.kind == "client"
    assert caller.attributes["peer.service"] == "payment-service"
    assert not any(s.attributes.get("parent_missing") for s in res.spans)
    assert all(s.ts >= W.start - timedelta(seconds=5) for s in res.spans)


@pytest.mark.parametrize("make", CONNECTORS)
async def test_slow_spans_use_the_configured_threshold(srv: FixtureServer, make: Any) -> None:
    c = make(srv, slow_span_ms=1500)
    res = await c.fetch(c.template("slow_spans"), "checkout-api", W)
    matched = [s for s in res.spans if s.attributes.get("matched")]
    assert matched and all((s.duration_ms or 0) >= 1500 and s.service == "checkout-api" for s in matched)
    assert res.provenance.traces and res.provenance.traces["slow_span_ms"] == 1500
    assert "1500ms" in res.provenance.query
    early = FetchWindow(start=W.start - timedelta(hours=1), end=W.start - timedelta(minutes=20))  # 08:00-08:40
    warm = await c.fetch(c.template("slow_spans"), "search-api", early)
    assert [s.name for s in warm.spans] == ["warm up product cache"]  # the unrelated restart: slow but healthy
    assert warm.spans[0].status == "unset" and warm.spans[0].attributes["service.version"] == "4.2.1"


@pytest.mark.parametrize("make", CONNECTORS)
async def test_no_matching_trace_is_empty_not_an_error(srv: FixtureServer, make: Any) -> None:
    c = make(srv)
    res = await c.fetch(c.template("error_spans"), "search-api", W)
    assert res.provenance.status == "empty" and res.provenance.error is None and res.spans == []
    assert not res.provenance.truncated


@pytest.mark.parametrize("make", CONNECTORS)
async def test_the_span_limit_keeps_matched_spans_and_flags_partial_traces(srv: FixtureServer, make: Any) -> None:
    c = make(srv, max_traces=6, max_spans=10)
    res = await c.fetch(c.template("error_spans"), "payment-service", W)
    p = res.provenance
    assert len(res.spans) == 10 and p.truncated
    assert any("10-span limit was reached" in i for i in p.issues)
    assert all(s.attributes.get("matched") for s in res.spans)  # the matched spans were kept first
    assert any(s.attributes.get("parent_missing") for s in res.spans)
    assert any("reference a parent span that is not in the snapshot" in i for i in p.issues)
    assert p.traces and p.traces["max_traces"] == 6 and p.traces["traces_read"] == 6


@pytest.mark.parametrize("make", CONNECTORS)
async def test_services_connection_test_and_auth(srv: FixtureServer, make: Any) -> None:
    c = make(srv)
    assert await c.services(W) == ["checkout-api", "payment-service", "search-api"]
    ok = await c.test()
    assert ok.status == "ok"
    token = TEMPO_TOKEN if c.id == "tempo" else JAEGER_TOKEN
    assert (await make(srv, bearer_token=token).test()).status == "ok"
    bad = await make(srv, bearer_token="wrong-token-123").test()
    assert bad.status == "auth_error" and "wrong-token-123" not in bad.message
    res = await make(srv, bearer_token="wrong-token-123").fetch(c.template("error_spans"), "payment-service", W)
    assert res.provenance.status == "error" and res.provenance.error["kind"] == "auth_error"  # type: ignore[index]
    assert "wrong-token-123" not in json.dumps(res.provenance.model_dump(mode="json"))


async def test_tempo_reads_only_search_and_returned_trace_ids_with_get(srv: FixtureServer) -> None:
    c = tempo(srv, max_traces=3, tenant_id="opspilot-demo")
    await c.fetch(c.template("error_spans"), "payment-service", W)
    calls = srv.calls()
    assert {x["method"] for x in calls} == {"GET"}
    assert next(x["path"] for x in calls) == "/api/search"
    q = calls[0]["query"]
    assert q["q"] == '{ resource.service.name = "payment-service" && status = error }'
    assert q["limit"] == "3" and int(q["start"]) == int(W.start.timestamp())
    assert all(x["path"].startswith("/api/v2/traces/") and len(x["path"]) == 47 for x in calls[1:])
    assert len(calls) == 4
    with pytest.raises(ConnectorError, match="not allowed"):
        await c.http.get_json("/api/v2/traces/../../api/admin")
    with pytest.raises(ConnectorError, match="not allowed"):
        await c.http.get_json("/api/v2/traces/abc")


async def test_jaeger_reads_one_bounded_search_with_get(srv: FixtureServer) -> None:
    c = jaeger(srv, max_traces=4)
    await c.fetch(c.template("error_spans"), "payment-service", W)
    calls = srv.calls()
    assert len(calls) == 1 and calls[0]["method"] == "GET" and calls[0]["path"] == "/api/v3/traces"
    q = calls[0]["query"]
    assert q["query.serviceName"] == "payment-service" and q["query.searchDepth"] == "4"
    assert json.loads(q["query.attributes"]) == {"error": "true"}
    assert q["query.startTimeMin"] == "2026-11-12T09:00:00.000Z"


def _at(hh: int, mm: int) -> datetime:
    return datetime(2026, 11, 12, hh, mm, tzinfo=UTC)


@pytest.mark.parametrize("make", CONNECTORS)
async def test_an_incident_time_anchors_half_of_the_trace_budget_at_the_onset(srv: FixtureServer, make: Any) -> None:
    """Both backends return the most recent matches first: one search over 06:16-09:46 sees only 09:44-09:46, while
    half of the budget read up to the 09:16 alert holds the first failing payments (09:14)."""
    c = make(srv)
    t = c.template("error_spans")
    latest = (await c.fetch(t, "payment-service", FetchWindow(start=_at(6, 16), end=_at(9, 46)))).provenance.traces
    assert latest and latest["sample_from"] >= "2026-11-12T09:40" and "anchored_at" not in latest

    wide = FetchWindow(start=_at(6, 16), end=_at(9, 46), incident_time=_at(9, 16))
    res = await c.fetch(t, "payment-service", wide)
    tr = res.provenance.traces
    assert tr and tr["anchored_at"] == "2026-11-12T09:16:00Z" and tr["traces_read"] == 20
    assert 1 <= tr["read_before_incident"] <= 10
    assert "2026-11-12T09:14" <= tr["sample_from"] < "2026-11-12T09:16" and tr["sample_to"] >= "2026-11-12T09:44"
    assert any("read up to the incident time" in i for i in res.provenance.issues)
    assert min(s.ts for s in res.spans if s.attributes.get("matched")) < _at(9, 16)

    # The operator gave the onset itself: nothing matches before it, and the unused half carries over.
    onset = await c.fetch(t, "payment-service", FetchWindow(start=_at(6, 16), end=_at(9, 46), incident_time=_at(9, 14)))
    assert onset.provenance.traces and onset.provenance.traces["read_before_incident"] == 0
    assert onset.provenance.traces["traces_read"] == 20
    # An incident time outside the window, or a one-trace budget, is one search.
    assert c.reads(FetchWindow(start=_at(9, 0), end=_at(9, 40), incident_time=_at(9, 50))) == [
        (FetchWindow(start=_at(9, 0), end=_at(9, 40), incident_time=_at(9, 50)), 20)
    ]
    assert len(make(srv, max_traces=1).reads(wide)) == 1


async def test_anchored_reads_split_the_requests_at_the_incident_time(srv: FixtureServer) -> None:
    wide = FetchWindow(start=_at(6, 16), end=_at(9, 46), incident_time=_at(9, 16))
    c = jaeger(srv)
    res = await c.fetch(c.template("error_spans"), "payment-service", wide)
    calls = srv.calls()
    assert [x["query"]["query.startTimeMax"] for x in calls] == ["2026-11-12T09:16:00.000Z", "2026-11-12T09:46:00.000Z"]
    assert calls[1]["query"]["query.startTimeMin"] == "2026-11-12T09:16:00.000Z"
    early = res.provenance.traces["read_before_incident"] if res.provenance.traces else -1
    assert calls[0]["query"]["query.searchDepth"] == "10" and calls[1]["query"]["query.searchDepth"] == str(20 - early)
    assert res.provenance.pages == 2


@pytest.mark.parametrize("make", CONNECTORS)
async def test_service_names_cannot_change_the_query(srv: FixtureServer, make: Any) -> None:
    c = make(srv)
    for bad in ('x" || true || "', "payment-service }", "Payment", "a"):
        with pytest.raises(ConnectorError) as exc:
            await c.fetch(c.template("error_spans"), bad, W)
        assert exc.value.kind == "invalid_request"
    assert srv.calls() == []
    with pytest.raises(ConnectorError, match="unknown"):
        c.template("delete_traces")


@pytest.mark.parametrize("make", CONNECTORS)
async def test_the_window_keeps_its_limits(srv: FixtureServer, make: Any) -> None:
    c = make(srv)
    for w in (
        FetchWindow(start=W.start, end=W.start + timedelta(hours=7)),
        FetchWindow(start=W.end, end=W.start),
    ):
        with pytest.raises(ConnectorError):
            await c.fetch(c.template("error_spans"), "payment-service", w)
    assert srv.calls() == []


def test_trace_templates_are_built_in_and_cannot_come_from_the_templates_file(tmp_path: Path) -> None:
    f = tmp_path / "t.json"
    f.write_text(
        json.dumps(
            {
                "templates": [
                    {"id": "all", "connector": "tempo", "signal": "span", "label": "x", "query": "{ $selector }"}
                ]
            }
        )
    )
    templates, problems = load_templates(f)
    assert problems and "built in" in problems[0]
    assert not any(t.connector in ("tempo", "jaeger") for t in templates)  # not in the shared, overridable list
    ids = {(t.connector, t.id, t.default) for t in TRACE_TEMPLATES}
    assert ids == {
        (c, i, d)
        for c in ("tempo", "jaeger")
        for i, d in (("error_spans", True), ("slow_spans", True), ("service_traces", False))
    }


def test_registry_settings_and_web_denylist(srv: FixtureServer) -> None:
    reg = tf.registry(srv.url, tempo_bearer_token=TEMPO_TOKEN, jaeger_password="jaeger-secret-pw", jaeger_username="u")
    assert {"tempo", "jaeger"} <= set(reg.configured)
    text = json.dumps(reg.describe())
    assert TEMPO_TOKEN not in text and "jaeger-secret-pw" not in text
    by_id = {c["id"]: c for c in reg.describe()["connectors"]}
    assert by_id["tempo"]["signals"] == ["span"] and by_id["tempo"]["auth"] == "bearer token"
    assert by_id["jaeger"]["auth"] == "basic auth"
    assert by_id["tempo"]["limits_extra"] == {"max_traces_per_query": 20, "max_spans_per_query": 500}
    off = ConnectorRegistry.from_settings(tf.settings("", jaeger_url=""))
    hint = {c["id"]: c for c in off.describe()["connectors"]}
    assert not hint["tempo"]["configured"] and "TEMPO_URL" in hint["tempo"]["hint"]
    assert "JAEGER_URL" in hint["jaeger"]["hint"]
    bad = ConnectorRegistry.from_settings(tf.settings("http://tempo.example.com", tempo_bearer_token="t0ken-xyz"))
    assert "tempo" not in bad.configured and "https" in bad.describe()["connectors"][-2]["problem"]
    for key in ("TEMPO_URL", "TEMPO_PASSWORD", "JAEGER_BEARER_TOKEN", "TRACES_MAX_SPANS"):
        assert is_backend_only(key)


async def test_snapshot_marks_span_coverage_and_dedupes_shared_traces(srv: FixtureServer) -> None:
    reg = tf.registry(srv.url)
    snap = await collect(
        reg,
        [SourceSelection("tempo", ("error_spans",)), SourceSelection("jaeger", ("error_spans",))],
        ["checkout-api", "payment-service", "search-api"],
        W,
    )
    assert snap.usable and snap.dataset.spans
    keys = [(s.trace_id, s.span_id) for s in snap.dataset.spans]
    assert len(keys) == len(set(keys))  # the same trace read for two services (and from both backends) is kept once
    assert snap.dataset.collected is not None
    assert snap.dataset.collected["span"] == ["checkout-api", "payment-service", "search-api"]
    assert {q.status for q in snap.queries if q.service == "search-api"} == {"empty"}
