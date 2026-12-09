"""FastAPI dependencies: runtime access and authorization.

``AUTH_MODE=token`` (default, unchanged): reads are open on the API's loopback address (the web server guards them
with its own sign-in); every state-changing endpoint requires ``Authorization: Bearer <OPERATOR_TOKEN>``.

``AUTH_MODE=oidc`` (v0.17, D189): every ``/api/v1`` request requires a user's OIDC access token, verified here
(``opspilot_api.oidc``); OPERATOR_TOKEN is not accepted. Reads need the viewer role, state changes the operator role,
approval decisions the approver role. The Alertmanager webhook keeps its own token.
"""

from __future__ import annotations

import hmac
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Header, Request

from opspilot_api.oidc import Principal
from opspilot_api.runtime import AppRuntime
from opspilot_shared.errors import AuthorizationError, ForbiddenError

OWN_AUTH_PATHS = frozenset({"/api/v1/alerts/alertmanager"})  # webhook: its own bearer token (v0.16)


def get_runtime(request: Request) -> AppRuntime:
    return request.app.state.runtime  # type: ignore[no-any-return]


Runtime = Annotated[AppRuntime, Depends(get_runtime)]


def _bearer(authorization: str | None) -> str:
    return (authorization or "").removeprefix("Bearer ").strip()


def _oidc(request: Request) -> bool:
    return get_runtime(request).settings.auth_mode == "oidc"


async def _principal(request: Request, authorization: str | None) -> Principal | None:
    """The verified OIDC principal of this request (cached on the request), or None in token mode."""
    if not _oidc(request):
        return None
    cached = getattr(request.state, "principal", None)
    if isinstance(cached, Principal):
        return cached
    token = _bearer(authorization)
    if not token:
        raise AuthorizationError("sign-in required (OIDC access token missing)")
    principal: Principal = await request.app.state.oidc.verify(token)
    request.state.principal = principal
    return principal


def _operator_token(request: Request, authorization: str | None) -> None:
    expected = get_runtime(request).settings.operator_token.get_secret_value()
    if len(expected) < 16:
        raise AuthorizationError("OPERATOR_TOKEN is not configured; operator endpoints are disabled")
    if not hmac.compare_digest(_bearer(authorization).encode(), expected.encode()):
        raise AuthorizationError("missing or invalid operator token")


async def require_reader(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    """Router-wide: in OIDC mode every request needs a viewer (or higher) token. No effect in token mode."""
    if not _oidc(request) or request.url.path in OWN_AUTH_PATHS:
        return
    principal = await _principal(request, authorization)
    if principal is None or not principal.has("viewer"):
        raise ForbiddenError("this requires the viewer role")


def _role(role: str) -> Callable[..., Awaitable[None]]:
    async def check(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
        if not _oidc(request):
            _operator_token(request, authorization)  # token mode: the shared operator token, as before
            return
        principal = await _principal(request, authorization)
        if principal is None or not principal.has(role):
            raise ForbiddenError(f"this requires the {role} role")

    return check


def require_operator(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    """Token-mode check, kept for direct callers."""
    _operator_token(request, authorization)


async def current_principal(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> Principal | None:
    return await _principal(request, authorization)


Viewer = Depends(_role("viewer"))  # POSTs that only read (knowledge search)
Operator = Depends(_role("operator"))
Approver = Depends(_role("approver"))
Reader = Depends(require_reader)
CurrentPrincipal = Annotated[Principal | None, Depends(current_principal)]
