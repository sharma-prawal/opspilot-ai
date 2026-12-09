"""OIDC access-token verification in the API (v0.17, ``AUTH_MODE=oidc``, D189-D191).

The API trusts no identity it did not verify itself: the web server forwards the signed-in user's access token, and
every ``/api/v1`` request is checked here against the issuer's published keys.

- **Discovery.** ``<OIDC_ISSUER>/.well-known/openid-configuration`` must name the same ``issuer``; its ``jwks_uri``
  must be on the issuer's scheme and host. Keys are cached for ``OIDC_JWKS_CACHE_SECONDS`` and refetched once (at most
  every 30 s) when a token names an unknown key ID, which covers key rotation.
- **Token.** Signed with an asymmetric algorithm (RS/PS/ES; never ``none`` or HMAC), ``iss`` equal to the issuer,
  ``aud`` containing ``OIDC_AUDIENCE``, ``exp``/``iat`` present and valid (30 s leeway), ``sub`` present.
- **Roles.** Names at ``OIDC_ROLES_CLAIM`` (a dotted path, e.g. ``realm_access.roles``) are mapped to OpsPilot's roles
  through ``OIDC_{VIEWER,OPERATOR,APPROVER}_ROLES``. Operator and approver each imply viewer; neither implies the
  other. A token without any mapped role is refused.
- **Transport.** The issuer must be ``https``, except on loopback (the local Keycloak of ``make oidc-up``).

Tokens are never logged or stored; only the username, ``sub`` and issuer reach audit records.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

from opspilot_shared.config import Settings
from opspilot_shared.errors import AuthorizationError, ConfigurationError, ForbiddenError
from opspilot_shared.logging import get_logger

_log = get_logger(__name__)

ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
LEEWAY_SECONDS = 30
MIN_REFETCH_SECONDS = 30.0
ROLES = ("viewer", "operator", "approver")
_SAFE_NAME = re.compile(r"[^\w.@ -]")
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling. ``method`` is ``oidc`` (verified token) or ``token`` (the shared OPERATOR_TOKEN)."""

    username: str
    method: str
    roles: frozenset[str] = field(default_factory=frozenset)
    subject: str | None = None
    issuer: str | None = None

    def has(self, role: str) -> bool:
        return role in self.roles

    def audit(self) -> dict[str, Any]:
        """Identity details for audit records (never the token)."""
        return {"method": self.method, "username": self.username, "sub": self.subject, "issuer": self.issuer}


def _split(names: str) -> frozenset[str]:
    return frozenset(n.strip() for n in names.split(",") if n.strip())


def claim_at(claims: dict[str, Any], path: str) -> Any:
    cur: Any = claims
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def validate_issuer(issuer: str) -> str:
    issuer = issuer.rstrip("/")
    parts = urlsplit(issuer)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ConfigurationError("OIDC_ISSUER must be an absolute https URL")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK:
        raise ConfigurationError("OIDC_ISSUER must use https (http is accepted only for a loopback issuer)")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigurationError("OIDC_ISSUER must not contain credentials, a query or a fragment")
    return issuer


class OidcVerifier:
    def __init__(self, settings: Settings, *, client: httpx.AsyncClient | None = None) -> None:
        if not settings.oidc_issuer:
            raise ConfigurationError("AUTH_MODE=oidc needs OIDC_ISSUER")
        if not settings.oidc_audience:
            raise ConfigurationError("AUTH_MODE=oidc needs OIDC_AUDIENCE")
        self.issuer = validate_issuer(settings.oidc_issuer)
        self.audience = settings.oidc_audience
        self._roles_claim = settings.oidc_roles_claim
        self._username_claim = settings.oidc_username_claim
        self._map = {
            "viewer": _split(settings.oidc_viewer_roles),
            "operator": _split(settings.oidc_operator_roles),
            "approver": _split(settings.oidc_approver_roles),
        }
        self._ttl = settings.oidc_jwks_cache_seconds
        self._client = client
        self._keys: dict[str, Any] = {}
        self._fetched = 0.0
        self._lock = asyncio.Lock()

    async def _get_json(self, url: str) -> dict[str, Any]:
        if self._client is not None:
            r = await self._client.get(url, timeout=5)
        else:
            async with httpx.AsyncClient(timeout=5, follow_redirects=False) as c:
                r = await c.get(url)
        r.raise_for_status()
        body = r.json()
        if not isinstance(body, dict):
            raise ValueError("not a JSON object")
        return body

    async def _refresh(self, *, force: bool) -> None:
        async with self._lock:
            age = time.monotonic() - self._fetched
            if self._keys and (age < MIN_REFETCH_SECONDS or (not force and age < self._ttl)):
                return
            try:
                meta = await self._get_json(f"{self.issuer}/.well-known/openid-configuration")
                if str(meta.get("issuer", "")).rstrip("/") != self.issuer:
                    raise ValueError("discovery document names a different issuer")
                jwks_uri = str(meta.get("jwks_uri", ""))
                want, got = urlsplit(self.issuer), urlsplit(jwks_uri)
                if (got.scheme, got.hostname, got.port) != (want.scheme, want.hostname, want.port):
                    raise ValueError("jwks_uri is not on the issuer's host")
                keyset = jwt.PyJWKSet.from_dict(await self._get_json(jwks_uri))
            except Exception as exc:
                _log.warning("oidc_keys_unavailable", issuer=self.issuer, error=str(exc)[:200])
                if not self._keys:
                    raise AuthorizationError("the identity provider's signing keys are unavailable") from exc
                return  # keep the cached keys
            self._keys = {k.key_id: k for k in keyset.keys if k.key_id}
            self._fetched = time.monotonic()

    async def _key(self, kid: str) -> Any:
        if not self._keys or time.monotonic() - self._fetched >= self._ttl:
            await self._refresh(force=False)
        if kid not in self._keys:
            await self._refresh(force=True)  # rotation: refetch once, rate-limited
        key = self._keys.get(kid)
        if key is None:
            raise AuthorizationError("access token signed with an unknown key")
        return key

    async def verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthorizationError("malformed access token") from exc
        alg, kid = header.get("alg"), header.get("kid")
        if alg not in ALGORITHMS:
            raise AuthorizationError("access token algorithm not accepted")
        if not isinstance(kid, str) or not kid:
            raise AuthorizationError("access token has no key ID")
        key = await self._key(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key.key,
                algorithms=[alg],
                audience=self.audience,
                issuer=self.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "sub", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthorizationError("access token expired") from exc
        except jwt.PyJWTError as exc:
            raise AuthorizationError(f"access token rejected: {type(exc).__name__}") from exc
        names = claim_at(claims, self._roles_claim)
        held = frozenset(str(n) for n in names) if isinstance(names, list) else frozenset()
        roles = {role for role, granted in self._map.items() if held & granted}
        if roles & {"operator", "approver"}:
            roles.add("viewer")
        if not roles:
            raise ForbiddenError("the signed-in user has no OpsPilot role")
        sub = str(claims["sub"])
        raw = claims.get(self._username_claim)
        username = _SAFE_NAME.sub("", str(raw))[:100] if raw else ""
        return Principal(
            username=username or _SAFE_NAME.sub("", sub)[:100] or "user",
            method="oidc",
            roles=frozenset(roles),
            subject=sub,
            issuer=self.issuer,
        )
