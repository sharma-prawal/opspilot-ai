"""opspilot-elasticsearch: the conformance kit for both engines, query shapes, records and the connection test."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from opspilot_elasticsearch import ELASTICSEARCH, OPENSEARCH, templates
from opspilot_elasticsearch.connector import SearchConnector, check_template, field, parse_time

from opspilot_shared.config import Settings
from opspilot_shared.connectors.base import Limits
from opspilot_shared.connectors.conformance import ConformanceCase, ConformanceSuite, Scenario
from opspilot_shared.connectors.contract import FetchWindow, QueryTemplate
from opspilot_shared.connectors.registry import ConnectorRegistry

KEY = "Y29uZm9ybWFuY2U6a2V5LTAxMjM0NTY3ODk="
WINDOW = FetchWindow(start=datetime(2026, 11, 12, 8, 0, tzinfo=UTC), end=datetime(2026, 11, 12, 10, 0, tzinfo=UTC))


def root(engine: str) -> dict[str, Any]:
    version: dict[str, Any] = {"number": "9.5.7" if engine == "elasticsearch" else "3.10.1"}
    if engine == "opensearch":
        version["distribution"] = "opensearch"
    return {"name": "node", "cluster_name": "c", "version": version}


def backend(engine: str, privileges: dict[str, Any] | None = None) -> Any:
    def respond(req: httpx.Request, s: Scenario) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/":
            return httpx.Response(200, json=root(engine))
        if req.url.path.endswith("_has_privileges"):
            return httpx.Response(
                200, json=privileges or {"cluster": {"all": False}, "index": {"logs-*": {"write": False}}}
            )
        body = json.loads(req.content or b"{}")
        if "aggs" in body and "services" in body["aggs"]:
            return httpx.Response(
                200,
                json={
                    "hits": {"hits": []},
                    "aggregations": {
                        "services": {
                            "buckets": [{"key": "checkout-api"}, {"key": "Not A Slug"}, {"key": "payment-service"}]
                        }
                    },
                },
            )
        if body.get("size") == 0 and "aggs" not in body:
            return httpx.Response(200, json={"_shards": {"total": 1}, "hits": {"hits": []}})
        svc = body["query"]["bool"]["filter"][0]["term"]["service.name"]
        if "aggs" in body:
            step = (s.end - s.start) / max(s.records, 1)
            buckets = [
                {"key": int((s.start + step * i).timestamp() * 1000), "doc_count": i + 1} for i in range(s.records)
            ]
            return httpx.Response(200, json={"hits": {"hits": []}, "aggregations": {"t": {"buckets": buckets}}})
        n = min(s.records, body["size"])
        step = (s.end - s.start) / max(n, 1)
        hits = [
            {
                "_source": {
                    "@timestamp": (s.end - step * i).isoformat(),
                    "message": f"payment declined {i} {s.echo}",
                    "log": {"level": "error"},
                    "service": {"name": svc},
                    "trace": {"id": f"t{i}"},
                }
            }
            for i in range(n)
        ]
        return httpx.Response(
            200, json={"_shards": {"total": 1, "failed": 0}, "hits": {"total": {"value": s.records}, "hits": hits}}
        )

    return respond


def build(engine: str) -> Any:
    def make(transport: httpx.AsyncBaseTransport, limits: Limits) -> SearchConnector:
        return SearchConnector(
            engine=engine,
            url=f"https://{engine}.conformance.test:9200",
            index="logs-*",
            service_label="service.name",
            api_key=KEY if engine == "elasticsearch" else "",
            username="" if engine == "elasticsearch" else "reader",
            password="" if engine == "elasticsearch" else "reader-secret-0123",
            templates=list(templates(engine)),
            limits=limits,
            transport=transport,
        )

    return make


class TestElasticsearchConformance(ConformanceSuite):
    @pytest.fixture
    def conformance_case(self) -> ConformanceCase:
        return ConformanceCase(
            build=build("elasticsearch"),
            respond=backend("elasticsearch"),
            secrets=[KEY],
            read_only_post_paths=["/logs-*/_search", "/_security/user/_has_privileges"],
        )


class TestOpenSearchConformance(ConformanceSuite):
    @pytest.fixture
    def conformance_case(self) -> ConformanceCase:
        return ConformanceCase(
            build=build("opensearch"),
            respond=backend("opensearch"),
            secrets=["reader-secret-0123"],
            read_only_post_paths=["/logs-*/_search"],
        )


def connector(engine: str = "elasticsearch", **kw: Any) -> tuple[SearchConnector, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    scenario = Scenario(start=WINDOW.start, end=WINDOW.end, records=kw.pop("records", 3))
    respond = kw.pop("respond", None) or backend(engine, kw.pop("privileges", None))

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return respond(req, scenario)

    return build(engine)(httpx.MockTransport(handler), Limits()), seen


async def test_the_service_and_window_are_filters_never_query_text() -> None:
    c, seen = connector()
    t = next(t for t in c.templates() if t.id == "errors_warnings")
    res = await c.fetch(t, "checkout-api", WINDOW)
    body = json.loads(seen[-1].content)
    assert seen[-1].url.path == "/logs-*/_search" and seen[-1].headers["Authorization"] == f"ApiKey {KEY}"
    filters = body["query"]["bool"]["filter"]
    assert filters[0] == {"term": {"service.name": "checkout-api"}}
    assert filters[1]["range"]["@timestamp"]["gte"] == "2026-11-12T08:00:00Z"
    qs = body["query"]["bool"]["must"][0]["query_string"]
    assert "checkout-api" not in qs["query"] and qs["query"].startswith("log.level:(error")
    assert qs["allow_leading_wildcard"] is False and body["size"] == Limits().max_log_lines + 1
    assert res.provenance.endpoint == "POST /logs-*/_search"
    assert res.provenance.query.startswith("service.name:checkout-api AND (log.level:(error")
    assert [r.message for r in res.logs] == ["payment declined 2", "payment declined 1", "payment declined 0"]
    assert res.logs[0].trace_id == "t2" and res.logs[0].level == "ERROR" and not res.logs[0].level_inferred


async def test_error_counts_are_buckets_with_real_zeros() -> None:
    c, seen = connector(records=5)
    t = next(t for t in c.templates() if t.id == "error_count")
    res = await c.fetch(t, "checkout-api", WINDOW)
    hist = json.loads(seen[-1].content)["aggs"]["t"]["date_histogram"]
    assert hist["min_doc_count"] == 0 and hist["fixed_interval"] == "30s"
    assert [m.value for m in res.metrics] == [1, 2, 3, 4, 5] and res.metrics[0].metric == "log_error_count"
    assert res.provenance.step_seconds == 30 and res.provenance.series == 1


async def test_a_window_without_matches_is_empty_not_flat_zero() -> None:
    def zeros(req: httpx.Request, s: Scenario) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "hits": {"hits": []},
                "aggregations": {
                    "t": {"buckets": [{"key": 1794470400000, "doc_count": 0}, {"key": 1794470430000, "doc_count": 0}]}
                },
            },
        )

    c, _ = connector(respond=zeros)
    res = await c.fetch(next(t for t in c.templates() if t.id == "error_count"), "checkout-api", WINDOW)
    assert res.provenance.status == "empty" and not res.metrics


@pytest.mark.parametrize(
    ("engine", "answer", "needle", "status"),
    [
        ("elasticsearch", root("opensearch"), "this is OpenSearch 3.10.1: configure it with OPENSEARCH_URL", "error"),
        (
            "opensearch",
            root("elasticsearch"),
            "this is Elasticsearch 9.5.7: configure it with ELASTICSEARCH_URL",
            "error",
        ),
        ("elasticsearch", {"tagline": "hello"}, "not Elasticsearch's cluster info", "error"),
    ],
)
async def test_the_connection_test_names_the_engine(engine: str, answer: Any, needle: str, status: str) -> None:
    def respond(req: httpx.Request, s: Scenario) -> httpx.Response:
        return httpx.Response(200, json=answer)

    c, _ = connector(engine, respond=respond)
    result = await c.test()
    assert result.status == status and needle in result.message


async def test_the_connection_test_warns_about_write_privileges() -> None:
    c, _ = connector(
        privileges={"cluster": {"all": False, "manage": True}, "index": {"logs-*": {"read": True, "write": True}}}
    )
    result = await c.test()
    assert result.status == "ok" and "version 9.5.7" in result.message
    assert "can change the cluster (2 privilege(s), e.g. manage)" in result.message
    ok, _ = connector()
    assert (await ok.test()).message == "Elasticsearch answered (version 9.5.7); index 'logs-*' is readable"


async def test_an_empty_pattern_is_reported() -> None:
    def respond(req: httpx.Request, s: Scenario) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(200, json=root("opensearch"))
        return httpx.Response(200, json={"_shards": {"total": 0}, "hits": {"hits": []}})

    c, _ = connector("opensearch", respond=respond)
    assert (await c.test()).message.endswith("no index matches 'logs-*' yet")


async def test_services_come_from_a_terms_aggregation() -> None:
    c, seen = connector()
    assert await c.services(WINDOW) == ["checkout-api", "payment-service"]
    assert json.loads(seen[-1].content)["aggs"]["services"]["terms"] == {"field": "service.name", "size": 200}


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"index": "../_cluster"}, "invalid index"),
        ({"index": "_all"}, "invalid index"),
        ({"index": "logs-*/_doc"}, "invalid index"),
        ({"service_label": "service name"}, "invalid service field"),
    ],
)
def test_settings_are_validated(kw: dict[str, Any], needle: str) -> None:
    from opspilot_shared.connectors.contract import ConnectorError

    base = {
        "engine": "elasticsearch",
        "url": "https://es.test",
        "index": "logs-*",
        "service_label": "service.name",
        "templates": [],
        "limits": Limits(),
    }
    with pytest.raises(ConnectorError, match=needle):
        SearchConnector(**{**base, **kw})


@pytest.mark.parametrize(
    ("query", "signal", "ok"),
    [
        ("$level:(warn)", "log", True),
        ("*", "metric", True),
        ("*error", "log", False),
        ("service.name:$service", "log", False),
        ("x", "span", False),
    ],
)
def test_operator_templates_follow_the_rules(query: str, signal: str, ok: bool) -> None:
    t = QueryTemplate(
        id="extra",
        connector="elasticsearch",
        label="X",
        query=query.ljust(3),
        signal=signal,
        metric="x_count" if signal == "metric" else None,
        source="file",
    )  # type: ignore[arg-type]
    if ok:
        check_template(t)
    else:
        with pytest.raises(ValueError):
            check_template(t)


def test_fields_and_times() -> None:
    assert field({"service": {"name": "a"}}, "service.name") == "a"
    assert field({"service.name": "b"}, "service.name") == "b"
    assert field({"service": "x"}, "service.name") is None
    assert parse_time("2026-11-12T09:14:00.123Z") == datetime(2026, 11, 12, 9, 14, 0, 123000, tzinfo=UTC)
    assert parse_time(1794474840000) == datetime(2026, 11, 12, 9, 14, tzinfo=UTC)
    assert parse_time(["2026-11-12T09:14:00Z"]) and parse_time("soon") is None


async def test_the_plugin_loads_through_its_real_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """No monkeypatching of OpsPilot: the installed entry point, CONNECTOR_PLUGINS and ELASTICSEARCH_* settings."""
    s = Settings(_env_file=None, connector_plugins="elasticsearch,opensearch")  # type: ignore[call-arg]
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return backend("elasticsearch")(req, Scenario(start=WINDOW.start, end=WINDOW.end))

    reg = ConnectorRegistry.from_settings(
        s,
        environ={"ELASTICSEARCH_URL": "https://es.example.test", "ELASTICSEARCH_API_KEY": KEY, "DB_PASSWORD": "no"},
        transports={"elasticsearch": httpx.MockTransport(handler)},
    )
    doc = reg.describe()
    es = next(c for c in doc["connectors"] if c["id"] == "elasticsearch")
    os_ = next(c for c in doc["connectors"] if c["id"] == "opensearch")
    assert (
        es["configured"] and es["custom"]["package"] == "opspilot-elasticsearch" and es["custom"]["verified"] is False
    )
    assert es["auth"] == "API key" and KEY not in json.dumps(doc)
    assert not os_["configured"] and os_["hint"].startswith("set OPENSEARCH_URL")
    assert (await reg.get("elasticsearch").test()).status == "ok"
    assert ELASTICSEARCH.kind == "elasticsearch" and OPENSEARCH.kind == "opensearch"
    assert {r.url.host for r in seen} == {"es.example.test"}


def test_the_guard_wraps_the_plugin() -> None:
    s = Settings(_env_file=None, connector_plugins="elasticsearch")  # type: ignore[call-arg]
    reg = ConnectorRegistry.from_settings(s, environ={"ELASTICSEARCH_URL": "https://es.example.test"})
    from opspilot_shared.connectors.plugins import CustomConnector

    c = reg.get("elasticsearch")
    assert isinstance(c, CustomConnector) and isinstance(c.inner, SearchConnector)
    with pytest.raises(Exception, match="lower-case slug"):
        asyncio.run(c.fetch(c.templates()[0], "Bad Service", WINDOW))
    assert WINDOW.end - WINDOW.start == timedelta(hours=2)
