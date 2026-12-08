"""Sessions: cookie flags, fixation, logout, timeouts, lockout, rate limits, no user enumeration."""

from typing import Any

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.security import SESSION_COOKIE
from app.db.models import AuthEvent
from tests.conftest import API, Clock, LoggedIn, login
from tests.factories import DEFAULT_PASSWORD, create_user

# http.cookiejar files host-only cookies for "localhost" under "localhost.local".
JAR_DOMAIN = "localhost.local"
LOGIN = f"{API}/auth/login"
ME = f"{API}/auth/me"


async def _events(db: AsyncSession, user_id: Any) -> list[str]:
    rows = await db.scalars(
        select(AuthEvent.event).where(AuthEvent.user_id == user_id).order_by(AuthEvent.id)
    )
    return list(rows)


async def test_cookie_flags(client: AsyncClient, db: AsyncSession) -> None:
    user = await create_user(db)
    r = await client.post(LOGIN, json={"email": user.email, "password": DEFAULT_PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    lowered = cookie.lower()
    for flag in ("secure", "httponly", "samesite=lax", "path=/"):
        assert flag in lowered
    assert "domain=" not in lowered  # __Host- cookies must not set Domain
    assert len(r.cookies[SESSION_COOKIE]) >= 43  # 256-bit token


async def test_login_rotates_session_fixation(client: AsyncClient, db: AsyncSession) -> None:
    first, second = await create_user(db), await create_user(db)
    await login(client, first.email)
    old_token = client.cookies[SESSION_COOKIE]
    await login(client, second.email)
    new_token = client.cookies[SESSION_COOKIE]
    assert new_token != old_token
    client.cookies.set(SESSION_COOKIE, old_token, domain=JAR_DOMAIN)
    assert (await client.get(ME)).status_code == 401  # the old session is gone server-side


async def test_attacker_planted_cookie_is_replaced(client: AsyncClient, db: AsyncSession) -> None:
    user = await create_user(db)
    planted = "A" * 43
    client.cookies.set(SESSION_COOKIE, planted, domain=JAR_DOMAIN)
    await login(client, user.email)
    assert client.cookies[SESSION_COOKIE] != planted


async def test_logout_invalidates_server_side(reviewer: LoggedIn, db: AsyncSession) -> None:
    c = reviewer.client
    token = c.cookies[SESSION_COOKIE]
    r = await c.post(f"{API}/auth/logout", headers={"X-CSRF-Token": reviewer.csrf})
    assert r.status_code == 204
    assert "max-age=0" in r.headers["set-cookie"].lower()
    c.cookies.set(SESSION_COOKIE, token, domain=JAR_DOMAIN)  # replay the stolen cookie
    assert (await c.get(ME)).status_code == 401
    assert await _events(db, reviewer.user.id) == ["login_ok", "logout"]


async def test_idle_and_absolute_timeouts(
    client: AsyncClient, db: AsyncSession, clock: Clock
) -> None:
    user = await create_user(db)
    await login(client, user.email)
    clock.advance(29 * 60)
    assert (await client.get(ME)).status_code == 200  # activity slides the idle timeout
    clock.advance(31 * 60)
    assert (await client.get(ME)).status_code == 401  # idle for 31 minutes

    await login(client, user.email)
    for _ in range(35):  # active every 20 minutes for 11h40m
        clock.advance(20 * 60)
        assert (await client.get(ME)).status_code == 200
    clock.advance(20 * 60)
    assert (await client.get(ME)).status_code == 401  # 12 h absolute lifetime


async def test_lockout_after_ten_failures(
    client: AsyncClient, db: AsyncSession, clock: Clock
) -> None:
    user = await create_user(db)
    for _ in range(10):
        clock.advance(61)  # stay under the per-minute login rate limit
        r = await client.post(LOGIN, json={"email": user.email, "password": "wrong password!"})
        assert r.status_code == 401
    clock.advance(61)
    r = await client.post(LOGIN, json={"email": user.email, "password": DEFAULT_PASSWORD})
    assert r.status_code == 401  # locked: even the right password fails, same generic error
    assert r.json()["detail"] == "Invalid email or password"
    events = await _events(db, user.id)
    assert events.count("locked") == 1
    assert events.count("login_failed") == 11

    clock.advance(15 * 60)
    r = await client.post(LOGIN, json={"email": user.email, "password": DEFAULT_PASSWORD})
    assert r.status_code == 200
    await db.refresh(user)
    assert user.failed_logins == 0 and user.locked_until is None


async def test_login_rate_limited_per_ip_and_email(
    client: AsyncClient, db: AsyncSession, redis: Redis
) -> None:
    user = await create_user(db)
    for _ in range(5):
        await client.post(LOGIN, json={"email": user.email, "password": "nope nope nope"})
    r = await client.post(LOGIN, json={"email": user.email, "password": DEFAULT_PASSWORD})
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0
    assert r.json()["code"] == "RATE_LIMITED"

    async def new_ip() -> None:  # simulate requests arriving from a fresh IP
        for key in await redis.keys("rl:login_ip:*"):
            await redis.delete(key)

    await redis.flushdb()
    for i in range(5):  # one email from "many IPs" is still capped by the per-email limit
        await new_ip()
        await client.post(LOGIN, json={"email": user.email, "password": f"guess {i} guess"})
    await new_ip()
    r = await client.post(LOGIN, json={"email": user.email, "password": DEFAULT_PASSWORD})
    assert r.status_code == 429


async def test_unknown_email_same_response_and_same_work(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await create_user(db)
    calls: list[str] = []
    real_verify = security.verify_password

    def spy(password_hash: str, password: str) -> bool:
        calls.append(password_hash)
        return real_verify(password_hash, password)

    monkeypatch.setattr(security, "verify_password", spy)
    unknown = await client.post(LOGIN, json={"email": "nobody@example.com", "password": "x" * 12})
    wrong = await client.post(LOGIN, json={"email": user.email, "password": "x" * 12})
    assert unknown.status_code == wrong.status_code == 401
    strip = ("request_id",)
    assert {k: v for k, v in unknown.json().items() if k not in strip} == {
        k: v for k, v in wrong.json().items() if k not in strip
    }
    assert len(calls) == 2 and all(h.startswith("$argon2id$") for h in calls)  # argon2 both times
    unknown_events = await db.scalars(
        select(AuthEvent).where(AuthEvent.email_attempted == "nobody@example.com")
    )
    assert [(e.event, e.user_id) for e in unknown_events] == [("login_failed", None)]


async def test_inactive_user_cannot_log_in(client: AsyncClient, db: AsyncSession) -> None:
    user = await create_user(db, is_active=False)
    r = await client.post(LOGIN, json={"email": user.email, "password": DEFAULT_PASSWORD})
    assert r.status_code == 401
    assert r.json()["detail"] == "Invalid email or password"


async def test_email_is_case_insensitive(client: AsyncClient, db: AsyncSession) -> None:
    user = await create_user(db, email="Mixed.Case@Example.com")
    r = await client.post(
        LOGIN, json={"email": "  mixed.case@EXAMPLE.com ", "password": DEFAULT_PASSWORD}
    )
    assert r.status_code == 200
    assert r.json()["id"] == str(user.id)
