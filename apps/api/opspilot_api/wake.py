"""Wake-up notifications for the background worker (v0.17 worker mode, D185).

``NOTIFY opspilot_worker`` carries a kind and at most an ID, never data. Sent inside a transaction it is delivered on
commit and dropped on rollback. The worker also polls, so a lost notification only adds latency.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CHANNEL = "opspilot_worker"
WAKE_WORK = "work"  # queued investigations, resume requests, checkpoint cleanup
WAKE_DECISION = "decision"  # an approval decision (or expiry) waits for delivery
WAKE_ALERTS = "alerts"  # alerts arrived through the webhook
CANCEL_PREFIX = "cancel:"  # cancel:<investigation id>


async def notify(s: AsyncSession, payload: str) -> None:
    await s.execute(text("SELECT pg_notify(:channel, :payload)"), {"channel": CHANNEL, "payload": payload})
