"""Redis-backed rate limits. Exceeding one raises 429 RATE_LIMITED with `Retry-After`."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass

import structlog
from redis.asyncio import Redis

from app.core import security
from app.core.errors import AppError, ErrorCode

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Limit:
    name: str
    limit: int
    window_s: int


LOGIN_PER_IP = Limit("login_ip", 5, 60)
LOGIN_PER_EMAIL = Limit("login_email", 5, 60)
UPLOADS_PER_USER = Limit("uploads", 30, 60)
SEARCH_PER_USER = Limit("search", 60, 60)
DEFAULT_PER_USER = Limit("default", 600, 60)
MAX_SSE_STREAMS_PER_USER = 5


def digest(value: str) -> str:
    """Short hash for identifiers (emails) used in Redis keys and logs."""
    return hashlib.sha256(value.encode()).hexdigest()[:24]


async def hit(redis: Redis, limit: Limit, key: str, cost: int = 1) -> int | None:
    """Count `cost` hits for `key`; return seconds until reset if over the limit, else None.

    shortcut: fixed window (allows up to 2x burst across a boundary); switch to a sliding
    window if that ever matters for abuse.
    """
    t = security.now()
    window = int(t // limit.window_s)
    rkey = f"rl:{limit.name}:{key}:{window}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incrby(rkey, cost)
        pipe.expire(rkey, limit.window_s + 1)
        count, _ = await pipe.execute()
    if int(count) > limit.limit:
        return max(1, math.ceil((window + 1) * limit.window_s - t))
    return None


async def enforce(redis: Redis, limit: Limit, key: str, cost: int = 1) -> None:
    """Raise 429 with Retry-After when `key` is over `limit`."""
    retry_after = await hit(redis, limit, key, cost)
    if retry_after is not None:
        log.warning("ratelimit.exceeded", limit=limit.name, retry_after=retry_after)
        raise AppError(
            ErrorCode.RATE_LIMITED,
            429,
            "Too many requests, slow down",
            headers={"Retry-After": str(retry_after)},
        )
