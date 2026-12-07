"""v0.13 HTTP contract for change history: GitHub and Argo CD listed and tested without secrets, change records
previewed and frozen next to CloudWatch telemetry, investigated read-only from the snapshot, and rejected on their own.

Real app, database and MCP servers; GitHub and Argo CD are the synthetic protocol fixture on loopback, CloudWatch is
its synthetic fixture. Contract testing only: no GitHub, Argo CD or AWS endpoint is contacted.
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
from opspilot_shared.connectors.registry import ConnectorRegistry
from opspilot_shared.db.models import OpsUploadedDataset
from tests.fakes import changes as ch
from tests.fakes import cloudwatch as cwf
from tests.fakes.models import ScriptedChatModel
from tests.integration.helpers import inprocess_gateways
from tests.integration.test_api import poll
from tests.unit.test_change_investigation import release_rca
from tests.unit.test_upload_investigation import plan

pytestmark = pytest.mark.integration
SOURCES = [
    {"connector": "cloudwatch", "templates": ["cw_errors", "cw_lifecycle", "alb_target_5xx", "custom_metrics"]},
    {"connector": "github", "templates": ["gh_deployments", "gh_workflow_runs"]},
    {"connector": "argocd", "templates": ["argocd_history"]},
]


def body(**over: Any) -> dict[str, Any]:
    return {
        "title": "Checkout failing: inventory timeouts",
        "description": "api-gateway 5xx alarm (synthetic CloudWatch and change-history fixtures).",
        "service": "inventory-service",
        "affected_services": ["checkout-service", "api-gateway"],
        "severity": "SEV2",
        "incident_time": cwf.INCIDENT_TIME,
        "sources": SOURCES,
        **cwf.WINDOW,
        **over,
    }


def preview(**over: Any) -> dict[str, Any]:
    b = body(**over)
    for k in ("title", "description", "severity"):
        b.pop(k)
    return b


def no_secrets(text: str) -> bool:
    return all(t not in text for t in (ch.GITHUB_TOKEN, ch.CLASSIC_TOKEN, ch.ARGOCD_TOKEN, "Bearer "))


@pytest.fixture
def servers() -> Iterator[tuple[cwf.FixtureServer, ch.FixtureServer]]:
    with cwf.fixture_server() as aws, ch.fixture_server() as changes:
        yield aws, changes


@pytest.fixture
async def client(settings, session_factory, embedder, ingested, servers) -> AsyncIterator[httpx.AsyncClient]:  # type: ignore[no-untyped-def]
    aws, changes = servers
    cfg = cwf.settings(
        aws.url,
        github_changes_enabled=True,
        github_changes_api_url=changes.url,
        github_changes_token=ch.GITHUB_TOKEN,
        argocd_url=changes.url,
        argocd_token=ch.ARGOCD_TOKEN,
        change_sources_file=ch.STORY,
    )
    registry = cwf.pin_clock(ConnectorRegistry.from_settings(cfg))
    app = create_app(
        settings,
        chat=ScriptedChatModel({PlanOutput: plan, RcaOutput: release_rca}),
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


async def test_change_sources_are_listed_and_tested_without_secrets(
    client: httpx.AsyncClient, servers: tuple[cwf.FixtureServer, ch.FixtureServer]
) -> None:
    _, changes = servers
    r = await client.get("/api/v1/connectors")
    assert r.status_code == 200 and no_secrets(r.text)
    by_id = {c["id"]: c for c in r.json()["connectors"]}
    gh, argo = by_id["github"], by_id["argocd"]
    assert gh["configured"] and gh["signals"] == ["event"]
    assert gh["repositories"] == [
        "acme-shop/checkout-service",
        "acme-shop/inventory-service",
        "acme-shop/pricing-service",
    ]
    assert gh["token_kind"] == "fine-grained" and gh["lookback_hours"] == 24
    assert argo["configured"] and argo["applications"] == ["shop-api-gateway-prod"]
    assert {t["id"] for t in gh["templates"]} == {"gh_deployments", "gh_workflow_runs"}

    for cid in ("github", "argocd"):
        t = await client.post(f"/api/v1/connectors/{cid}/test")
        assert t.status_code == 200 and t.json()["status"] == "ok", t.text
        assert no_secrets(t.text)
    s = await client.post("/api/v1/connectors/github/services", json=cwf.WINDOW)
    assert s.status_code == 200
    assert s.json()["services"] == ["checkout-service", "inventory-service", "pricing-service"]
    assert {c["method"] for c in changes.calls()} == {"GET"}


async def test_preview_create_investigate_and_report_with_change_history(
    client: httpx.AsyncClient,
    session_factory,  # type: ignore[no-untyped-def]
    servers: tuple[cwf.FixtureServer, ch.FixtureServer],
) -> None:
    aws, changes = servers
    p = await client.post("/api/v1/incidents/connected/preview", json=preview())
    assert p.status_code == 200, p.text
    view = p.json()
    assert view["usable"] and view["summary"]["records"]["event"] > 0 and no_secrets(p.text)
    assert view["collected"]["event"] == ["api-gateway", "checkout-service", "inventory-service"]
    assert "deployment" in view["summary"]["event_types"]
    q = {x["id"]: x for x in view["queries"]}
    assert q["github/gh_deployments/inventory-service"]["changes"]["repository"] == "acme-shop/inventory-service"
    assert q["github/gh_deployments/api-gateway"]["changes"]["not_queried"]  # mapped to Argo CD only: never sent
    assert q["argocd/argocd_history/api-gateway"]["status"] == "ok"
    assert q["github/gh_deployments/checkout-service"]["status"] == "empty"  # nothing in its look-back
    assert any("not queried (no mapping in CHANGE_SOURCES_FILE)" in w for w in view["warnings"])
    kinds = {e["type_original"] for e in view["samples"]["event"]}
    assert kinds <= {"github_deployment", "github_workflow_run", "argocd_sync", "argocd_operation"}

    r = await client.post("/api/v1/incidents/connected", json=body())
    assert r.status_code == 201, r.text
    inc = r.json()
    ds = (await client.get(f"/api/v1/incidents/{inc['id']}/dataset")).json()
    assert ds["summary"]["connectors"] == ["argocd", "cloudwatch", "github"]
    async with session_factory() as s:  # the frozen snapshot holds no credential
        row = (
            await s.execute(select(OpsUploadedDataset).where(OpsUploadedDataset.incident_id == inc["id"]))
        ).scalar_one()
        assert no_secrets(str(row.records) + str(row.queries) + str(row.summary))

    calls = (len(aws.state()["calls"]), len(changes.calls()))
    inv = (await client.post(f"/api/v1/incidents/{inc['id']}/investigations")).json()["investigation_id"]
    done = await poll(client, inv, {"completed", "failed"})
    assert done["status"] == "completed", done
    assert (len(aws.state()["calls"]), len(changes.calls())) == calls  # investigated from the frozen snapshot only
    assert (await client.get(f"/api/v1/investigations/{inv}/actions")).json() == []
    evidence = (await client.get(f"/api/v1/investigations/{inv}/evidence")).json()
    release = [e for e in evidence if e["kind"] == "deployment" and e["data"].get("version") == "v3.8.0"]
    assert release and release[0]["service"] == "inventory-service"
    report = (await client.get(f"/api/v1/investigations/{inv}/report")).json()["markdown"]
    assert "| Change history | collected from GitHub and Argo CD" in report
    assert "(change history, acme-shop/inventory-service, production, look-back 24 h)" in report
    for path in ("tool-calls", "evidence", "events", "report"):
        assert no_secrets((await client.get(f"/api/v1/investigations/{inv}/{path}")).text), path
    assert {c["method"] for c in changes.calls()} == {"GET"}


async def test_change_history_alone_is_previewed_but_cannot_open_an_incident(client: httpx.AsyncClient) -> None:
    only = [s for s in SOURCES if s["connector"] != "cloudwatch"]
    p = await client.post("/api/v1/incidents/connected/preview", json=preview(sources=only))
    assert p.status_code == 200, p.text
    assert not p.json()["usable"] and p.json()["summary"]["records"]["event"] > 0
    r = await client.post("/api/v1/incidents/connected", json=body(sources=only))
    assert r.status_code == 422 and "change history alone cannot describe" in r.json()["error"]["message"]


async def test_change_templates_accept_ids_only(client: httpx.AsyncClient) -> None:
    for extra in ({"repository": "acme-shop/other"}, {"api_url": "https://github.evil.example"}):
        assert (await client.post("/api/v1/incidents/connected/preview", json=preview(**extra))).status_code == 422
    bad = preview(sources=[{"connector": "github", "templates": ["gh_deployments"], "path": "/user"}])
    assert (await client.post("/api/v1/incidents/connected/preview", json=bad)).status_code == 422
    r = await client.post(
        "/api/v1/incidents/connected/preview",
        json=preview(sources=[{"connector": "github", "templates": ["create_deployment"]}]),
    )
    assert r.status_code == 422 and "unknown github template" in r.json()["error"]["message"]
