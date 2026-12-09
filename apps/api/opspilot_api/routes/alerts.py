"""Alert intake (v0.16): the Alertmanager webhook and the alert inbox.

The webhook is called by Alertmanager, not by the web app: it authenticates with ALERTMANAGER_WEBHOOK_TOKEN (never the
operator token) and is not reachable through the web app's proxy. The inbox endpoints follow the usual roles: any
signed-in role can read, an operator can dismiss.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from opspilot_api.deps import CurrentPrincipal, Operator, Runtime
from opspilot_shared.alerts import MAX_BODY_BYTES

router = APIRouter(prefix="/api/v1/alerts", tags=["alerts"])

AlertState = Literal[
    "inbox", "unmapped", "pending", "processing", "incident", "investigating", "waiting", "failed", "dismissed"
]


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    source: str
    fingerprint: str
    starts_at: datetime
    ends_at: datetime | None
    status: str
    alertname: str
    severity: str
    severity_label: str
    service: str | None
    labels: dict[str, Any]
    annotations: dict[str, Any]
    generator_url: str | None
    state: str
    problem: str | None
    incident_id: uuid.UUID | None
    investigation_id: uuid.UUID | None
    notifications: int
    received_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None


def _too_large() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={"error": {"class": "PayloadTooLarge", "message": f"larger than {MAX_BODY_BYTES // 1024} KiB"}},
    )


@router.post("/alertmanager")
async def alertmanager_webhook(
    rt: Runtime, request: Request, authorization: Annotated[str | None, Header()] = None
) -> Any:
    """Alertmanager webhook (payload version 4). Stores the alerts and returns; snapshots and investigations follow
    in the background when ALERT_INTAKE_MODE asks for them."""
    rt.alerts.authenticate(authorization)  # before reading the body: unauthenticated callers get 401/404 only
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _too_large()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return _too_large()
    return await rt.alerts.receive(bytes(body), authorization)


@router.get("/status")
async def intake_status(rt: Runtime) -> dict[str, Any]:
    """Whether intake is on, its mode, routing summary and problems. Never the token."""
    return rt.alerts.status()


@router.get("", response_model=list[AlertOut])
async def list_alerts(
    rt: Runtime,
    state: AlertState | None = None,
    incident_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> Any:
    return await rt.alerts.recent(state=state, incident_id=incident_id, limit=limit)


@router.get("/{alert_id}", response_model=AlertOut)
async def get_alert(rt: Runtime, alert_id: uuid.UUID) -> Any:
    return await rt.alerts.get(alert_id)


@router.post("/{alert_id}/dismiss", response_model=AlertOut, dependencies=[Operator])
async def dismiss_alert(rt: Runtime, alert_id: uuid.UUID, who: CurrentPrincipal) -> Any:
    return await rt.alerts.dismiss(alert_id, actor=who.username if who else "operator")
