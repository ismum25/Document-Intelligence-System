"""Login, logout and the current user."""

from __future__ import annotations

import ipaddress
from datetime import timedelta
from uuid import UUID

import structlog
from fastapi import APIRouter, Request, Response
from sqlalchemy import case, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import API_PREFIX
from app.api.deps import AppSettings, AuthUser, DbSession, RedisClient
from app.core import ratelimit
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.security import (
    SESSION_COOKIE,
    Role,
    clear_session_cookie,
    create_session,
    destroy_session,
    hash_password,
    needs_rehash,
    run_argon2,
    set_session_cookie,
    utcnow,
    verify_login,
)
from app.db.models import AuthEvent, User
from app.schemas.auth import LoginRequest, MeResponse

log = structlog.get_logger(__name__)
router = APIRouter(prefix=f"{API_PREFIX}/auth", tags=["auth"])

INVALID_LOGIN = "Invalid email or password"


def _client_ip(request: Request) -> str | None:
    # Uvicorn rewrites client from X-Forwarded-For only for Caddy (FORWARDED_ALLOW_IPS).
    host = request.client.host if request.client else None
    try:
        return str(ipaddress.ip_address(host)) if host else None
    except ValueError:
        return None


async def _audit(
    db: AsyncSession,
    event: str,
    request: Request,
    *,
    user_id: UUID | None = None,
    email: str | None = None,
) -> None:
    await db.execute(
        insert(AuthEvent).values(
            user_id=user_id,
            email_attempted=email,
            event=event,
            ip=_client_ip(request),
            user_agent=(request.headers.get("user-agent") or "")[:512] or None,
        )
    )


async def _record_failure(
    db: AsyncSession, request: Request, user: User | None, email: str, settings: Settings
) -> str:
    """Count the failure, lock at the threshold, audit. Returns the reason (for logs only)."""
    await _audit(db, "login_failed", request, user_id=user.id if user else None, email=email)
    if user is None:
        return "unknown_email"
    t = utcnow()
    if user.locked_until is not None and user.locked_until > t:
        return "locked"
    if not user.is_active:
        return "inactive"
    attempts = User.failed_logins + 1
    reached = attempts >= settings.login_lockout_threshold
    failed_logins = (
        await db.execute(
            update(User)
            .where(User.id == user.id)
            .values(
                failed_logins=case((reached, 0), else_=attempts),
                locked_until=case(
                    (reached, t + timedelta(minutes=settings.login_lockout_minutes)),
                    else_=User.locked_until,
                ),
            )
            .returning(User.failed_logins)
        )
    ).scalar_one()
    if failed_logins == 0:  # the counter only resets to 0 when this failure locked the account
        await _audit(db, "locked", request, user_id=user.id, email=email)
        log.warning("auth.account_locked", user_id=str(user.id))
        return "bad_password_locked"
    return "bad_password"


@router.post("/login", response_model=MeResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    redis: RedisClient,
    settings: AppSettings,
) -> MeResponse:
    """Sign in. Every failure gets the same 401 and roughly the same amount of work."""
    email = body.email  # normalised by LoginRequest
    ip = _client_ip(request)
    email_hash = ratelimit.digest(email)
    await ratelimit.enforce(redis, ratelimit.LOGIN_PER_IP, ip or "unknown")
    await ratelimit.enforce(redis, ratelimit.LOGIN_PER_EMAIL, email_hash)

    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    # Unknown emails still pay for an argon2 verify, so timing doesn't reveal which exist.
    stored_hash = user.password_hash if user is not None else None
    password_ok = await run_argon2(verify_login, stored_hash, body.password)
    usable = (
        user is not None
        and user.is_active
        and (user.locked_until is None or user.locked_until <= utcnow())
    )
    if user is None or not (password_ok and usable):
        reason = await _record_failure(db, request, user, email, settings)
        await db.commit()
        log.info("auth.login_failed", email_hash=email_hash, ip=ip, reason=reason)
        raise AppError(ErrorCode.UNAUTHENTICATED, 401, INVALID_LOGIN)

    values: dict[str, object] = {
        "failed_logins": 0,
        "locked_until": None,
        "last_login_at": utcnow(),
    }
    if needs_rehash(user.password_hash):
        values["password_hash"] = await run_argon2(hash_password, body.password)
    await db.execute(update(User).where(User.id == user.id).values(**values))
    await _audit(db, "login_ok", request, user_id=user.id, email=email)
    await db.commit()

    # Session fixation: whatever session the browser had is dropped and a new one issued.
    old_token = request.cookies.get(SESSION_COOKIE)
    if old_token:
        await destroy_session(redis, old_token)
    role: Role = "admin" if user.role == "admin" else "reviewer"
    token, csrf_token = await create_session(redis, user.id, role, settings)
    set_session_cookie(response, token, settings)
    log.info("auth.login_ok", user_id=str(user.id), email_hash=email_hash, ip=ip)
    return MeResponse(id=user.id, email=user.email, role=role, csrf_token=csrf_token)


@router.post("/logout", status_code=204)
async def logout(user: AuthUser, request: Request, db: DbSession, redis: RedisClient) -> Response:
    """Destroy the session server-side and clear the cookie."""
    await destroy_session(redis, user.token)
    await _audit(db, "logout", request, user_id=user.id)
    await db.commit()
    log.info("auth.logout", user_id=str(user.id))
    response = Response(status_code=204)
    clear_session_cookie(response)
    return response


@router.get("/me", response_model=MeResponse)
async def me(user: AuthUser, db: DbSession) -> MeResponse:
    """The signed-in user and the CSRF token to send on unsafe requests."""
    row = await db.get(User, user.id)
    if row is None or not row.is_active:
        raise AppError(ErrorCode.UNAUTHENTICATED, 401, "Not signed in")
    return MeResponse(
        id=row.id, email=row.email, role=user.role, csrf_token=user.session.csrf_token
    )
