"""The background worker (v0.17, ``EXECUTION_MODE=worker``, D185): ``opspilot worker``.

It is the database's execution owner, exactly as the API is in API mode: the same runtime (owner lock, epoch fence,
MCP sessions, fenced checkpointer, runner), the same start-up reconciliation. Instead of answering HTTP it waits for
work: a ``NOTIFY opspilot_worker`` from the API or, at the latest, every ``WORKER_POLL_SECONDS``. Each pass:

1. stops runs that were cancelled (their row is terminal) — at once instead of at the next fenced write;
2. continues runs whose resume the API accepted (``resume_requested_at``);
3. dispatches queued investigations and reaps expired leases (``reconcile(expired_leases_only=True)``);
4. delivers pending approval decisions (``ops.workflow_commands``);
5. deletes checkpoint threads of deleted incidents (``ops.checkpoint_cleanup``);
6. processes pending alerts (v0.16 intake), when automatic intake is configured;

and every ``WORKER_MAINTENANCE_SECONDS`` it expires stale approval requests. Losing the owner lock stops it.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from sqlalchemy import select

from opspilot_api.runtime import AppRuntime, GatewayFactory
from opspilot_api.wake import CANCEL_PREFIX, CHANNEL
from opspilot_shared.config import Settings
from opspilot_shared.connectors.registry import ConnectorRegistry
from opspilot_shared.db.models import OpsInvestigation
from opspilot_shared.domain.investigation import InvestigationStatus
from opspilot_shared.errors import OwnershipError
from opspilot_shared.logging import get_logger

_log = get_logger(__name__)


class Worker:
    def __init__(self, rt: AppRuntime) -> None:
        self.rt = rt
        self.settings = rt.settings
        self._wake: asyncio.Queue[str] = asyncio.Queue(maxsize=1000)
        self._tasks: list[asyncio.Task[None]] = []
        self.passes = 0
        self.listening = False

    # -- lifecycle --------------------------------------------------------------------------------------------------
    @classmethod
    @asynccontextmanager
    async def open(
        cls,
        settings: Settings,
        *,
        chat: Any | None = None,
        gateways: GatewayFactory | None = None,
        embedder: Any | None = None,
        connectors: ConnectorRegistry | None = None,
        on_owner_lost: Callable[[str], Awaitable[None]] | None = None,
    ) -> AsyncIterator[Worker]:
        """Become the execution owner and run the work loop in the background until the context exits."""
        if settings.execution_mode != "worker":
            raise OwnershipError(
                "EXECUTION_MODE is 'api': the API process owns execution. Set EXECUTION_MODE=worker for both the API "
                "and the worker to run investigations in a separate worker process"
            )
        async with AppRuntime.open(
            settings,
            chat=chat,
            gateways=gateways,
            embedder=embedder,
            connectors=connectors,
            on_owner_lost=on_owner_lost,
            role="worker",
        ) as rt:
            worker = cls(rt)
            rt.alerts.ready = lambda: rt.ownership is not None and rt.ownership.lifecycle.ready
            reconciled = await rt.investigations.reconcile()  # what a previous owner left behind (audit H3)
            if reconciled:
                _log.warning("startup_reconciliation", **reconciled)
            worker._tasks = [
                asyncio.create_task(worker._listen(), name="worker-listen"),
                asyncio.create_task(worker._loop(), name="worker-loop"),
            ]
            assert rt.ownership is not None
            rt.ownership.lifecycle.on_change(worker._on_lifecycle)
            _log.info("worker_ready", owner=rt.ownership.label, poll_seconds=worker.settings.worker_poll_seconds)
            try:
                yield worker
            finally:
                await worker._stop()

    def _on_lifecycle(self, state: Any, _reason: str | None) -> None:
        if str(state) == "ownership_lost":  # synchronous with the loss: no further pass starts
            for t in self._tasks:
                t.cancel()

    async def _stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.rt.alerts.aclose()

    async def wait(self) -> None:
        """Until the loop ends (ownership lost or cancelled)."""
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # -- wake-ups ---------------------------------------------------------------------------------------------------
    async def _listen(self) -> None:
        """LISTEN on a dedicated connection; reconnect with back-off. Polling covers any gap."""
        delay = 1.0
        while True:
            try:
                async with await AsyncConnection.connect(
                    self.settings.libpq_dsn(), autocommit=True, application_name="opspilot-worker-listen"
                ) as conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    self.listening, delay = True, 1.0
                    async for n in conn.notifies():
                        with contextlib.suppress(asyncio.QueueFull):
                            self._wake.put_nowait(n.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.warning("worker_listen_failed", error=str(exc)[:300], retry_in=delay)
            self.listening = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    async def _next(self, wait_seconds: float) -> list[str]:
        """Wait up to ``wait_seconds`` for a wake-up, then drain everything already queued."""
        out: list[str] = []
        with contextlib.suppress(TimeoutError):
            out.append(await asyncio.wait_for(self._wake.get(), wait_seconds))
        while not self._wake.empty():
            out.append(self._wake.get_nowait())
        return out

    # -- the work loop ----------------------------------------------------------------------------------------------
    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_maintenance = loop.time()
        payloads: list[str] = []
        while True:
            if self.rt.ownership is None or not self.rt.ownership.lifecycle.ready:
                return
            maintenance = loop.time() >= next_maintenance
            if maintenance:
                next_maintenance = loop.time() + self.settings.worker_maintenance_seconds
            try:
                await self.run_pass(payloads, maintenance=maintenance)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("worker_pass_failed")
            payloads = await self._next(self.settings.worker_poll_seconds)

    async def run_pass(self, payloads: list[str] | None = None, *, maintenance: bool = False) -> None:
        rt = self.rt
        for p in payloads or ():
            if p.startswith(CANCEL_PREFIX):
                with contextlib.suppress(ValueError):
                    await rt.runner.cancel(uuid.UUID(p.removeprefix(CANCEL_PREFIX)))
        await self._stop_cancelled()
        await rt.investigations.take_resume_requests()
        await rt.investigations.reconcile(expired_leases_only=True)  # dispatch queued rows, reap dead owners' runs
        await rt.dispatcher.dispatch_due()
        await rt.uploads.run_checkpoint_cleanup()
        await rt.alerts.process()
        if maintenance and (n := await rt.approvals.expire_stale()):
            _log.warning("approval_requests_expired", count=n)
        self.passes += 1

    async def _stop_cancelled(self) -> None:
        """Cancel tasks whose investigation is already terminal (cancelled through the API)."""
        active = self.rt.runner.active_ids()
        if not active:
            return
        async with self.rt.infra.session_factory() as s:
            stmt = select(OpsInvestigation.id, OpsInvestigation.status).where(OpsInvestigation.id.in_(active))
            rows = (await s.execute(stmt)).all()
        for inv_id, status in rows:
            if InvestigationStatus(status).terminal and await self.rt.runner.cancel(inv_id):
                _log.info("worker_run_stopped", investigation_id=str(inv_id), status=status)


async def serve(settings: Settings, stop: asyncio.Event) -> int:
    """``opspilot worker``: run until ``stop`` is set (SIGTERM/SIGINT) or ownership is lost. Exit code 1 on loss."""
    lost: list[str] = []

    async def on_lost(reason: str) -> None:
        lost.append(reason)
        stop.set()

    async with Worker.open(settings, on_owner_lost=on_lost) as worker:
        done = asyncio.create_task(worker.wait())
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait({done, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
    if lost:
        _log.error("worker_exiting_after_owner_loss", reason=lost[0])
        return 1
    _log.info("worker_stopped")
    return 0
