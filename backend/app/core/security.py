"""Passwords (argon2id), opaque server-side sessions in Redis, CSRF and Origin checks, roles."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import cache
from typing import Literal, cast
from uuid import UUID

import anyio
import structlog
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from redis.asyncio import Redis
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode, problem_response

log = structlog.get_logger(__name__)

Role = Literal["reviewer", "admin"]
ROLE_RANK: dict[str, int] = {"reviewer": 1, "admin": 2}

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SESSION_COOKIE = "__Host-session"
CSRF_HEADER = "X-CSRF-Token"
PASSWORD_MIN = 12
PASSWORD_MAX = 256  # argon2 cost is per byte; an unbounded password is a hashing DoS

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]{40,64}$")
_hasher = PasswordHasher()  # argon2id, RFC 9106 low-memory profile (t=3, m=64 MiB, p=4)

# Each argon2 call allocates 64 MiB. Two at a time keeps the API (512 MiB limit, ~70 MiB
# baseline) far from OOM however many logins arrive; the rest wait briefly, then get 503.
ARGON2_SLOTS = 2
ARGON2_WAIT_S = 5.0
_argon2_limiter: anyio.CapacityLimiter | None = None


def now() -> float:
    """Wall clock in seconds. Tests monkeypatch this to freeze or move time."""
    return time.time()


def utcnow() -> datetime:
    """`now()` as an aware UTC datetime."""
    return datetime.fromtimestamp(now(), tz=UTC)


# --- passwords ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """argon2id hash. Raises ValueError outside the 12..256 character policy."""
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise ValueError(f"password must be {PASSWORD_MIN}-{PASSWORD_MAX} characters")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Constant-time check; False for a wrong password, an over-long one or a malformed hash."""
    if len(password) > PASSWORD_MAX:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """True when the hash was made with weaker parameters than the current ones."""
    return _hasher.check_needs_rehash(password_hash)


@cache
def dummy_hash() -> str:
    """A real hash to verify against for unknown emails, so timing doesn't reveal which exist."""
    return _hasher.hash(secrets.token_urlsafe(24))


def verify_login(password_hash: str | None, password: str) -> bool:
    """verify_password, using the dummy hash when there's no user (same work either way)."""
    return verify_password(password_hash or dummy_hash(), password)


async def run_argon2[T](fn: Callable[..., T], *args: object) -> T:
    """Run an argon2 call in a worker thread, at most ARGON2_SLOTS at once.

    Waiting longer than ARGON2_WAIT_S for a slot gives 503 QUEUE_FULL with Retry-After
    instead of an unbounded queue (each waiting request holds a connection).
    """
    global _argon2_limiter
    if _argon2_limiter is None:  # created lazily: a limiter needs a running event loop
        _argon2_limiter = anyio.CapacityLimiter(ARGON2_SLOTS)
    limiter = _argon2_limiter
    try:
        with anyio.fail_after(ARGON2_WAIT_S):
            await limiter.acquire()
    except TimeoutError:
        log.warning("auth.argon2_busy", slots=ARGON2_SLOTS)
        raise AppError(
            ErrorCode.QUEUE_FULL, 503, "Server is busy, try again", headers={"Retry-After": "5"}
        ) from None
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    finally:
        limiter.release()


# --- sessions ----------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionData:
    user_id: UUID
    role: Role
    created_at: float
    last_seen: float
    csrf_token: str

    def to_json(self) -> str:
        return json.dumps({**asdict(self), "user_id": str(self.user_id)})

    @classmethod
    def from_json(cls, raw: str) -> SessionData:
        data = json.loads(raw)
        return cls(
            user_id=UUID(data["user_id"]),
            role=cast(Role, data["role"]),
            created_at=float(data["created_at"]),
            last_seen=float(data["last_seen"]),
            csrf_token=str(data["csrf_token"]),
        )


def _session_key(token: str) -> str:
    # Only the hash is stored, so a Redis dump yields no usable session tokens.
    return "session:" + hashlib.sha256(token.encode()).hexdigest()


async def create_session(
    redis: Redis, user_id: UUID, role: Role, settings: Settings
) -> tuple[str, str]:
    """Issue a new opaque session: `(token, csrf_token)`; only the token goes in a cookie."""
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    t = now()
    data = SessionData(user_id=user_id, role=role, created_at=t, last_seen=t, csrf_token=csrf_token)
    await redis.set(_session_key(token), data.to_json(), ex=settings.session_idle_minutes * 60)
    return token, csrf_token


async def load_session(redis: Redis, token: str, settings: Settings) -> SessionData | None:
    """The live session for `token`, or None. Enforces idle and absolute timeouts, slides idle."""
    if not _TOKEN_RE.fullmatch(token):
        return None
    key = _session_key(token)
    raw = await redis.get(key)
    if raw is None:
        return None
    session = SessionData.from_json(raw)
    t = now()
    idle_s = settings.session_idle_minutes * 60
    absolute_s = settings.session_absolute_hours * 3600
    if t - session.created_at >= absolute_s or t - session.last_seen >= idle_s:
        await redis.delete(key)
        return None
    refreshed = SessionData(
        user_id=session.user_id,
        role=session.role,
        created_at=session.created_at,
        last_seen=t,
        csrf_token=session.csrf_token,
    )
    ttl = max(1, int(min(idle_s, absolute_s - (t - session.created_at))))
    # xx=True: never resurrect a session that logout deleted a moment ago.
    if not await redis.set(key, refreshed.to_json(), ex=ttl, xx=True):
        return None
    return refreshed


async def destroy_session(redis: Redis, token: str) -> None:
    """Server-side logout: the token stops working immediately."""
    await redis.delete(_session_key(token))


def set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    """`__Host-` prefix: Secure, Path=/ and no Domain are mandatory, so subdomains can't set it."""
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_absolute_hours * 3600,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    """Expire the session cookie in the browser."""
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")


# --- CSRF and Origin ---------------------------------------------------------------------


def origin_allowed(headers: Headers, public_origin: str) -> bool:
    """The request's Origin header must be exactly our public origin."""
    origin = headers.get("origin")
    return origin is not None and hmac.compare_digest(origin.encode(), public_origin.encode())


def verify_csrf(request: Request, session: SessionData, settings: Settings) -> None:
    """For unsafe methods: `X-CSRF-Token` must equal the session's token, and Origin must match."""
    if request.method not in UNSAFE_METHODS:
        return
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent or not hmac.compare_digest(sent.encode(), session.csrf_token.encode()):
        log.warning("csrf.token_rejected", method=request.method)
        raise AppError(ErrorCode.FORBIDDEN, 403, "CSRF token missing or invalid")
    if not origin_allowed(request.headers, settings.public_origin):
        raise AppError(ErrorCode.FORBIDDEN, 403, "Cross-origin request blocked")


class OriginGuardMiddleware:
    """Rejects every unsafe-method request whose Origin isn't PUBLIC_ORIGIN (covers login too)."""

    def __init__(self, app: ASGIApp, public_origin: str) -> None:
        self.app = app
        self.public_origin = public_origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in UNSAFE_METHODS:
            headers = Headers(scope=scope)
            if not origin_allowed(headers, self.public_origin):
                log.warning("csrf.origin_rejected", origin=headers.get("origin"))
                response = problem_response(
                    403, ErrorCode.FORBIDDEN, "Cross-origin request blocked"
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def has_role(role: str, required: Role) -> bool:
    """Admins can do everything reviewers can."""
    return ROLE_RANK.get(role, 0) >= ROLE_RANK[required]
