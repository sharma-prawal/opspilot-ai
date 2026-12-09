"""Alert intake (v0.16): the Alertmanager webhook, the alert inbox and automatic incidents.

Receiving is cheap and bounded: the webhook authenticates with its own bearer token, checks size, rate and age,
stores each alert once per (source, fingerprint, start time) and returns. Everything that contacts a telemetry
backend or the model happens afterwards, in :meth:`AlertIntake.process`, driven by the webhook and by the API's
maintenance sweep:

- ``inbox`` mode stores alerts only; a person opens the incident form pre-filled from an alert.
- ``snapshot`` mode also collects a read-only connected-telemetry incident for a mapped, firing alert, with the
  sources and window of ``ALERT_SOURCES_FILE``. Alerts of one service close together share an incident.
- ``investigate`` mode also starts the read-only investigation through the normal admission queue; when it is full
  the alert waits and is retried.

An alert never chooses a query, URL or connector: the routing file does. A *resolved* notification is recorded on the
alert (and audited on its incident); it is never reported as verified recovery.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from opspilot_api import repositories as repo
from opspilot_api.schemas import ConnectedIncidentRequest, ConnectorSourceIn
from opspilot_api.services.connected import ConnectedService
from opspilot_api.services.investigations import InvestigationService
from opspilot_shared.alerts import (
    MAX_BODY_BYTES,
    AlertmanagerPayload,
    NormalizedAlert,
    load_routing,
    normalize,
    snapshot_window,
)
from opspilot_shared.config import Settings
from opspilot_shared.db.models import OpsAlert, OpsIncident
from opspilot_shared.domain.common import utcnow
from opspilot_shared.errors import (
    AuthorizationError,
    CapacityError,
    ConflictError,
    NotFoundError,
    OpsPilotError,
    ValidationFailure,
)
from opspilot_shared.logging import get_logger

_log = get_logger(__name__)
SOURCE = "alertmanager"
MIN_TOKEN = 32
STALE_CLAIM = timedelta(minutes=10)
PER_PASS = 5  # alerts processed per pass: each may take a snapshot
AUTOMATIC_STATES = ("pending", "processing", "waiting")


class IntakeDisabled(NotFoundError):
    """Alert intake is off: the webhook does not exist."""


class AlertIntake:
    def __init__(
        self,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        connected: ConnectedService,
        investigations: InvestigationService,
    ) -> None:
        self.settings = settings
        self._sf = session_factory
        self.connected = connected
        self.investigations = investigations
        self.routing, routing_problem = load_routing(settings.alert_sources_file)
        self.problems: list[str] = [routing_problem] if routing_problem else []
        token = settings.alertmanager_webhook_token.get_secret_value()
        self._token = token if len(token) >= MIN_TOKEN else ""
        if settings.alerts_enabled and not self._token:
            self.problems.append(
                f"ALERTMANAGER_WEBHOOK_TOKEN must be set to at least {MIN_TOKEN} characters; the webhook refuses every "
                "request until it is"
            )
        if self._token and self._token == settings.operator_token.get_secret_value():
            self._token = ""
            self.problems.append("ALERTMANAGER_WEBHOOK_TOKEN must differ from OPERATOR_TOKEN")
        if settings.alert_intake_mode != "inbox" and self.routing.snapshot is None:
            self.problems.append(
                f"ALERT_INTAKE_MODE={settings.alert_intake_mode} needs a snapshot section in ALERT_SOURCES_FILE; "
                "alerts stay in the inbox until it has one"
            )
        self._hits: deque[float] = deque()
        self._lock = asyncio.Lock()
        self._kick: asyncio.Task[Any] | None = None
        self.ready: Callable[[], bool] = lambda: True  # set by the app: work only while this process owns execution
        # v0.17 worker mode: the API stores alerts and wakes the worker, which processes them.
        self.wake: Callable[[], None] | None = None

    # -- status ---------------------------------------------------------------------------------------------------
    @property
    def automatic(self) -> bool:
        return self.settings.alert_intake_mode != "inbox" and self.routing.snapshot is not None

    def status(self) -> dict[str, Any]:
        """What the intake does, without any secret."""
        configured = set(self.connected.registry.configured)
        snap = self.routing.snapshot
        sources = [
            {"connector": s.connector, "templates": s.templates, "configured": s.connector in configured}
            for s in (snap.sources if snap else [])
        ]
        problems = list(self.problems)
        if snap and not any(s["configured"] for s in sources):
            problems.append("none of the snapshot sources in ALERT_SOURCES_FILE is a configured connector")
        return {
            "enabled": self.settings.alerts_enabled,
            "token_configured": bool(self._token),
            "mode": self.settings.alert_intake_mode,
            "webhook_path": "/api/v1/alerts/alertmanager",
            "max_age_hours": self.settings.alert_max_age_hours,
            "rate_limit_per_minute": self.settings.alert_rate_limit_per_minute,
            "routing": {
                "file": self.settings.alert_sources_file.name if self.settings.alert_sources_file else None,
                "service_label": self.routing.service_label,
                "services": self.routing.services,
                "rules": len(self.routing.rules),
                "merge_minutes": self.routing.merge_minutes,
                "snapshot": (
                    {"before_minutes": snap.before_minutes, "after_minutes": snap.after_minutes, "sources": sources}
                    if snap
                    else None
                ),
            },
            "problems": problems,
        }

    # -- webhook --------------------------------------------------------------------------------------------------
    def authenticate(self, authorization: str | None) -> None:
        if not self.settings.alerts_enabled:
            raise IntakeDisabled("alert intake is not enabled")
        supplied = (authorization or "").removeprefix("Bearer ").strip()
        if not self._token or not hmac.compare_digest(supplied.encode(), self._token.encode()):
            raise AuthorizationError("missing or invalid alert webhook token")

    def _rate(self) -> None:
        now = time.monotonic()
        while self._hits and now - self._hits[0] > 60:
            self._hits.popleft()
        if len(self._hits) >= self.settings.alert_rate_limit_per_minute:
            raise CapacityError("too many alert notifications; retry later")
        self._hits.append(now)

    async def receive(self, body: bytes, authorization: str | None) -> dict[str, Any]:
        """Store the alerts of one Alertmanager notification. Never contacts a backend or the model."""
        self.authenticate(authorization)
        if len(body) > MAX_BODY_BYTES:
            raise ValidationFailure(f"the notification is larger than {MAX_BODY_BYTES // 1024} KiB")
        self._rate()
        try:
            payload = AlertmanagerPayload.model_validate_json(body)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "body"
            raise ValidationFailure(f"not an Alertmanager v4 notification ({where}: {first['msg'][:120]})") from None
        now = utcnow()
        oldest = now - timedelta(hours=self.settings.alert_max_age_hours)
        counts = {"new": 0, "repeated": 0, "resolved": 0, "too_old": 0, "in_future": 0, "invalid": 0}
        async with self._sf() as s, s.begin():
            for raw in payload.alerts:
                try:
                    a = normalize(raw)
                except ValueError:
                    counts["invalid"] += 1
                    continue
                if a.starts_at < oldest:
                    counts["too_old"] += 1  # a replay or backfill: never creates anything
                    continue
                if a.starts_at > now + timedelta(minutes=5):
                    counts["in_future"] += 1
                    continue
                counts[await self._store(s, a)] += 1
        _log.info("alerts_received", truncated=payload.truncatedAlerts, **counts)
        if counts["new"] and self.automatic:
            self.kick()
        return {"received": len(payload.alerts), **counts}

    async def _store(self, s: AsyncSession, a: NormalizedAlert) -> str:
        now = utcnow()
        service = self.routing.service_for(a.labels)
        if service is None:
            state = "unmapped"
        elif a.status == "firing" and self.automatic:
            state = "pending"
        else:
            state = "inbox"
        inserted = await s.execute(
            pg_insert(OpsAlert)
            .values(
                id=uuid.uuid4(),
                source=SOURCE,
                fingerprint=a.fingerprint,
                starts_at=a.starts_at,
                ends_at=a.ends_at,
                status=a.status,
                alertname=a.alertname,
                severity=a.severity.value,
                severity_label=a.severity_label,
                service=service,
                labels=a.labels,
                annotations=a.annotations,
                generator_url=a.generator_url,
                state=state,
                notifications=1,
                received_at=now,
                last_seen_at=now,
                resolved_at=(a.ends_at or now) if a.status == "resolved" else None,
            )
            .on_conflict_do_nothing(constraint="uq_ops_alerts_identity")
            .returning(OpsAlert.id)
        )
        if inserted.scalar_one_or_none() is not None:
            return "new"
        row = (
            await s.execute(
                select(OpsAlert)
                .where(
                    OpsAlert.source == SOURCE, OpsAlert.fingerprint == a.fingerprint, OpsAlert.starts_at == a.starts_at
                )
                .with_for_update()
            )
        ).scalar_one()
        row.notifications += 1
        row.last_seen_at = now
        row.annotations = a.annotations
        if a.status == "resolved" and row.status != "resolved":
            row.status, row.ends_at, row.resolved_at = "resolved", a.ends_at, a.ends_at or now
            if row.state == "pending":
                row.state = "inbox"  # resolved before its snapshot was taken: nothing is created automatically
            if row.incident_id:
                await repo.audit(
                    s,
                    actor=SOURCE,
                    action="alert.resolved",
                    entity_type="incident",
                    entity_id=str(row.incident_id),
                    details={
                        "alert_id": str(row.id),
                        "alertname": row.alertname,
                        "resolved_at": row.resolved_at.isoformat(),
                        "note": "reported by Alertmanager; recovery not verified by OpsPilot",
                    },
                )
            return "resolved"
        if a.status == "firing" and row.status == "resolved":  # firing again with the same start: Alertmanager's view
            row.status, row.ends_at, row.resolved_at = "firing", None, None
        return "repeated"

    # -- automatic incidents ----------------------------------------------------------------------------------------
    def kick(self) -> None:
        """Process pending alerts in the background (one pass at a time)."""
        if not self.ready():
            if self.wake is not None and self.automatic:
                self.wake()
            return
        if self._kick is None or self._kick.done():
            self._kick = asyncio.create_task(self.process(), name="alert-intake")

    async def aclose(self) -> None:
        """Stop a background pass on shutdown; a claimed alert is picked up again once its claim is stale."""
        if self._kick is not None and not self._kick.done():
            self._kick.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._kick

    async def process(self) -> dict[str, int]:
        """Take snapshots and start investigations for pending alerts. Bounded per pass; safe to call repeatedly."""
        done = {"incident": 0, "linked": 0, "investigating": 0, "waiting": 0, "failed": 0}
        if not self.automatic or not self.ready():
            return done
        async with self._lock:
            for _ in range(PER_PASS):
                row = await self._claim()
                if row is None:
                    break
                outcome = await self._process_one(row)
                done[outcome] += 1
        if any(done.values()):
            _log.info("alerts_processed", **done)
        return done

    async def _claim(self) -> OpsAlert | None:
        now = utcnow()
        async with self._sf() as s, s.begin():
            row = (
                await s.execute(
                    select(OpsAlert)
                    .where(
                        or_(
                            OpsAlert.state.in_(("pending", "waiting")),
                            and_(OpsAlert.state == "processing", OpsAlert.claimed_at < now - STALE_CLAIM),
                        )
                    )
                    .order_by(OpsAlert.received_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            previous = row.state
            row.state, row.claimed_at = "processing", now
            await s.flush()
            s.expunge(row)
            row.state = previous  # what the claim was for: a waiting alert only needs its investigation started
            return row

    async def _set(self, alert_id: uuid.UUID, **values: Any) -> None:
        async with self._sf() as s, s.begin():
            await s.execute(update(OpsAlert).where(OpsAlert.id == alert_id).values(claimed_at=None, **values))

    async def _process_one(self, row: OpsAlert) -> str:
        if row.state == "waiting" and row.incident_id:
            return await self._investigate(row.id, row.incident_id)
        try:
            linked = await self._merge_target(row)
            if linked is not None:
                incident_id, investigation_id = linked
                await self._set(
                    row.id,
                    state="investigating" if investigation_id else "incident",
                    incident_id=incident_id,
                    investigation_id=investigation_id,
                    problem=None,
                )
                return "linked"
            req = self._request(row)
            incident = await self.connected.create(req, actor=SOURCE)
        except (OpsPilotError, ValidationError) as exc:
            message = str(exc) if isinstance(exc, OpsPilotError) else "the alert could not form a valid request"
            await self._set(row.id, state="failed", problem=message[:500])
            _log.warning("alert_incident_failed", alert_id=str(row.id), error=message[:200])
            return "failed"
        await self._set(row.id, state="incident", incident_id=incident.id, problem=None)
        _log.info("alert_incident_created", alert_id=str(row.id), incident_id=str(incident.id))
        if self.settings.alert_intake_mode == "investigate":
            return await self._investigate(row.id, incident.id)
        return "incident"

    async def _merge_target(self, row: OpsAlert) -> tuple[uuid.UUID, uuid.UUID | None] | None:
        """An incident created from another alert of the same service close in time, if one still exists."""
        minutes = self.routing.merge_minutes
        if not minutes or row.service is None:
            return None
        gap = timedelta(minutes=minutes)
        async with self._sf() as s:
            other = (
                await s.execute(
                    select(OpsAlert.incident_id, OpsAlert.investigation_id)
                    .join(OpsIncident, OpsIncident.id == OpsAlert.incident_id)
                    .where(
                        OpsAlert.id != row.id,
                        OpsAlert.service == row.service,
                        OpsAlert.starts_at >= row.starts_at - gap,
                        OpsAlert.starts_at <= row.starts_at + gap,
                    )
                    .order_by(OpsAlert.received_at)
                    .limit(1)
                )
            ).first()
        if other is None or other[0] is None:
            return None
        return other[0], other[1]

    def _request(self, row: OpsAlert) -> ConnectedIncidentRequest:
        snap = self.routing.snapshot
        if snap is None or row.service is None:
            raise ValidationFailure("no snapshot section or service for this alert")
        configured = set(self.connected.registry.configured)
        sources = [
            ConnectorSourceIn(connector=s.connector, templates=s.templates)
            for s in snap.sources
            if s.connector in configured
        ]
        if not sources:
            raise ValidationFailure("none of the snapshot sources in ALERT_SOURCES_FILE is a configured connector")
        start, end = snapshot_window(row.starts_at, snap, utcnow())
        if end <= start + timedelta(minutes=1):
            raise ValidationFailure("the alert's window is empty (did it start in the future?)")
        summary = str(row.annotations.get("summary") or "").strip()
        title = f"{row.alertname}: {summary}" if summary else row.alertname
        if len(title) < 3:
            title = f"Alert {title}"
        detail = str(row.annotations.get("description") or "").strip()
        labels = ", ".join(f"{k}={v}" for k, v in sorted(row.labels.items()))[:1200]
        description = (
            f"Opened automatically from an Alertmanager alert (fingerprint {row.fingerprint}, fired "
            f"{row.starts_at.isoformat()}). The alert text below was reported by Alertmanager and is not verified.\n"
            + (f"Summary: {summary}\n" if summary else "")
            + (f"Description: {detail}\n" if detail else "")
            + f"Labels: {labels}"
        )[:4000]
        return ConnectedIncidentRequest(
            sources=sources,
            service=row.service,
            affected_services=[],
            start=start,
            end=end,
            incident_time=row.starts_at,
            title=title[:300],
            description=description,
            severity=row.severity,
        )

    async def _investigate(self, alert_id: uuid.UUID, incident_id: uuid.UUID) -> str:
        try:
            inv = await self.investigations.start(incident_id)
        except CapacityError:
            await self._set(
                alert_id, state="waiting", incident_id=incident_id, problem="waiting for an investigation slot"
            )
            return "waiting"
        except OpsPilotError as exc:
            await self._set(
                alert_id, state="incident", incident_id=incident_id, problem=f"investigation not started: {exc}"[:500]
            )
            return "failed"
        await self._set(alert_id, state="investigating", incident_id=incident_id, investigation_id=inv.id, problem=None)
        return "investigating"

    # -- inbox ----------------------------------------------------------------------------------------------------
    async def recent(
        self, *, state: str | None = None, incident_id: uuid.UUID | None = None, limit: int = 100
    ) -> list[OpsAlert]:
        async with self._sf() as s:
            q = select(OpsAlert).order_by(OpsAlert.received_at.desc()).limit(limit)
            if state:
                q = q.where(OpsAlert.state == state)
            if incident_id:
                q = q.where(OpsAlert.incident_id == incident_id)
            return list((await s.execute(q)).scalars())

    async def get(self, alert_id: uuid.UUID) -> OpsAlert:
        async with self._sf() as s:
            row = await s.get(OpsAlert, alert_id)
            if row is None:
                raise NotFoundError(f"alert {alert_id} not found")
            return row

    async def openable(self, alert_id: uuid.UUID) -> OpsAlert:
        """An alert a person may open an incident from: not handled automatically and not linked yet."""
        row = await self.get(alert_id)
        if row.state in AUTOMATIC_STATES:
            raise ConflictError("this alert is being handled automatically; open its incident when it has one")
        if row.incident_id is not None:
            raise ConflictError(f"this alert already belongs to incident {row.incident_id}")
        return row

    async def attach(self, alert_id: uuid.UUID, incident_id: uuid.UUID, actor: str = "operator") -> None:
        """Link an alert to the incident a person opened from it."""
        async with self._sf() as s, s.begin():
            row = await s.get(OpsAlert, alert_id, with_for_update=True)
            if row is None or row.incident_id is not None:
                return  # removed or linked meanwhile: the incident stands on its own
            row.state, row.incident_id, row.problem = "incident", incident_id, None
            await repo.audit(
                s,
                actor=actor,
                action="alert.opened",
                entity_type="incident",
                entity_id=str(incident_id),
                details={"alert_id": str(alert_id), "alertname": row.alertname},
            )

    async def dismiss(self, alert_id: uuid.UUID, actor: str = "operator") -> OpsAlert:
        async with self._sf() as s, s.begin():
            row = await s.get(OpsAlert, alert_id, with_for_update=True)
            if row is None:
                raise NotFoundError(f"alert {alert_id} not found")
            if row.state == "processing":
                raise ValidationFailure("the alert is being processed; dismiss it when that has finished")
            row.state, row.claimed_at = "dismissed", None
            await repo.audit(s, actor=actor, action="alert.dismissed", entity_type="alert", entity_id=str(alert_id))
            await s.flush()
            await s.refresh(row)
            return row
