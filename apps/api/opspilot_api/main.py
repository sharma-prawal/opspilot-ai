"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import os
import signal
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from opspilot_api.deps import Reader
from opspilot_api.oidc import OidcVerifier
from opspilot_api.ownership import validate_worker_config
from opspilot_api.routes import alerts as alert_routes
from opspilot_api.routes import approvals, health, incidents, investigations, knowledge, system
from opspilot_api.routes import auth as auth_routes
from opspilot_api.routes import connectors as connector_routes
from opspilot_api.runtime import AppRuntime
from opspilot_shared.config import Settings, get_settings
from opspilot_shared.errors import (
    ApprovalError,
    AuthorizationError,
    CapacityError,
    ConflictError,
    EmbeddingError,
    ForbiddenError,
    LLMUnavailableError,
    NotFoundError,
    OpsPilotError,
    OwnershipError,
    ValidationFailure,
)
from opspilot_shared.logging import bind_context, configure_logging, get_logger
from opspilot_shared.tracing import configure_tracing, current_trace_id, get_tracer

_log = get_logger(__name__)
_tracer = get_tracer(__name__)
STATUS_BY_ERROR: dict[type[OpsPilotError], int] = {
    NotFoundError: 404,
    ConflictError: 409,
    ApprovalError: 409,
    AuthorizationError: 401,
    ForbiddenError: 403,
    ValidationFailure: 422,
    EmbeddingError: 503,
    LLMUnavailableError: 503,
    CapacityError: 429,
    OwnershipError: 503,
}


def create_app(
    settings: Settings | None = None,
    *,
    chat: Any | None = None,
    gateways: Any | None = None,
    embedder: Any | None = None,
    connectors: Any | None = None,
    exit_on_owner_loss: bool = False,
    oidc_client: Any | None = None,
) -> FastAPI:
    """``exit_on_owner_loss``: the served application terminates its own process if it ever loses the execution-owner
    lock (C0-G4), after execution has already been stopped; in-process test apps only stop execution."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    configure_tracing(settings.otel_service_name, settings.otel_exporter, settings.otel_exporter_otlp_endpoint)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        validate_worker_config()  # C0-G4: an explicit multi-worker configuration is refused before anything starts

        async def owner_lost(reason: str) -> None:
            if exit_on_owner_loss:
                _log.error("exiting_after_execution_owner_loss", reason=reason)
                os.kill(os.getpid(), signal.SIGTERM)

        if settings.execution_mode == "worker":  # v0.17 (D185): record work, the worker process executes it
            async with AppRuntime.open_client(settings, chat=chat, embedder=embedder, connectors=connectors) as client:
                app.state.runtime = client
                yield
            return

        async with AppRuntime.open(
            settings, chat=chat, gateways=gateways, embedder=embedder, on_owner_lost=owner_lost, connectors=connectors
        ) as rt:
            assert rt.ownership is not None
            # Reconcile checkpoints, decisions and application rows left by a previous process (audit H3).
            reconciled = await rt.investigations.reconcile()
            if reconciled:
                _log.warning("startup_reconciliation", **reconciled)
            app.state.runtime = rt

            async def sweep() -> None:  # bounded background maintenance: expire stale approval requests
                # Start-up reconciliation has just run, so the first pass waits one interval. This also keeps the
                # sweep from racing start-up work (C0-F4: a test's explicit reconciliation competed with it).
                while True:
                    await asyncio.sleep(15)
                    # C0-H2: maintenance only while this process owns execution
                    if rt.ownership is None or not rt.ownership.lifecycle.ready:
                        return
                    try:
                        if n := await rt.approvals.expire_stale():
                            _log.warning("approval_requests_expired", count=n)
                        await rt.dispatcher.dispatch_due()  # retry undelivered decisions (at-least-once)
                        await rt.investigations.reconcile(expired_leases_only=True)  # owners that died mid-run
                        await rt.alerts.process()  # v0.16: pending alert snapshots and waiting investigations
                    except Exception:
                        _log.exception("maintenance_sweep_failed")

            sweeper = asyncio.create_task(sweep(), name="approval-sweeper")
            rt.alerts.ready = lambda: rt.ownership is not None and rt.ownership.lifecycle.ready

            def stop_maintenance(state: Any, _reason: str | None) -> None:
                if str(state) == "ownership_lost":  # synchronous with the loss: no further reconciliation/delivery
                    sweeper.cancel()

            rt.ownership.lifecycle.on_change(stop_maintenance)
            try:
                yield
            finally:
                sweeper.cancel()
                await rt.alerts.aclose()

    # v0.17 (D189): OIDC mode verifies every /api/v1 request's access token; a misconfigured issuer fails start-up.
    oidc = OidcVerifier(settings, client=oidc_client) if settings.auth_mode == "oidc" else None

    app = FastAPI(
        title="OpsPilot AI",
        version="0.1.0",
        lifespan=lifespan,
        description="Local-first agentic incident investigation API. Long-running work returns 202 + an "
        "operation (investigation) ID to poll.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Authorization", "X-Request-ID"],
    )

    @app.middleware("http")
    async def correlation(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        import structlog

        structlog.contextvars.clear_contextvars()
        bind_context(correlation_id=rid)
        t0 = time.perf_counter()
        with _tracer.start_as_current_span(f"http {request.method} {request.url.path}") as span:
            span.set_attribute("http.method", request.method)
            response = await call_next(request)
            span.set_attribute("http.status_code", response.status_code)
        response.headers["X-Request-ID"] = rid
        if not request.url.path.startswith("/health"):
            _log.info(
                "http_request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                latency_ms=round((time.perf_counter() - t0) * 1000, 1),
                trace_id=current_trace_id(),
            )
        return response

    @app.exception_handler(OpsPilotError)
    async def domain_error(request: Request, exc: OpsPilotError) -> JSONResponse:
        code = next((c for t, c in STATUS_BY_ERROR.items() if isinstance(exc, t)), 500)
        if code == 500:
            _log.error("unhandled_domain_error", error_class=exc.error_class, error=str(exc))
        return JSONResponse(status_code=code, content={"error": {"class": exc.error_class, "message": str(exc)}})

    @app.exception_handler(RequestValidationError)
    async def request_invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Same shape as FastAPI's default 422, minus the rejected input: for an upload that is file content, which
        # may hold credentials, and must not be echoed back to the browser or the BFF (v0.5).
        detail = [{k: v for k, v in e.items() if k in ("type", "loc", "msg")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detail)})

    app.state.oidc = oidc
    app.include_router(health.router)  # liveness/readiness stay open for local process managers
    for r in (
        auth_routes.router,
        system.router,
        knowledge.router,
        incidents.router,
        connector_routes.router,
        investigations.router,
        approvals.router,
        alert_routes.router,
    ):
        app.include_router(r, dependencies=[Reader])  # OIDC mode: viewer or higher on every /api/v1 request
    return app


def app_factory() -> FastAPI:
    return create_app(exit_on_owner_loss=True)


app = app_factory()
