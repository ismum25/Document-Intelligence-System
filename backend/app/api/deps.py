"""Shared FastAPI dependencies: DB, Redis, settings, the signed-in user, roles, pagination.

Access is denied by default: every router is mounted with `Depends(current_user)` unless it is
on the public allow-list (login, health, ready). `current_user` also enforces CSRF on unsafe
methods and the per-user default rate limit, so no protected route can forget either.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import ratelimit
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.logging import bind_context
from app.core.security import (
    SESSION_COOKIE,
    Role,
    SessionData,
    has_role,
    load_session,
    verify_csrf,
)
from app.db.session import get_async_session

DbSession = Annotated[AsyncSession, Depends(get_async_session)]


def app_settings(request: Request) -> Settings:
    """The settings this app was built with (`create_app(settings)`)."""
    settings: Settings = request.app.state.settings
    return settings


AppSettings = Annotated[Settings, Depends(app_settings)]


def get_redis(request: Request) -> Redis:
    """The shared Redis client opened in the app lifespan."""
    redis: Redis = request.app.state.redis
    return redis


RedisClient = Annotated[Redis, Depends(get_redis)]


@dataclass(frozen=True)
class CurrentUser:
    id: UUID
    role: Role
    session: SessionData
    token: str


async def current_user(request: Request, redis: RedisClient, settings: AppSettings) -> CurrentUser:
    """The signed-in user from the session cookie; 401 if missing or expired."""
    token = request.cookies.get(SESSION_COOKIE)
    session = await load_session(redis, token, settings) if token else None
    if session is None or token is None:
        raise AppError(ErrorCode.UNAUTHENTICATED, 401, "Not signed in")
    bind_context(user_id=str(session.user_id))
    verify_csrf(request, session, settings)
    await ratelimit.enforce(redis, ratelimit.DEFAULT_PER_USER, f"user:{session.user_id}")
    return CurrentUser(id=session.user_id, role=session.role, session=session, token=token)


AuthUser = Annotated[CurrentUser, Depends(current_user)]


def require_role(role: Role) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    """Dependency factory: 403 unless the user has `role` (admin includes reviewer)."""

    async def check(user: AuthUser) -> CurrentUser:
        if not has_role(user.role, role):
            raise AppError(ErrorCode.FORBIDDEN, 403, "You don't have permission to do this")
        return user

    return check


# --- keyset pagination -------------------------------------------------------------------


@dataclass(frozen=True)
class Pagination:
    after: tuple[datetime, UUID] | None
    limit: int


def _cursor_key(settings: Settings) -> bytes:
    return hashlib.sha256(b"cursor:" + settings.session_secret.get_secret_value().encode()).digest()


def sign_token(payload: str, settings: Settings) -> str:
    """Opaque, HMAC-signed text so clients can't forge or tamper with list positions."""
    raw = payload.encode()
    sig = hmac.new(_cursor_key(settings), raw, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(raw + b"|" + sig).decode().rstrip("=")


def verify_token(token: str, settings: Settings) -> str:
    """Inverse of `sign_token`; 400 VALIDATION_FAILED on any tampering."""
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        payload, sig = raw[:-17], raw[-16:]
        expected = hmac.new(_cursor_key(settings), payload, hashlib.sha256).digest()[:16]
        if raw[-17:-16] != b"|" or not hmac.compare_digest(sig, expected):
            raise ValueError("bad signature")
        return payload.decode()
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, 400, "Invalid cursor") from exc


def encode_cursor(created_at: datetime, row_id: UUID, settings: Settings) -> str:
    """A signed `(created_at, id)` keyset position."""
    return sign_token(f"{created_at.isoformat()}|{row_id}", settings)


def decode_cursor(cursor: str, settings: Settings) -> tuple[datetime, UUID]:
    """Inverse of `encode_cursor`; 400 VALIDATION_FAILED on any tampering."""
    payload = verify_token(cursor, settings)
    try:
        created_at, row_id = payload.split("|")
        return datetime.fromisoformat(created_at), UUID(row_id)
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, 400, "Invalid cursor") from exc


def pagination(
    settings: AppSettings,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Pagination:
    """`?cursor=&limit=` (default 50, max 100) for list endpoints."""
    return Pagination(after=decode_cursor(cursor, settings) if cursor else None, limit=limit)


PaginationDep = Annotated[Pagination, Depends(pagination)]
