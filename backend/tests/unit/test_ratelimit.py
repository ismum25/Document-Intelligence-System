import fakeredis
import pytest

from app.core import ratelimit
from app.core.errors import AppError, ErrorCode
from tests.conftest import Clock

LIMIT = ratelimit.Limit("test", 3, 60)


async def test_allows_up_to_limit_then_429_with_retry_after(clock: Clock) -> None:
    clock.t = 60 * 16_667 + 20.0  # 20 s into a 60 s window
    redis = fakeredis.FakeAsyncRedis()
    for _ in range(3):
        await ratelimit.enforce(redis, LIMIT, "k")
    with pytest.raises(AppError) as exc:
        await ratelimit.enforce(redis, LIMIT, "k")
    assert exc.value.code is ErrorCode.RATE_LIMITED
    assert exc.value.http_status == 429
    assert exc.value.headers["Retry-After"] == "40"


async def test_keys_are_independent_and_windows_reset(clock: Clock) -> None:
    redis = fakeredis.FakeAsyncRedis()
    for _ in range(3):
        await ratelimit.enforce(redis, LIMIT, "a")
    await ratelimit.enforce(redis, LIMIT, "b")  # other key unaffected
    assert await ratelimit.hit(redis, LIMIT, "a") is not None
    clock.advance(60)
    assert await ratelimit.hit(redis, LIMIT, "a") is None


def test_digest_hides_the_identifier() -> None:
    assert "alice" not in ratelimit.digest("alice@example.com")
    assert ratelimit.digest("a@b.c") == ratelimit.digest("a@b.c")
