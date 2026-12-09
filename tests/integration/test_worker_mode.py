"""v0.17 worker mode (D185): the API records work, a separate worker process executes it.

Both run here in one test process but are separate runtimes: the API holds no execution-owner lock and no MCP
sessions; the worker owns execution of ``opspilot_test`` exactly as a separate ``opspilot worker`` process would.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from opspilot_api.main import create_app
from opspilot_api.worker import Worker
from opspilot_shared.config import Settings
from opspilot_shared.db.models import OpsCheckpointCleanup, OpsInvestigation
from opspilot_shared.errors import OwnershipError
from tests.fakes.models import ScriptedChatModel
from tests.integration.helpers import inprocess_gateways, make_incident

pytestmark = pytest.mark.integration


@pytest.fixture
def wsettings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"execution_mode": "worker", "worker_poll_seconds": 0.3, "worker_maintenance_seconds": 1.0}
    )


@contextlib.asynccontextmanager
async def api(s: Settings, embedder: Any) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(s, chat=ScriptedChatModel(), embedder=embedder)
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
            headers={"Authorization": f"Bearer {s.operator_token.get_secret_value()}"},
        ) as c:
            yield c
    finally:
        stop.set()
        await task


@contextlib.asynccontextmanager
async def worker(s: Settings, sf: Any, embedder: Any) -> AsyncIterator[Worker]:
    """The worker's runtime (MCP sessions included) lives in one task, like the API lifespan."""
    ready: asyncio.Future[Worker] = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def host() -> None:
        try:
            async with Worker.open(
                s, chat=ScriptedChatModel(), gateways=inprocess_gateways(s, sf, embedder), embedder=embedder
            ) as w:
                ready.set_result(w)
                await stop.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise

    task = asyncio.create_task(host())
    try:
        yield await asyncio.wait_for(ready, 60)
    finally:
        stop.set()
        await asyncio.gather(task, return_exceptions=True)


async def poll(c: httpx.AsyncClient, inv: str, until: set[str], timeout: float = 60) -> dict[str, Any]:
    for _ in range(int(timeout / 0.2)):
        body = (await c.get(f"/api/v1/investigations/{inv}")).json()
        if body["status"] in until:
            return body  # type: ignore[no-any-return]
        await asyncio.sleep(0.2)
    raise AssertionError(f"timeout waiting for {until}")


async def test_queue_survives_without_worker_then_worker_runs_it_end_to_end(  # type: ignore[no-untyped-def]
    wsettings, session_factory, embedder, ingested
) -> None:
    async with api(wsettings, embedder) as c:
        deps = (await c.get("/health/dependencies")).json()
        assert deps["config"]["execution_mode"] == "worker"
        assert deps["checks"]["worker"]["ok"] is False and "opspilot worker" in deps["checks"]["worker"]["error"]
        assert "execution_owner" not in deps["checks"] and "mcp_read" not in deps["checks"]
        not_ready = await c.get("/health/ready")
        assert not_ready.status_code == 503 and not_ready.json()["checks"]["worker"] is False

        inc = (await c.post("/api/v1/incidents/simulate", json={"scenario": "INC-001"})).json()
        r = await c.post(f"/api/v1/incidents/{inc['id']}/investigations")
        assert r.status_code == 202
        inv = r.json()["investigation_id"]
        await asyncio.sleep(1.0)
        body = (await c.get(f"/api/v1/investigations/{inv}")).json()
        assert body["status"] == "queued" and body["executing_in_process"] is False  # nothing runs in the API
        async with session_factory() as s:
            row = await s.get(OpsInvestigation, uuid.UUID(inv))
        assert row is not None and row.run_owner is None and row.run_lease_until is None

        async with worker(wsettings, session_factory, embedder) as w:
            assert w.rt.ownership is not None and w.rt.ownership.label.startswith("opspilot-worker:")
            await poll(c, inv, {"awaiting_approval"})
            check = (await c.get("/health/dependencies")).json()["checks"]["worker"]
            assert check["ok"] is True and check["owner"].startswith("opspilot-worker:")
            # The worker no longer blocks readiness. (Other checks, such as Ollama in CI, may still fail.)
            ready = await c.get("/health/ready")
            assert ready.json()["checks"]["worker"] is True
            assert (ready.status_code == 200) == all(ready.json()["checks"].values())
            wf = (await c.get(f"/api/v1/investigations/{inv}/workflow")).json()  # read-only checkpointer in the API
            assert wf["next"] == ["await_approval"]

            [action] = [a for a in (await c.get("/api/v1/approvals")).json() if a["investigation_id"] == inv]
            ok = await c.post(
                f"/api/v1/approvals/{action['id']}/decision",
                json={"decision": "approve", "params_hash": action["params_hash"], "decided_by": "sre"},
            )
            assert ok.status_code == 200 and ok.json()["status"] == "approved"
            done = await poll(c, inv, {"completed", "failed"})
            assert done["status"] == "completed", done
            final = (await c.get(f"/api/v1/approvals/{action['id']}")).json()
            assert final["status"] == "succeeded" and final["authorization"]["decided_by"] == "sre"
            events = [e["event_type"] for e in (await c.get(f"/api/v1/investigations/{inv}/events")).json()]
            assert events[0] == "queued" and events[-1] == "run_completed"

            # Checkpoint deletion queued by the API (worker mode) is carried out by the worker.
            assert (await w.rt.graph.aget_state({"configurable": {"thread_id": inv}})).values
            async with session_factory() as s, s.begin():
                s.add(OpsCheckpointCleanup(thread_id=inv))
            for _ in range(50):
                async with session_factory() as s:
                    left = (await s.execute(select(func.count()).select_from(OpsCheckpointCleanup))).scalar_one()
                if not left:
                    break
                await asyncio.sleep(0.2)
            assert left == 0
            assert not (await w.rt.graph.aget_state({"configurable": {"thread_id": inv}})).values


