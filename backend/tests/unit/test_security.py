import threading
import time
from collections.abc import AsyncIterator, Callable
from uuid import uuid4

import anyio
import fakeredis
import pytest
from argon2 import PasswordHasher
from starlette.requests import Request

from app.core import security
from app.core.config import Settings
from app.core.errors import AppError
from tests.conftest import Clock

Make = Callable[..., Settings]


@pytest.fixture
async def fake_redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


# --- passwords ---------------------------------------------------------------------------


def test_hash_and_verify() -> None:
    hashed = security.hash_password("a long enough password")
    assert hashed.startswith("$argon2id$")
    assert security.verify_password(hashed, "a long enough password")
    assert not security.verify_password(hashed, "a long enough passwore")


@pytest.mark.parametrize("password", ["short", "x" * 257])
def test_hash_rejects_out_of_policy(password: str) -> None:
    with pytest.raises(ValueError, match="12-256"):
        security.hash_password(password)


def test_verify_never_raises() -> None:
    assert not security.verify_password("not-a-hash", "whatever password")
    hashed = security.hash_password("a long enough password")
    assert not security.verify_password(hashed, "x" * 10_000)  # over max: rejected before argon2


def test_needs_rehash_for_weaker_params() -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("a long enough password")
    assert security.needs_rehash(weak)
    assert not security.needs_rehash(security.hash_password("a long enough password"))


def test_dummy_hash_is_a_real_hash() -> None:
    assert security.dummy_hash().startswith("$argon2id$")
    assert security.dummy_hash() == security.dummy_hash()


def test_roles() -> None:
    assert security.has_role("admin", "reviewer")
    assert security.has_role("admin", "admin")
    assert security.has_role("reviewer", "reviewer")
    assert not security.has_role("reviewer", "admin")
    assert not security.has_role("intruder", "reviewer")


# --- sessions ----------------------------------------------------------------------------


async def test_session_roundtrip_stores_only_token_hash(
    fake_redis: fakeredis.FakeAsyncRedis, make_settings: Make
) -> None:
    settings = make_settings()
    user_id = uuid4()
    token, csrf = await security.create_session(fake_redis, user_id, "admin", settings)
    keys = await fake_redis.keys("*")
    assert len(keys) == 1
    assert token not in keys[0]
    assert token not in await fake_redis.get(keys[0])
    session = await security.load_session(fake_redis, token, settings)
    assert session is not None
    assert (session.user_id, session.role, session.csrf_token) == (user_id, "admin", csrf)


async def test_idle_timeout_slides(
    fake_redis: fakeredis.FakeAsyncRedis, make_settings: Make, clock: Clock
) -> None:
    settings = make_settings()
    token, _ = await security.create_session(fake_redis, uuid4(), "reviewer", settings)
    clock.advance(29 * 60)
    assert await security.load_session(fake_redis, token, settings) is not None  # slides
    clock.advance(29 * 60)
    assert await security.load_session(fake_redis, token, settings) is not None
    clock.advance(30 * 60)
    assert await security.load_session(fake_redis, token, settings) is None
    assert await fake_redis.keys("*") == []


async def test_absolute_timeout(
    fake_redis: fakeredis.FakeAsyncRedis, make_settings: Make, clock: Clock
) -> None:
    settings = make_settings()
    token, _ = await security.create_session(fake_redis, uuid4(), "reviewer", settings)
    for _ in range(12 * 3 - 1):  # active every 20 minutes for just under 12 hours
        clock.advance(20 * 60)
        assert await security.load_session(fake_redis, token, settings) is not None
    clock.advance(20 * 60)
    assert await security.load_session(fake_redis, token, settings) is None


async def test_destroy_and_garbage_tokens(
    fake_redis: fakeredis.FakeAsyncRedis, make_settings: Make
) -> None:
    settings = make_settings()
    token, _ = await security.create_session(fake_redis, uuid4(), "reviewer", settings)
    await security.destroy_session(fake_redis, token)
    assert await security.load_session(fake_redis, token, settings) is None
    for junk in ["", "short", "a" * 5000, "../../etc/passwd", "x" * 43 + ";"]:
        assert await security.load_session(fake_redis, junk, settings) is None


# --- CSRF --------------------------------------------------------------------------------


def _request(method: str, headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": method, "headers": raw, "path": "/"})


def _session() -> security.SessionData:
    return security.SessionData(uuid4(), "reviewer", 0.0, 0.0, "the-csrf-token")


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://localhost"},
        {"Origin": "https://localhost", "X-CSRF-Token": "wrong"},
        {"Origin": "https://evil.example", "X-CSRF-Token": "the-csrf-token"},
        {"X-CSRF-Token": "the-csrf-token"},
    ],
)
def test_verify_csrf_rejects(make_settings: Make, headers: dict[str, str]) -> None:
    with pytest.raises(AppError) as exc:
        security.verify_csrf(_request("POST", headers), _session(), make_settings())
    assert exc.value.http_status == 403


def test_verify_csrf_accepts_and_skips_safe_methods(make_settings: Make) -> None:
    settings = make_settings()
    good = {"Origin": "https://localhost", "X-CSRF-Token": "the-csrf-token"}
    security.verify_csrf(_request("DELETE", good), _session(), settings)
    security.verify_csrf(_request("GET", {}), _session(), settings)


# --- argon2 concurrency (memory DoS guard) -----------------------------------------------


@pytest.fixture
def fresh_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "_argon2_limiter", None)


async def test_argon2_concurrency_is_capped(fresh_limiter: None) -> None:
    active = peak = 0
    lock = threading.Lock()

    def slow_hash() -> str:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return "ok"

    async with anyio.create_task_group() as tg:
        for _ in range(8):
            tg.start_soon(security.run_argon2, slow_hash)
    assert peak == security.ARGON2_SLOTS


async def test_argon2_busy_gives_503(fresh_limiter: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "ARGON2_WAIT_S", 0.05)
    release = threading.Event()

    def blocked() -> None:
        release.wait(5)

    async with anyio.create_task_group() as tg:
        for _ in range(security.ARGON2_SLOTS):
            tg.start_soon(security.run_argon2, blocked)
        await anyio.sleep(0.02)  # both slots taken
        with pytest.raises(AppError) as exc:
            await security.run_argon2(lambda: None)
        release.set()
    assert exc.value.http_status == 503
    assert exc.value.headers["Retry-After"] == "5"


def test_verify_login_uses_dummy_hash_without_user() -> None:
    assert not security.verify_login(None, "whatever password")
    hashed = security.hash_password("a long enough password")
    assert security.verify_login(hashed, "a long enough password")


async def test_session_deleted_mid_request_is_not_resurrected(
    fake_redis: fakeredis.FakeAsyncRedis, make_settings: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings()
    token, _ = await security.create_session(fake_redis, uuid4(), "reviewer", settings)
    real_get = fake_redis.get

    async def get_then_logout(key: str) -> str | None:
        raw = await real_get(key)
        await fake_redis.delete(key)  # a logout lands between our GET and SET
        return raw

    monkeypatch.setattr(fake_redis, "get", get_then_logout)
    assert await security.load_session(fake_redis, token, settings) is None
    assert await fake_redis.keys("*") == []
