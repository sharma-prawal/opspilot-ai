"""v0.14 HTTP contract for distributed traces: Tempo and Jaeger listed and tested without secrets, traces previewed
and frozen into a snapshot, investigated read-only from it, and reported with their coverage.

Real app, database and MCP servers; Tempo and Jaeger are the synthetic trace fixture on loopback. Contract testing
only: no tracing backend is contacted.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from opspilot_agents.prompts import PlanOutput, RcaOutput
from opspilot_api.main import create_app
from opspilot_shared.db.models import OpsUploadedDataset
from tests.fakes import traces as tf
from tests.fakes.models import ScriptedChatModel
from tests.integration.helpers import inprocess_gateways
from tests.integration.test_api import poll
from tests.unit.test_trace_investigation import trace_rca
from tests.unit.test_upload_investigation import plan

pytestmark = pytest.mark.integration
SOURCES = [
    {"connector": "tempo", "templates": ["error_spans", "slow_spans"]},
    {"connector": "jaeger", "templates": ["error_spans"]},
]
SECRETS = (tf.TEMPO_TOKEN, tf.JAEGER_TOKEN, "Bearer ")


def body(**over: Any) -> dict[str, Any]:
    return {
        "title": "Checkout payments failing",
        "description": "checkout-api error-rate alert (synthetic trace fixture).",
        "service": "checkout-api",
        "affected_services": ["payment-service"],
        "severity": "SEV2",
        "incident_time": tf.INCIDENT_TIME,
        "sources": SOURCES,
        **tf.WINDOW,
        **over,
    }


def preview(**over: Any) -> dict[str, Any]:
    b = body(**over)
    for k in ("title", "description", "severity"):
        b.pop(k)
    return b


def no_secrets(text: str) -> bool:
    return all(t not in text for t in SECRETS)


@pytest.fixture
def server() -> Iterator[tf.FixtureServer]:
    with tf.fixture_server() as s:
        yield s


@pytest.fixture
async def client(settings, session_factory, embedder, ingested, server) -> AsyncIterator[httpx.AsyncClient]:  # type: ignore[no-untyped-def]
    registry = tf.registry(server.url, tempo_bearer_token=tf.TEMPO_TOKEN, jaeger_bearer_token=tf.JAEGER_TOKEN)
    app = create_app(
        settings,
        chat=ScriptedChatModel({PlanOutput: plan, RcaOutput: trace_rca}),
        gateways=inprocess_gateways(settings, session_factory, embedder),
        embedder=embedder,
        connectors=registry,
    )
    started, stop = asyncio.Event(), asyncio.Event()

    async def host() -> None:
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(host())
    await asyncio.wait_for(started.wait(), 30)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {settings.operator_token.get_secret_value()}"},
            timeout=120,
        ) as c:
            yield c
    finally:
        stop.set()
        await task


async def test_trace_sources_are_listed_and_tested_without_secrets(
    client: httpx.AsyncClient, server: tf.FixtureServer
) -> None:
    r = await client.get("/api/v1/connectors")
    assert r.status_code == 200 and no_secrets(r.text)
    by_id = {c["id"]: c for c in r.json()["connectors"]}
    for cid in ("tempo", "jaeger"):
        c = by_id[cid]
        assert c["configured"] and c["signals"] == ["span"] and c["auth"] == "bearer token"
        assert {t["id"] for t in c["templates"]} == {"error_spans", "slow_spans", "service_traces"}
        assert c["slow_span_ms"] == 1000
        t = await client.post(f"/api/v1/connectors/{cid}/test")
        assert t.status_code == 200 and t.json()["status"] == "ok", t.text
        assert no_secrets(t.text)
        s = await client.post(f"/api/v1/connectors/{cid}/services", json=tf.WINDOW)
        assert s.status_code == 200 and s.json()["services"] == tf.SERVICES
    assert {c["method"] for c in server.calls()} == {"GET"}


async def test_preview_create_investigate_and_report_with_traces(
    client: httpx.AsyncClient,
    session_factory,  # type: ignore[no-untyped-def]
    server: tf.FixtureServer,
) -> None:
    p = await client.post("/api/v1/incidents/connected/preview", json=preview())
    assert p.status_code == 200, p.text
    view = p.json()
    assert view["usable"] and view["summary"]["records"]["span"] > 0 and no_secrets(p.text)
    assert view["collected"]["span"] == ["checkout-api", "payment-service"]
    q = {x["id"]: x for x in view["queries"]}
    tempo_q = q["tempo/error_spans/payment-service"]
    assert tempo_q["status"] == "ok" and tempo_q["traces"]["traces_read"] == 20
    assert tempo_q["traces"]["anchored_at"] == tf.INCIDENT_TIME  # the request's incident time reaches the connector
    assert tempo_q["query"] == '{ resource.service.name = "payment-service" && status = error }'
    assert q["jaeger/error_spans/checkout-api"]["status"] == "ok"
    assert view["samples"]["span"] and all(
        s["source"].split("/")[0] in ("tempo", "jaeger") for s in view["samples"]["span"]
    )

    r = await client.post("/api/v1/incidents/connected", json=body())
    assert r.status_code == 201, r.text
    inc = r.json()
    ds = (await client.get(f"/api/v1/incidents/{inc['id']}/dataset")).json()
    assert ds["summary"]["connectors"] == ["jaeger", "tempo"]
    async with session_factory() as s:  # the frozen snapshot holds no credential
        row = (
            await s.execute(select(OpsUploadedDataset).where(OpsUploadedDataset.incident_id == inc["id"]))
        ).scalar_one()
        assert no_secrets(str(row.records) + str(row.queries) + str(row.summary))

    calls = len(server.calls())
    inv = (await client.post(f"/api/v1/incidents/{inc['id']}/investigations")).json()["investigation_id"]
    done = await poll(client, inv, {"completed", "failed"})
    assert done["status"] == "completed", done
    assert len(server.calls()) == calls  # investigated from the frozen snapshot only
    assert (await client.get(f"/api/v1/investigations/{inv}/actions")).json() == []
    report = (await client.get(f"/api/v1/investigations/{inv}/report")).json()["markdown"]
    assert "snapshot of Grafana Tempo and Jaeger telemetry (trace spans)" in report
    assert "| Traces | read from " in report
    assert "matching trace(s) read" in report
    for path in ("tool-calls", "evidence", "events", "report"):
        assert no_secrets((await client.get(f"/api/v1/investigations/{inv}/{path}")).text), path
    assert {c["method"] for c in server.calls()} == {"GET"}


async def test_trace_templates_accept_ids_only(client: httpx.AsyncClient) -> None:
    for extra in ({"traceql": "{ true }"}, {"tempo_url": "https://tempo.evil.example"}):
        assert (await client.post("/api/v1/incidents/connected/preview", json=preview(**extra))).status_code == 422
    bad = preview(sources=[{"connector": "tempo", "templates": ["error_spans"], "query": "{ true }"}])
    assert (await client.post("/api/v1/incidents/connected/preview", json=bad)).status_code == 422
    r = await client.post(
        "/api/v1/incidents/connected/preview",
        json=preview(sources=[{"connector": "jaeger", "templates": ["delete_traces"]}]),
    )
    assert r.status_code == 422 and "unknown jaeger template" in r.json()["error"]["message"]
