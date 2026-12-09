from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter

from opspilot_api.deps import Approver, CurrentPrincipal, Runtime
from opspilot_api.schemas import ActionOut, DecisionRequest
from opspilot_api.services.action_history import action_outputs

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])
StatusFilter = Literal["pending", "approved", "rejected", "cancelled", "succeeded", "failed", "all"]


@router.get("")
async def list_approvals(rt: Runtime, status: StatusFilter = "pending") -> list[ActionOut]:
    return await action_outputs(rt.infra.session_factory, await rt.approvals.list(None if status == "all" else status))


@router.get("/{action_id}")
async def get_approval(rt: Runtime, action_id: uuid.UUID) -> ActionOut:
    return (await action_outputs(rt.infra.session_factory, [await rt.approvals.get(action_id)]))[0]


@router.post("/{action_id}/decision", dependencies=[Approver])
async def decide(rt: Runtime, action_id: uuid.UUID, body: DecisionRequest, who: CurrentPrincipal) -> ActionOut:
    """OIDC mode: the approver is the verified user (``decided_by`` in the body is ignored) and must not be the person
    who started the investigation."""
    row = await rt.approvals.decide(
        action_id,
        decision=body.decision,
        params_hash=body.params_hash,
        decided_by=who.username if who else body.decided_by,
        comment=body.comment,
        principal=who,
    )
    return (await action_outputs(rt.infra.session_factory, [row]))[0]
