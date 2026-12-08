"""v0.14 Grafana datasource proxy mode: Loki, Prometheus, Tempo and Jaeger through one Grafana and a Viewer token.

The backends are the in-process Loki/Prometheus fakes and the synthetic trace fixture behind ``tests/fakes/grafana.py``,
which forwards proxy requests the way Grafana 13.3.2 does (verified with ``make telemetry-up``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from opspilot_agents.report import _query_section, _via_note
from opspilot_shared.connectors.contract import ConnectorError, FetchWindow
from opspilot_shared.connectors.grafana import GrafanaProxied
from opspilot_shared.connectors.snapshot import SourceSelection, collect
from opspilot_shared.web_env import is_backend_only
from tests.fakes import traces as tf
from tests.fakes.grafana import EDITOR_TOKEN, GRAFANA_URL, UIDS, VIEWER_TOKEN, FakeGrafana
from tests.fakes.telemetry import window_dt

START, END = window_dt()
W = FetchWindow(start=START, end=END, incident_time=datetime(2026, 11, 12, 9, 16, tzinfo=UTC))
PROXIED = ("loki", "prometheus", "tempo", "jaeger")


@pytest.fixture
def srv() -> Iterator[tf.FixtureServer]:
    with tf.fixture_server() as s:
        yield s


@pytest.fixture
def grafana(srv: tf.FixtureServer) -> FakeGrafana:
    return FakeGrafana(traces_url=srv.url)


def test_all_four_backends_are_configured_through_grafana_without_exposing_the_token(grafana: FakeGrafana) -> None:
    reg = grafana.registry()
    described = reg.describe()
    assert VIEWER_TOKEN not in json.dumps(described)
    by_id = {c["id"]: c for c in described["connectors"]}
    for kind in PROXIED:
        c = by_id[kind]
        assert c["configured"] and c["auth"] == "Grafana service-account token"
        assert c["endpoint"] == f"{GRAFANA_URL}/api/datasources/proxy/uid/{UIDS[kind]}"
        assert c["via"] == {
            "kind": "grafana",
            "grafana": GRAFANA_URL,
            "datasource_uid": UIDS[kind],
            "datasource_type": kind,
        }
        assert "tenant" not in c  # the Loki/Tempo tenant lives in the Grafana datasource
        assert isinstance(reg.get(kind), GrafanaProxied)
    assert by_id["loki"]["templates"] and by_id["tempo"]["slow_span_ms"] == 1000  # the backend connector's own info


@pytest.mark.parametrize(
    ("over", "kind", "problem"),
    [
        ({"loki_url": "http://loki.test"}, "loki", "set together with LOKI_URL"),
        ({"loki_tenant_id": "acme"}, "loki", "set together with LOKI_TENANT_ID"),
        ({"prometheus_bearer_token": "x" * 12}, "prometheus", "PROMETHEUS_BEARER_TOKEN"),
        ({"tempo_url": "http://tempo.test"}, "tempo", "either directly or through Grafana, not both"),
        ({"grafana_jaeger_uid": "bad uid!"}, "jaeger", "must be a Grafana datasource UID"),
        ({"grafana_token": ""}, "loki", "needs GRAFANA_URL and GRAFANA_TOKEN"),
        ({"grafana_url": ""}, "prometheus", "needs GRAFANA_URL and GRAFANA_TOKEN"),
        ({"grafana_url": "http://grafana.example.com"}, "loki", "credentials are only sent over https"),
    ],
)
def test_ambiguous_or_incomplete_proxy_settings_are_reported_not_guessed(
    grafana: FakeGrafana, over: dict[str, str], kind: str, problem: str
) -> None:
    reg = grafana.registry(**over)
    assert kind not in reg.configured
    item = next(c for c in reg.describe()["connectors"] if c["id"] == kind)
    assert problem in item["problem"] and VIEWER_TOKEN not in json.dumps(item)
    with pytest.raises(ConnectorError, match="not configured"):
        reg.get(kind)


def test_unconfigured_hint_names_both_ways(grafana: FakeGrafana) -> None:
    reg = FakeGrafana().registry(grafana_loki_uid="", grafana_prometheus_uid="")
    hints = {c["id"]: c.get("hint") for c in reg.describe()["connectors"]}
    assert hints["loki"] == "set LOKI_URL or GRAFANA_LOKI_UID (see .env.example)"
    assert "GRAFANA_JAEGER_UID" in str(hints["jaeger"])


@pytest.mark.parametrize("kind", PROXIED)
async def test_connection_test_checks_grafana_the_datasource_type_and_then_the_backend(
    grafana: FakeGrafana, kind: str
) -> None:
    st = await grafana.registry().get(kind).test()
    assert st.status == "ok", st.message
    assert st.message.startswith(f"through Grafana 13.3.2, datasource {UIDS[kind]}: ")
    assert "answered" in st.message and "write permission" not in st.message
    paths = [r.path for r in grafana.requests]
    assert paths[:3] == ["/api/health", f"/api/datasources/uid/{UIDS[kind]}", "/api/access-control/user/permissions"]
    assert all(p.startswith(f"/api/datasources/proxy/uid/{UIDS[kind]}/") for p in paths[3:])
    assert {r.method for r in grafana.requests} == {"GET"}


async def test_a_wrong_or_unknown_datasource_and_a_bad_token_fail_clearly(grafana: FakeGrafana) -> None:
    wrong = await grafana.registry(grafana_loki_uid=UIDS["prometheus"]).get("loki").test()
    assert wrong.status == "error" and "is a prometheus datasource, not loki" in wrong.message
    missing = await grafana.registry(grafana_loki_uid="no-such-uid").get("loki").test()
    assert missing.status == "error" and "no datasource with UID 'no-such-uid'" in missing.message
    bad = await grafana.registry(grafana_token="glsa_wrong_token_000000000000").get("prometheus").test()
    assert bad.status == "auth_error" and bad.message.startswith("Grafana: ")
    assert "glsa_wrong_token" not in bad.message


async def test_a_write_capable_token_is_flagged_not_refused(grafana: FakeGrafana) -> None:
    c = grafana.registry(grafana_token=EDITOR_TOKEN).get("loki")
    st = await c.test()
    assert st.status == "ok"
    assert "The token can change Grafana (3 write permission(s), e.g. alert.rules:delete)" in st.message
    assert "prefer a Viewer service account" in st.message and EDITOR_TOKEN not in st.message
    assert c.info()["via"]["token_can_write"] is True
    grafana.permissions_status = 403
    st = await grafana.registry().get("loki").test()
    assert st.status == "ok" and "permissions could not be read" in st.message


async def test_a_token_that_cannot_read_datasource_settings_still_connects(grafana: FakeGrafana) -> None:
    grafana.datasource_status = 403  # the type is then not checked; the backend's own test still runs
    st = await grafana.registry().get("prometheus").test()
    assert st.status == "ok" and "Prometheus answered" in st.message


async def test_queries_go_only_through_the_proxy_with_the_backend_paths_and_record_the_route(
    grafana: FakeGrafana,
) -> None:
    reg = grafana.registry()
    sources = [
        SourceSelection(connector="loki", templates=["errors_warnings"]),
        SourceSelection(connector="prometheus", templates=["http_5xx_ratio"]),
        SourceSelection(connector="tempo", templates=["error_spans"]),
        SourceSelection(connector="jaeger", templates=["error_spans"]),
    ]
    snap = await collect(reg, sources, ["payment-service"], W)
    by = {q.connector: q for q in snap.queries}
    assert all(q.status == "ok" for q in snap.queries), [(q.id, q.error) for q in snap.queries]
    for kind in PROXIED:
        assert by[kind].via == {
            "kind": "grafana",
            "grafana": GRAFANA_URL,
            "datasource_uid": UIDS[kind],
            "datasource_type": kind,
        }
    assert snap.dataset.logs and snap.dataset.metrics and snap.dataset.spans
    assert VIEWER_TOKEN not in json.dumps([q.model_dump(mode="json") for q in snap.queries])
    # Grafana got every request with the token, below the configured datasources only; the backends never saw it.
    assert all(r.authorization == f"Bearer {VIEWER_TOKEN}" for r in grafana.requests)
    assert {r.path.split("/")[5] for r in grafana.requests if r.path.startswith("/api/datasources/proxy/")} == set(
        UIDS.values()
    )
    loki_seen = [r for r in grafana.telemetry.requests if r.host == "loki.test"]
    assert loki_seen and all(r.headers.get("x-scope-orgid") == "opspilot-demo" for r in loki_seen)
    assert all("authorization" not in r.headers for r in grafana.telemetry.requests)


async def test_the_clients_reach_nothing_but_their_allowlisted_paths(grafana: FakeGrafana) -> None:
    c = grafana.registry().get("loki")
    assert isinstance(c, GrafanaProxied)
    for path in ("/api/datasources/uid/opspilot-prometheus", "/api/admin/users", "/api/dashboards/db"):
        with pytest.raises(ConnectorError, match="not allowed"):
            await c.grafana.get_json(path)
    with pytest.raises(ConnectorError, match="not allowed"):
        await c.inner.http.get_json("/../../api/admin/users")  # type: ignore[attr-defined]
    assert grafana.requests == []


def test_grafana_settings_are_backend_only() -> None:
    for name in ("GRAFANA_URL", "GRAFANA_TOKEN", "GRAFANA_LOKI_UID"):
        assert is_backend_only(name)


def test_the_report_names_the_grafana_route() -> None:
    q = {
        "id": "loki/errors_warnings/payment-service",
        "connector": "loki",
        "connector_name": "Grafana Loki",
        "status": "ok",
        "returned": 3,
        "query": '{service_name="payment-service"}',
        "via": {
            "kind": "grafana",
            "grafana": GRAFANA_URL,
            "datasource_uid": "opspilot-loki",
            "datasource_type": "loki",
        },
    }
    inc = {"telemetry_queries": [q, {**q, "id": "tempo/error_spans/x", "connector": "tempo"}]}
    assert _via_note(inc) == (
        " Loki and Grafana Tempo were queried through Grafana's datasource proxy with a service-account token."
    )
    assert "| Grafana Loki through Grafana (datasource `opspilot-loki`) |" in "\n".join(_query_section(inc))
    assert _via_note({"telemetry_queries": [{**q, "via": None}]}) == ""
