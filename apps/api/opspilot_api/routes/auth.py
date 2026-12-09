"""``GET /api/v1/auth/me`` (v0.17): who the API sees. The web server calls it after OIDC sign-in to learn the user's
OpsPilot roles from the API's own verification of the access token (it never decodes tokens itself)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from opspilot_api.deps import CurrentPrincipal, Runtime

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.get("/me")
async def me(rt: Runtime, who: CurrentPrincipal) -> dict[str, Any]:
    if who is None:  # token mode: the web server's passphrase sign-in decides roles
        return {"auth_mode": rt.settings.auth_mode, "authenticated": False}
    return {
        "auth_mode": "oidc",
        "authenticated": True,
        "username": who.username,
        "subject": who.subject,
        "roles": sorted(who.roles),
        "issuer": who.issuer,
    }
