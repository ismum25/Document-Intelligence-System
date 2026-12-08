"""Liveness and readiness probes. No versions, hostnames or error details."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import cast

import structlog
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api import API_PREFIX
from app.api.deps import DbSession, RedisClient

log = structlog.get_logger(__name__)
router = APIRouter(prefix=API_PREFIX, tags=["health"])

CHECK_TIMEOUT_S = 2.0


@router.api_route("/health", methods=["GET", "HEAD"])
async def health() -> dict[str, str]:
    """Always 200 while the process is serving."""
    return {"status": "ok"}


@router.get("/ready", responses={503: {"description": "A dependency is down"}})
async def ready(db: DbSession, redis: RedisClient) -> JSONResponse:
    """200 `ok` when Postgres and Redis answer within 2 s, else 503 `fail`."""
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            await db.execute(text("select 1"))
            await cast(Awaitable[bool], redis.ping())  # redis-py types sync|async
    except Exception as exc:  # any failure means "not ready"; the reason goes to logs only
        log.warning("ready.check_failed", error_type=type(exc).__name__)
        return JSONResponse({"status": "fail"}, status_code=503)
    return JSONResponse({"status": "ok"})
