"""v0.16 HTTP contract: the Alertmanager webhook, the alert inbox and automatic incidents.

Real app and database; Loki and Prometheus are the in-process fakes of ``tests.fakes.telemetry``. The webhook is
called the way Alertmanager calls it (payload version 4, its own bearer token).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select

from opspilot_agents.prompts import PlanOutput, RcaOutput
from opspilot_api.main import create_app
from opspilot_shared.db.models import OpsAlert, OpsAuditLog, OpsIncident
from tests.fakes.models import ScriptedChatModel
from tests.fakes.telemetry import INCIDENT_TIME, SECRET_TOKEN, FakeTelemetry
from tests.integration.helpers import inprocess_gateways
from tests.integration.test_api import poll
from tests.unit.test_connected_investigation import pool_rca
from tests.unit.test_upload_investigation import plan

pytestmark = pytest.mark.integration
HOOK = "/api/v1/alerts/alertmanager"
WEBHOOK_TOKEN = "am-webhook-" + "k" * 40  # test value only
ROUTING = """\
service_label: service
services: [checkout-api, inventory-service]
merge_minutes: 30
snapshot:
  before_minutes: 90
  after_minutes: 30
  sources:
    - {connector: loki, templates: [errors_warnings, lifecycle]}
    - {connector: prometheus, templates: [http_5xx_ratio, p95_latency_ms, db_pool_in_use, db_pool_max]}
