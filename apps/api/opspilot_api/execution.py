"""Worker mode (v0.17, ``EXECUTION_MODE=worker``): the API records work, a separate worker executes it.

The database already is the queue (D185):

- a new investigation is a ``queued`` row without an execution lease; the worker dispatches it (``reconcile``);
- an approval decision is a ``ops.workflow_commands`` row (the outbox from audit H3); the worker delivers it;
- an operator resume sets ``ops.investigations.resume_requested_at``; the worker continues the run;
- a cancellation is the same locked status transition as in API mode; the worker stops the task at once when it is
  woken, and in any case at the run's next fenced write (``TerminalStateError``);
- checkpoint threads of deleted incidents go to ``ops.checkpoint_cleanup``; only the execution owner may delete them.

``NOTIFY opspilot_worker`` wakes the worker right after a commit; it also polls every ``WORKER_POLL_SECONDS``, so a
missed notification only adds latency. Notifications carry a kind and at most an ID, never data.

In worker mode the API process holds no execution-owner lock, no MCP sessions and no write-capable checkpointer:
``RemoteRunner`` and ``RemoteDispatcher`` stand in for the in-process runner and dispatcher and refuse to execute.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from opspilot_agents.ports import ToolResult
from opspilot_api.services.commands import CommandDispatcher
from opspilot_api.services.investigations import InvestigationRunner, Reservation
from opspilot_api.wake import CANCEL_PREFIX, WAKE_DECISION, notify
from opspilot_shared.config import Settings
from opspilot_shared.db.models import OpsInvestigation
from opspilot_shared.errors import CapacityError, OwnershipError
from opspilot_shared.logging import get_logger

_log = get_logger(__name__)

IN_WORKER = "execution runs in the worker process (EXECUTION_MODE=worker)"


class RemoteRunner(InvestigationRunner):
    """The API's stand-in for the runner in worker mode: nothing executes in this process.

    Lease queries (``owned_elsewhere``) are inherited unchanged: any unexpired lease belongs to the worker. Every
    method that would run a graph segment refuses with ``OwnershipError``."""

    remote = True

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        super().__init__(
            session_factory,
            None,
            settings.max_concurrent_investigations,
            lease_seconds=settings.run_lease_seconds,
            max_pending=settings.max_pending_investigations,
            owner=f"api-client:{uuid.uuid4().hex[:8]}",  # never written: this process takes no leases
        )
        self._backlog = settings.max_pending_investigations
        self._wakes: set[asyncio.Task[None]] = set()

    def refusal(self) -> str | None:
        return IN_WORKER

    def is_active(self, investigation_id: uuid.UUID) -> bool:
        return False

    def reserve(self) -> Reservation:
        raise OwnershipError(IN_WORKER)

    def submit(self, investigation_id: uuid.UUID, graph_input: Any, **_: Any) -> None:
        raise OwnershipError(IN_WORKER)

    async def claim(self, investigation_id: uuid.UUID) -> bool:
        raise OwnershipError(IN_WORKER)

    async def release(self, investigation_id: uuid.UUID) -> None:
        return None  # this process never holds a lease

    async def check_backlog(self, s: AsyncSession) -> None:
        """Admission in worker mode: refuse a start while ``MAX_PENDING_INVESTIGATIONS`` rows are still queued.
        Counted in the database, so it holds across API restarts (soft under concurrent starts)."""
        stmt = select(func.count()).select_from(OpsInvestigation).where(OpsInvestigation.status == "queued")
        queued = (await s.execute(stmt)).scalar_one()
        if queued >= self._backlog:
            raise CapacityError(f"{queued} investigation(s) are waiting for the worker; retry shortly")

    async def cancel(self, investigation_id: uuid.UUID) -> bool:
        await self.signal(f"{CANCEL_PREFIX}{investigation_id}")
        return False

    async def signal(self, payload: str) -> None:
        try:
            async with self._sf() as s, s.begin():
                await notify(s, payload)
        except Exception as exc:  # the worker polls; a lost wake-up only adds latency
            _log.warning("worker_wake_failed", payload=payload.split(":")[0], error=str(exc))

    def wake(self, payload: str) -> None:
        """Fire-and-forget ``signal`` from synchronous code."""
        task = asyncio.get_running_loop().create_task(self.signal(payload), name="worker-wake")
        self._wakes.add(task)
        task.add_done_callback(self._wakes.discard)

    async def aclose(self) -> None:
        for t in list(self._wakes):
            t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*self._wakes, return_exceptions=True)


class RemoteDispatcher(CommandDispatcher):
    """Decisions are durable commands; in worker mode the API only wakes the worker, which delivers them."""

    async def deliver(self, command_id: uuid.UUID) -> str:
        runner = self._runner
        if isinstance(runner, RemoteRunner):
            await runner.signal(WAKE_DECISION)
        return "queued_for_worker"

    async def dispatch_due(self) -> dict[str, int]:
        return {}


class WorkerHostedTools:
    """Placeholder for the MCP gateways in the API process: the MCP servers run under the worker."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.connected = False

    @property
    def server_name(self) -> str:
        return self._name

    def available_tools(self) -> frozenset[str]:
        return frozenset()

    async def call(self, tool: str, arguments: dict[str, Any], *, agent: str) -> ToolResult:
        raise OwnershipError(IN_WORKER)