async def test_cancel_reaches_the_worker_and_late_decision_is_refused(  # type: ignore[no-untyped-def]
    wsettings, session_factory, embedder, ingested
) -> None:
    async with api(wsettings, embedder) as c, worker(wsettings, session_factory, embedder):
        inc = (await c.post("/api/v1/incidents/simulate", json={"scenario": "INC-001"})).json()
        inv = (await c.post(f"/api/v1/incidents/{inc['id']}/investigations")).json()["investigation_id"]
        await poll(c, inv, {"awaiting_approval"})
        r = await c.post(f"/api/v1/investigations/{inv}/cancel", json={"actor": "sre"})
        assert r.status_code == 200 and r.json()["status"] == "cancelled"
        [a] = (await c.get(f"/api/v1/investigations/{inv}/actions")).json()
        assert a["status"] == "cancelled"
        late = await c.post(
            f"/api/v1/approvals/{a['id']}/decision",
            json={"decision": "approve", "params_hash": a["params_hash"], "decided_by": "sre"},
        )
        assert late.status_code == 409


async def test_resume_is_recorded_by_the_api_and_carried_out_by_the_worker(  # type: ignore[no-untyped-def]
    wsettings, session_factory, embedder, ingested
) -> None:
    inc_id, _ = await make_incident(session_factory)
    inv_id = uuid.uuid4()
    async with session_factory() as s, s.begin():  # a run that stopped before its first checkpoint
        s.add(OpsInvestigation(id=inv_id, incident_id=inc_id, status="interrupted", model="t"))
    async with api(wsettings, embedder) as c:
        r = await c.post(f"/api/v1/investigations/{inv_id}/resume")
        assert r.status_code == 202
        async with session_factory() as s:
            row = await s.get(OpsInvestigation, inv_id)
        assert row is not None and row.resume_requested_at is not None and row.status == "interrupted"
        async with worker(wsettings, session_factory, embedder):
            await poll(c, str(inv_id), {"awaiting_approval"})
        async with session_factory() as s:
            row = await s.get(OpsInvestigation, inv_id)
        assert row is not None and row.resume_requested_at is None


async def test_backlog_admission_is_counted_in_the_database(  # type: ignore[no-untyped-def]
    wsettings, session_factory, embedder, ingested
) -> None:
    async with session_factory() as s:
        already = (
            await s.execute(
                select(func.count()).select_from(OpsInvestigation).where(OpsInvestigation.status == "queued")
            )
        ).scalar_one()
    s1 = wsettings.model_copy(update={"max_pending_investigations": already + 1})
    async with api(s1, embedder) as c:  # no worker: rows stay queued
        a = (await c.post("/api/v1/incidents/simulate", json={"scenario": "INC-001"})).json()
        b = (await c.post("/api/v1/incidents/simulate", json={"scenario": "INC-001"})).json()
        assert (await c.post(f"/api/v1/incidents/{a['id']}/investigations")).status_code == 202
        refused = await c.post(f"/api/v1/incidents/{b['id']}/investigations")
        assert refused.status_code == 429 and "waiting for the worker" in refused.json()["error"]["message"]


async def test_worker_refuses_to_start_in_api_mode(settings, session_factory, embedder) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(OwnershipError, match="EXECUTION_MODE is 'api'"):
        async with Worker.open(settings.model_copy(update={"execution_mode": "api"}), embedder=embedder):
            pass