"""


def fp() -> str:
    return uuid.uuid4().hex[:16]


def alert(fingerprint: str, **over: Any) -> dict[str, Any]:
    return {
        "status": "firing",
        "labels": {"alertname": "CheckoutErrors", "service": "checkout-api", "severity": "critical"},
        "annotations": {"summary": "5xx ratio above 5%", "description": "retry with password=hunter2 now"},
        "startsAt": INCIDENT_TIME,
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus:9090/graph?g0.expr=x",
        "fingerprint": fingerprint,
        **over,
    }


def note(*alerts: dict[str, Any], status: str = "firing") -> dict[str, Any]:
    return {
        "version": "4",
        "status": status,
        "receiver": "opspilot",
        "groupKey": '{}:{alertname="CheckoutErrors"}',
        "truncatedAlerts": 0,
        "groupLabels": {"alertname": "CheckoutErrors"},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": list(alerts),
    }


HOOK_AUTH = {"Authorization": f"Bearer {WEBHOOK_TOKEN}"}


@pytest.fixture
async def fake() -> FakeTelemetry:
    return FakeTelemetry(prom_token=SECRET_TOKEN)


@pytest.fixture
def start(settings, session_factory, embedder, ingested, fake, tmp_path: Path):  # type: ignore[no-untyped-def]
    """Start the app with alert settings; yields (client authenticated as operator, app)."""

    @contextlib.asynccontextmanager
    async def running(**over: Any) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
        async with session_factory() as s, s.begin():
            await s.execute(delete(OpsAlert))  # test database only (enforced in conftest)
        routing = tmp_path / "alerts.yaml"
        routing.write_text(ROUTING, encoding="utf-8")
        update = {
            "alerts_enabled": True,
            "alertmanager_webhook_token": WEBHOOK_TOKEN,
            "alert_sources_file": routing,
            "alert_intake_mode": "inbox",
            "alert_max_age_hours": 2160,  # the fake telemetry's incident is in November 2026
            **over,
        }
        from pydantic import SecretStr

        update["alertmanager_webhook_token"] = SecretStr(update["alertmanager_webhook_token"])
        s2 = settings.model_copy(update=update)
        registry = fake.registry(prometheus_url="https://prometheus.test", prometheus_bearer_token=SECRET_TOKEN)
        app = create_app(
            s2,
            chat=ScriptedChatModel({PlanOutput: plan, RcaOutput: pool_rca}),
            gateways=inprocess_gateways(s2, session_factory, embedder),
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
            ) as c:
                yield c, app
        finally:
            stop.set()
            await task
            async with session_factory() as s, s.begin():
                await s.execute(delete(OpsAlert))  # no later test (or E2E run) merges into these incidents

    return running


async def wait_state(c: httpx.AsyncClient, app: FastAPI, alert_id: str, until: set[str]) -> dict[str, Any]:
    for _ in range(150):
        await app.state.runtime.alerts.process()  # what the sweep does; serialised by the intake's lock
        rows = {a["id"]: a for a in (await c.get("/api/v1/alerts")).json()}
        if rows[alert_id]["state"] in until:
            return rows[alert_id]
        await asyncio.sleep(0.2)
    raise AssertionError(f"timeout waiting for {until}")


async def by_fingerprint(c: httpx.AsyncClient, fingerprint: str) -> dict[str, Any]:
    return next(a for a in (await c.get("/api/v1/alerts")).json() if a["fingerprint"] == fingerprint)


async def test_disabled_intake_has_no_webhook(start) -> None:  # type: ignore[no-untyped-def]
    async with start(alerts_enabled=False) as (c, _):
        r = await c.post(HOOK, json=note(alert(fp())), headers=HOOK_AUTH)
        assert r.status_code == 404
        st = (await c.get("/api/v1/alerts/status")).json()
        assert st["enabled"] is False and WEBHOOK_TOKEN not in json.dumps(st)


async def test_inbox_stores_alerts_without_creating_anything(start, session_factory) -> None:  # type: ignore[no-untyped-def]
    async with session_factory() as s:
        incidents_before = (await s.execute(select(func.count()).select_from(OpsIncident))).scalar_one()
    async with start() as (c, _):
        first, other = fp(), fp()
        body = note(
            alert(first),
            alert(other, labels={"alertname": "DiskFull", "service": "billing", "severity": "warning"}),
            alert(fp(), startsAt="2026-01-01T00:00:00Z"),  # older than ALERT_MAX_AGE_HOURS: a replay
            alert(fp(), startsAt="2027-06-01T00:00:00Z"),
            alert("not-a-fingerprint"),
        )
        for auth in ({}, {"Authorization": c.headers["Authorization"]}, {"Authorization": "Bearer nope"}):
            r = await c.post(HOOK, json=body, headers={"Authorization": "", **auth})
            assert r.status_code == 401, auth  # the operator token is not the webhook token
        r = await c.post(HOOK, json=body, headers=HOOK_AUTH)
        assert r.status_code == 200, r.text
        assert r.json() == {
            "received": 5, "new": 2, "repeated": 0, "resolved": 0, "too_old": 1, "in_future": 1, "invalid": 1
        }  # fmt: skip
        again = await c.post(HOOK, json=note(alert(first)), headers=HOOK_AUTH)
        assert again.json()["repeated"] == 1 and again.json()["new"] == 0

        listed = await c.get("/api/v1/alerts")
        assert listed.status_code == 200 and len(listed.json()) == 2
        a = await by_fingerprint(c, first)
        assert a["state"] == "inbox" and a["service"] == "checkout-api" and a["severity"] == "SEV1"
        assert a["notifications"] == 2 and a["ends_at"] is None and a["incident_id"] is None
        assert "hunter2" not in listed.text  # credential-looking text is removed before it is stored
        unmapped = await by_fingerprint(c, other)
        assert unmapped["state"] == "unmapped" and unmapped["service"] is None and unmapped["severity"] == "SEV3"
        assert [x["fingerprint"] for x in (await c.get("/api/v1/alerts?state=unmapped")).json()] == [other]

        resolved = await c.post(
            HOOK, json=note(alert(first, status="resolved", endsAt="2026-11-12T09:40:00Z"), status="resolved"),
            headers=HOOK_AUTH,
        )  # fmt: skip
        assert resolved.json()["resolved"] == 1
        a = await by_fingerprint(c, first)
        assert a["status"] == "resolved" and a["resolved_at"].startswith("2026-11-12T09:40")

        st = await c.get("/api/v1/alerts/status")
        assert st.json()["token_configured"] and st.json()["mode"] == "inbox" and st.json()["problems"] == []
        assert st.json()["routing"]["services"] == ["checkout-api", "inventory-service"]
        for r in (st, listed, again, resolved):
            assert WEBHOOK_TOKEN not in r.text

        assert (await c.post(f"/api/v1/alerts/{a['id']}/dismiss", headers={"Authorization": ""})).status_code == 401
        d = await c.post(f"/api/v1/alerts/{a['id']}/dismiss")
        assert d.status_code == 200 and d.json()["state"] == "dismissed"
        assert (await c.post(f"/api/v1/alerts/{uuid.uuid4()}/dismiss")).status_code == 404
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(OpsIncident))).scalar_one() == incidents_before
        audit = (await s.execute(select(OpsAuditLog).where(OpsAuditLog.entity_id == a["id"]))).scalar_one()
        assert audit.action == "alert.dismissed"


async def test_malformed_large_and_flooding_notifications_are_refused(start) -> None:  # type: ignore[no-untyped-def]
    async with start(alert_rate_limit_per_minute=3) as (c, _):
        old = note(alert(fp()))
        old["version"] = "3"
        r = await c.post(HOOK, json=old, headers=HOOK_AUTH)
        assert r.status_code == 422 and "version" in r.json()["error"]["message"]
        r = await c.post(HOOK, content=b"not json", headers={**HOOK_AUTH, "Content-Type": "application/json"})
        assert r.status_code == 422
        big = note(alert(fp(), annotations={"description": "x" * 300_000}))
        r = await c.post(HOOK, json=big, headers=HOOK_AUTH)
        assert r.status_code == 413
        assert (await c.post(HOOK, json=note(alert(fp())), headers=HOOK_AUTH)).status_code == 200
        r = await c.post(HOOK, json=note(alert(fp())), headers=HOOK_AUTH)
        assert r.status_code == 429  # 3 per minute: the two 422s count, the 413 never reached the limiter
        assert (await c.post(HOOK, json=note(alert(fp())), headers={"Authorization": "Bearer x"})).status_code == 401


async def test_snapshot_mode_opens_one_incident_per_service_and_records_resolution(  # type: ignore[no-untyped-def]
    start, session_factory, fake: FakeTelemetry
) -> None:
    async with start(alert_intake_mode="snapshot") as (c, app):
        first, second, quiet = fp(), fp(), fp()
        r = await c.post(HOOK, json=note(alert(first)), headers=HOOK_AUTH)
        assert r.json()["new"] == 1
        a = await wait_state(c, app, (await by_fingerprint(c, first))["id"], {"incident", "failed"})
        assert a["state"] == "incident" and a["problem"] is None, a
        inc = (await c.get(f"/api/v1/incidents/{a['incident_id']}")).json()
        assert inc["evidence_source"] == "connector" and inc["severity"] == "SEV1"
        assert inc["title"] == "CheckoutErrors: 5xx ratio above 5%" and "not verified" in inc["description"]
        assert "hunter2" not in json.dumps(inc)
        ds = (await c.get(f"/api/v1/incidents/{inc['id']}/dataset")).json()
        assert ds["summary"]["window"]["start"].startswith("2026-11-12T07:46")  # startsAt - 90 min
        assert {q["connector"] for q in ds["queries"]} == {"loki", "prometheus"}
        assert {r.method for r in fake.requests} == {"GET"}

        later = alert(second, labels={"alertname": "CheckoutLatency", "service": "checkout-api"},
                      startsAt="2026-11-12T09:25:00Z")  # fmt: skip
        await c.post(HOOK, json=note(later), headers=HOOK_AUTH)
        b = await wait_state(c, app, (await by_fingerprint(c, second))["id"], {"incident", "failed"})
        assert b["incident_id"] == inc["id"]  # same service within merge_minutes: one incident
        linked = (await c.get(f"/api/v1/alerts?incident_id={inc['id']}")).json()
        assert {x["fingerprint"] for x in linked} == {first, second}

        no_data = alert(quiet, labels={"alertname": "StockLow", "service": "inventory-service"})
        await c.post(HOOK, json=note(no_data), headers=HOOK_AUTH)
        q = await wait_state(c, app, (await by_fingerprint(c, quiet))["id"], {"incident", "failed"})
        assert q["state"] == "failed" and "no usable records" in q["problem"] and q["incident_id"] is None

        done = note(alert(first, status="resolved", endsAt="2026-11-12T09:40:00Z"), status="resolved")
        assert (await c.post(HOOK, json=done, headers=HOOK_AUTH)).json()["resolved"] == 1
        assert (await c.get(f"/api/v1/incidents/{inc['id']}")).json()["status"] == "open"  # never auto-resolved
    async with session_factory() as s:
        audit = (
            await s.execute(
                select(OpsAuditLog).where(OpsAuditLog.entity_id == inc["id"], OpsAuditLog.action == "alert.resolved")
            )
        ).scalar_one()
        assert audit.actor == "alertmanager" and "not verified" in audit.details["note"]


async def test_investigate_mode_starts_a_read_only_investigation(start) -> None:  # type: ignore[no-untyped-def]
    async with start(alert_intake_mode="investigate") as (c, app):
        first = fp()
        await c.post(HOOK, json=note(alert(first)), headers=HOOK_AUTH)
        a = await wait_state(c, app, (await by_fingerprint(c, first))["id"], {"investigating", "failed", "incident"})
        assert a["state"] == "investigating" and a["investigation_id"], a
        done = await poll(c, a["investigation_id"], {"completed", "failed"})
        assert done["status"] == "completed", done
        assert done["result"]["outcome"]["read_only"] is True
        assert (await c.get(f"/api/v1/investigations/{a['investigation_id']}/actions")).json() == []


async def test_a_person_opens_an_incident_from_an_inbox_alert(start, session_factory) -> None:  # type: ignore[no-untyped-def]
    async with start() as (c, _):
        first = fp()
        await c.post(HOOK, json=note(alert(first)), headers=HOOK_AUTH)
        a = await by_fingerprint(c, first)
        one = await c.get(f"/api/v1/alerts/{a['id']}")
        assert one.status_code == 200 and one.json()["fingerprint"] == first
        assert (await c.get(f"/api/v1/alerts/{uuid.uuid4()}")).status_code == 404
        req = {
            "title": "CheckoutErrors: 5xx ratio above 5%",
            "service": "checkout-api",
            "severity": "SEV1",
            "incident_time": INCIDENT_TIME,
            "start": "2026-11-12T07:46:00Z",
            "end": "2026-11-12T09:45:00Z",
            "sources": [{"connector": "loki", "templates": ["errors_warnings"]}],
            "alert_id": a["id"],
        }
        r = await c.post("/api/v1/incidents/connected", json=req)
        assert r.status_code == 201, r.text
        linked = (await c.get(f"/api/v1/alerts/{a['id']}")).json()
        assert linked["state"] == "incident" and linked["incident_id"] == r.json()["id"]
        again = await c.post("/api/v1/incidents/connected", json=req)
        assert again.status_code == 409 and "already belongs" in again.json()["error"]["message"]
        missing = await c.post("/api/v1/incidents/connected", json={**req, "alert_id": str(uuid.uuid4())})
        assert missing.status_code == 404
    async with session_factory() as s:
        audit = (
            await s.execute(
                select(OpsAuditLog).where(OpsAuditLog.entity_id == r.json()["id"], OpsAuditLog.action == "alert.opened")
            )
        ).scalar_one()
        assert audit.details["alert_id"] == a["id"]
