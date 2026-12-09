"""Circuit breaker in Redis, shared by every worker: skip a provider during an outage.

closed    : failures are counted in a window; at `threshold` the breaker opens
open      : the `open` key (TTL = cooldown) says "skip this provider"
half-open : once it expires, one caller wins `SET NX probe`; success closes, failure re-opens
"""

from __future__ import annotations

import structlog
from redis import Redis

log = structlog.get_logger(__name__)

PROBE_TTL_S = 120  # a probe that never reports back frees the slot after this


class CircuitBreaker:
    def __init__(
        self,
        redis: Redis,
        name: str,
        threshold: int = 5,
        window_s: int = 60,
        cooldown_s: int = 180,
    ) -> None:
        self.redis = redis
        self.name = name
        self.threshold = threshold
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        prefix = f"circuit:{name}"
        self.fails_key, self.open_key = f"{prefix}:fails", f"{prefix}:open"
        self.tripped_key, self.probe_key = f"{prefix}:tripped", f"{prefix}:probe"

    def allow(self) -> bool:
        """May this caller use the provider now?"""
        if self.redis.exists(self.open_key):
            return False
        if self.redis.exists(self.tripped_key):  # half-open: a single probe goes through
            return bool(self.redis.set(self.probe_key, 1, nx=True, ex=PROBE_TTL_S))
        return True

    def record_success(self) -> None:
        if self.redis.delete(self.tripped_key):
            log.info("circuit.closed", provider=self.name)
        self.redis.delete(self.fails_key, self.probe_key, self.open_key)

    def record_failure(self) -> None:
        if self.redis.exists(self.tripped_key):  # the probe failed
            self._open()
            return
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.incr(self.fails_key)
            pipe.expire(self.fails_key, self.window_s, nx=True)
            count, _ = pipe.execute()
        if int(count) >= self.threshold:
            self._open()

    def _open(self) -> None:
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(self.open_key, 1, ex=self.cooldown_s)
            pipe.set(self.tripped_key, 1, ex=self.cooldown_s * 10)
            pipe.delete(self.fails_key, self.probe_key)
            pipe.execute()
        log.warning("circuit.opened", provider=self.name, cooldown_s=self.cooldown_s)
