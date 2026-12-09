"""FastAPI application factory (`uvicorn app.main:create_app --factory`)."""

from __future__ import annotations

import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import structlog
from fastapi import Depends, FastAPI
from redis.asyncio import Redis
from starlette.datastructures import MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api import API_PREFIX
from app.api.deps import current_user
from app.api.routes import auth, documents, events, health, invoices, jobs, search, stats
from app.core.config import Settings, get_settings
from app.core.errors import ErrorCode, problem_response, register_error_handlers
from app.core.logging import bind_context, configure_logging
from app.core.security import OriginGuardMiddleware, dummy_hash
from app.db.session import dispose_async_engine, init_async_engine
from app.storage import get_storage

log = structlog.get_logger(__name__)

# Probes hit these every few seconds; log them at DEBUG so INFO stays readable.
_QUIET_PATHS = frozenset({f"{API_PREFIX}/health", f"{API_PREFIX}/ready"})


class RequestContextMiddleware:
    """Outermost: request ID, timing, start/end log lines, and a safe 500 for unhandled errors."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        structlog.contextvars.clear_contextvars()
        request_id = uuid.uuid4().hex  # never taken from the client
        bind_context(request_id=request_id)
        method, path = scope["method"], scope["path"]
        emit = log.debug if path in _QUIET_PATHS else log.info
        emit("request.start", method=method, path=path)
        started = time.perf_counter()
        status = 500
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers.append("X-Request-ID", request_id)
                # API responses carry CSRF tokens and invoice data: never cached unless a route
                # opts in (page images set their own Cache-Control).
                if "cache-control" not in headers:
                    headers.append("Cache-Control", "no-store")
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            log.exception("request.unhandled_error", method=method, path=path)
            if response_started:
                raise
            response = problem_response(
                500,
                ErrorCode.INTERNAL_ERROR,
                "Something went wrong. Quote the request ID if you report it.",
                headers={"X-Request-ID": request_id},
            )
            await response(scope, receive, send)
        finally:
            route = scope.get("route")
            emit(
                "request.end",
                method=method,
                route=getattr(route, "path", "unmatched"),
                status=status,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the DB pool and Redis on startup; close them on shutdown."""
    settings: Settings = app.state.settings
    init_async_engine(settings)
    storage = get_storage(settings.storage_root)
    # Multipart uploads spool to tempfile's directory. The container's /tmp is a tmpfs, i.e.
    # RAM counted against the API's memory limit, so spool on the files volume instead.
    tempfile.tempdir = str(storage.root / "tmp")
    app.state.redis = Redis.from_url(
        settings.redis_url.get_secret_value(),
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=5,
        health_check_interval=30,
    )
    await anyio.to_thread.run_sync(dummy_hash)  # first unknown-email login isn't 2x slower
    log.info("app.startup", env=settings.env, log_format=settings.log_format)
    try:
        yield
    finally:
        await app.state.redis.aclose()
        await dispose_async_engine()
        log.info("app.shutdown")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API: logging, middleware, problem+json handlers and `/api/v1` routers."""
    settings = settings or get_settings()
    configure_logging(settings)
    production = settings.env == "production"
    app = FastAPI(
        title="DocIntel API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if production else f"{API_PREFIX}/docs",
        redoc_url=None,
        openapi_url=None if production else f"{API_PREFIX}/openapi.json",
    )
    app.state.settings = settings
    register_error_handlers(app)

    # Public allow-list: health/ready and login. Every other router must be included with
    # dependencies=[Depends(current_user)] (tests/security/test_route_protection.py checks).
    # No include prefixes: routers carry API_PREFIX themselves so logged route templates are full.
    app.include_router(health.router)
    app.include_router(auth.router)
    protected = [Depends(current_user)]
    app.include_router(documents.router, dependencies=protected)
    app.include_router(events.router, dependencies=protected)
    app.include_router(invoices.router, dependencies=protected)
    app.include_router(search.router, dependencies=protected)
    app.include_router(stats.router, dependencies=protected)
    app.include_router(jobs.router, dependencies=protected)  # plus require_role("admin")

    # add_middleware wraps, so the last one added is the outermost.
    app.add_middleware(OriginGuardMiddleware, public_origin=settings.public_origin)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[settings.public_host, "127.0.0.1"])
    app.add_middleware(RequestContextMiddleware)
    return app
