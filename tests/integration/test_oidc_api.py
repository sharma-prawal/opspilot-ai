"""v0.17 OIDC mode (D189-D191): the API verifies access tokens itself and enforces roles and separation of duties.

The identity provider is simulated with a locally generated RSA key and an ``httpx.MockTransport`` serving discovery
and JWKS; the tokens are real RS256 JWTs. The real Keycloak flow is covered by the browser E2E (``oidc.spec.ts``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import select

from opspilot_api.main import create_app
from opspilot_shared.config import Settings
from opspilot_shared.db.models import OpsAuditLog, OpsInvestigation
from tests.fakes.models import ScriptedChatModel
from tests.integration.helpers import inprocess_gateways

pytestmark = pytest.mark.integration

ISSUER = "http://127.0.0.1:18180/realms/opspilot-test"
AUD = "opspilot-api"


class Idp:
    """Discovery + JWKS for one or more signing keys; ``rotate()`` publishes a new key."""

    def __init__(self) -> None:
        self.keys: dict[str, Any] = {}
        self.jwks_hits = 0
        self.rotate()

    def rotate(self) -> str:
        kid = uuid.uuid4().hex[:12]
        self.keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.current = kid
        return kid

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs"})
        if request.url.path.endswith("/certs"):
            self.jwks_hits += 1
            keys = []
            for kid, k in self.keys.items():
                jwk = json.loads(RSAAlgorithm.to_jwk(k.public_key()))
                keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
            return httpx.Response(200, json={"keys": keys})
        return httpx.Response(404)

    def token(self, sub: str, roles: list[str], *, name: str | None = None, **over: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": [AUD, "account"],
            "sub": sub,
            "iat": now,
            "exp": now + 300,
            "preferred_username": name or sub,
            "realm_access": {"roles": roles},
        }
        claims.update(over)
        kid = over.pop("_kid", None) or self.current
        claims.pop("_kid", None)
        return jwt.encode(claims, self.keys[kid], algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def idp() -> Idp:
    return Idp()


@pytest.fixture
def osettings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "auth_mode": "oidc",
            "oidc_issuer": ISSUER,
            "oidc_audience": AUD,
            "oidc_roles_claim": "realm_access.roles",
        }
    )


@contextlib.asynccontextmanager
async def app_client(s: Settings, idp: Idp, sf: Any, embedder: Any) -> AsyncIterator[httpx.AsyncClient]:
    mock = httpx.AsyncClient(transport=httpx.MockTransport(idp.handler))
    app = create_app(
        s, chat=ScriptedChatModel(), gateways=inprocess_gateways(s, sf, embedder), embedder=embedder, oidc_client=mock
    )
    started, stop = asyncio.Event(), asyncio.Event()

    async def host() -> None:
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(host())
    await asyncio.wait_for(started.wait(), 30)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        stop.set()
        await task
        await mock.aclose()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def poll(c: httpx.AsyncClient, h: dict[str, str], inv: str, until: set[str]) -> dict[str, Any]:
    for _ in range(300):
        body = (await c.get(f"/api/v1/investigations/{inv}", headers=h)).json()
        if body["status"] in until and not body["executing_in_process"]:
            return body  # type: ignore[no-any-return]
        await asyncio.sleep(0.2)
    raise AssertionError(f"timeout waiting for {until}")


async def test_tokens_are_verified_and_bad_ones_refused(osettings, idp, session_factory, embedder, ingested) -> None:  # type: ignore[no-untyped-def]
    async with app_client(osettings, idp, session_factory, embedder) as c:
        assert (await c.get("/health/live")).status_code == 200
        assert (await c.get("/api/v1/incidents")).status_code == 401  # no token
        assert (await c.get("/health/dependencies")).status_code == 401
        # The shared operator token is not an identity in OIDC mode.
        assert (
            await c.get("/api/v1/incidents", headers=bearer(osettings.operator_token.get_secret_value()))
        ).status_code == 401
        sim = await c.post(
            "/api/v1/incidents/simulate",
            json={"scenario": "INC-001"},
            headers=bearer(osettings.operator_token.get_secret_value()),
        )
        assert sim.status_code == 401

        good = idp.token("u-viewer", ["opspilot-viewer"], name="carol")
        assert (await c.get("/api/v1/incidents", headers=bearer(good))).status_code == 200
        me = (await c.get("/api/v1/auth/me", headers=bearer(good))).json()
        assert me == {
            "auth_mode": "oidc",
            "authenticated": True,
            "username": "carol",
            "subject": "u-viewer",
            "roles": ["viewer"],
            "issuer": ISSUER,
        }

        now = int(time.time())
        forged_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        bad: dict[str, str] = {
            "expired": idp.token("u1", ["opspilot-viewer"], exp=now - 120, iat=now - 600),
            "wrong issuer": idp.token("u1", ["opspilot-viewer"], iss="http://127.0.0.1:18180/realms/other"),
            "wrong audience": idp.token("u1", ["opspilot-viewer"], aud="account"),
            "forged signature": jwt.encode(
                {
                    "iss": ISSUER,
                    "aud": AUD,
                    "sub": "u1",
                    "iat": now,
                    "exp": now + 60,
                    "realm_access": {"roles": ["opspilot-viewer"]},
                },
                forged_key,
                algorithm="RS256",
                headers={"kid": idp.current},
            ),
            "hmac with the public key": jwt.encode(
                {"iss": ISSUER, "aud": AUD, "sub": "u1", "iat": now, "exp": now + 60},
                "secret",
                algorithm="HS256",
                headers={"kid": idp.current},
            ),
            "unknown key": jwt.encode(
                {"iss": ISSUER, "aud": AUD, "sub": "u1", "iat": now, "exp": now + 60},
                forged_key,
                algorithm="RS256",
                headers={"kid": "not-published"},
            ),
            "garbage": "not.a.jwt",
        }
        for why, token in bad.items():
            r = await c.get("/api/v1/incidents", headers=bearer(token))
            assert r.status_code == 401, (why, r.text)
        no_role = idp.token("u-none", ["something-else"])
        assert (await c.get("/api/v1/incidents", headers=bearer(no_role))).status_code == 403


async def test_roles_and_separation_of_duties(osettings, idp, session_factory, embedder, ingested) -> None:  # type: ignore[no-untyped-def]
    viewer = bearer(idp.token("u-carol", ["opspilot-viewer"], name="carol"))
    alice = bearer(idp.token("u-alice", ["opspilot-operator", "opspilot-approver"], name="alice"))
    bob = bearer(idp.token("u-bob", ["opspilot-approver"], name="bob"))
    async with app_client(osettings, idp, session_factory, embedder) as c:
        # viewer: reads and searches, changes nothing
        assert (await c.post("/api/v1/knowledge/search", json={"query": "rollback"}, headers=viewer)).status_code == 200
        r = await c.post("/api/v1/incidents/simulate", json={"scenario": "INC-001"}, headers=viewer)
        assert r.status_code == 403 and "operator role" in r.json()["error"]["message"]

        inc = (await c.post("/api/v1/incidents/simulate", json={"scenario": "INC-001"}, headers=alice)).json()
        r = await c.post(f"/api/v1/incidents/{inc['id']}/investigations", headers=alice)
        assert r.status_code == 202
        inv = r.json()["investigation_id"]
        async with session_factory() as s:
            row = await s.get(OpsInvestigation, uuid.UUID(inv))
        assert row is not None and (row.requested_by, row.requested_by_sub) == ("alice", "u-alice")
        await poll(c, alice, inv, {"awaiting_approval"})
        [action] = [
            a for a in (await c.get("/api/v1/approvals", headers=viewer)).json() if a["investigation_id"] == inv
        ]
        body = {"decision": "approve", "params_hash": action["params_hash"], "decided_by": "mallory"}
        url = f"/api/v1/approvals/{action['id']}/decision"

        assert (await c.post(url, json=body, headers=viewer)).status_code == 403  # no approver role
        own = await c.post(url, json=body, headers=alice)  # approver, but started the investigation
        assert own.status_code == 403 and "separation of duties" in own.json()["error"]["message"]
        ok = await c.post(url, json=body, headers=bob)
        assert ok.status_code == 200 and ok.json()["status"] == "approved"
        assert ok.json()["decided_by"] == "bob"  # the body's "mallory" is ignored
        done = await poll(c, viewer, inv, {"completed", "failed"})
        assert done["status"] == "completed", done

        async with session_factory() as s:
            audits = list(
                (
                    await s.execute(
                        select(OpsAuditLog)
                        .where(OpsAuditLog.entity_id.in_([inv, action["id"]]))
                        .order_by(OpsAuditLog.id)
                    )
                ).scalars()
            )
        by_action = {a.action: a for a in audits}
        assert by_action["investigation.started"].actor == "alice"
        assert by_action["investigation.started"].details["identity"]["sub"] == "u-alice"
        assert by_action["action.decision_refused"].actor == "alice"
        approved = by_action["action.approved"]
        assert approved.actor == "bob" and approved.details["identity"] == {
            "method": "oidc",
            "username": "bob",
            "sub": "u-bob",
            "issuer": ISSUER,
        }


async def test_key_rotation_refetches_jwks_once(osettings, idp, session_factory, embedder, ingested) -> None:  # type: ignore[no-untyped-def]
    async with app_client(osettings, idp, session_factory, embedder) as c:
        first = idp.token("u1", ["opspilot-viewer"])
        assert (await c.get("/api/v1/incidents", headers=bearer(first))).status_code == 200
        hits = idp.jwks_hits
        assert (await c.get("/api/v1/incidents", headers=bearer(first))).status_code == 200
        assert idp.jwks_hits == hits  # cached
        app_oidc = c._transport.app.state.oidc  # type: ignore[attr-defined]
        app_oidc._fetched -= 60  # past the minimum refetch interval
        idp.rotate()
        rotated = idp.token("u1", ["opspilot-viewer"])
        assert (await c.get("/api/v1/incidents", headers=bearer(rotated))).status_code == 200
        assert idp.jwks_hits == hits + 1


def test_issuer_must_be_https_unless_loopback(settings: Settings) -> None:
    from opspilot_api.oidc import OidcVerifier
    from opspilot_shared.errors import ConfigurationError

    def make(iss: str) -> OidcVerifier:
        return OidcVerifier(settings.model_copy(update={"auth_mode": "oidc", "oidc_issuer": iss}))

    make("https://login.example.com/realms/ops")
    make("http://127.0.0.1:8180/realms/ops")
    for bad in ("http://login.example.com/realms/ops", "ftp://x", "https://u:p@login.example.com", ""):
        with pytest.raises(ConfigurationError):
            make(bad)
