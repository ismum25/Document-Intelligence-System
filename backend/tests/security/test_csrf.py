"""Unsafe methods need the session's CSRF token in X-CSRF-Token and our exact Origin."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import API, ORIGIN, LoggedIn
from tests.factories import DEFAULT_PASSWORD, create_user

LOGOUT = f"{API}/auth/logout"


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no token
        {"X-CSRF-Token": "not-the-token"},  # wrong token
        {"X-CSRF-Token": ""},  # empty token
    ],
)
async def test_missing_or_wrong_token_is_403(reviewer: LoggedIn, headers: dict[str, str]) -> None:
    r = await reviewer.client.post(LOGOUT, headers=headers)
    assert r.status_code == 403
    assert r.json()["code"] == "FORBIDDEN"
    assert (await reviewer.client.get(f"{API}/auth/me")).status_code == 200  # still logged in


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost", "null", ""])
async def test_foreign_origin_is_403_even_with_token(reviewer: LoggedIn, origin: str) -> None:
    r = await reviewer.client.post(
        LOGOUT, headers={"X-CSRF-Token": reviewer.csrf, "Origin": origin}
    )
    assert r.status_code == 403


async def test_missing_origin_is_403(reviewer: LoggedIn) -> None:
    del reviewer.client.headers["Origin"]
    r = await reviewer.client.post(LOGOUT, headers={"X-CSRF-Token": reviewer.csrf})
    assert r.status_code == 403


async def test_token_from_another_session_is_403(reviewer: LoggedIn, admin: LoggedIn) -> None:
    r = await reviewer.client.post(LOGOUT, headers={"X-CSRF-Token": admin.csrf})
    assert r.status_code == 403


async def test_correct_request_passes(reviewer: LoggedIn) -> None:
    r = await reviewer.client.post(
        LOGOUT, headers={"X-CSRF-Token": reviewer.csrf, "Origin": ORIGIN}
    )
    assert r.status_code == 204


async def test_login_csrf_blocked_by_origin(client: AsyncClient, db: AsyncSession) -> None:
    user = await create_user(db)
    r = await client.post(
        f"{API}/auth/login",
        json={"email": user.email, "password": DEFAULT_PASSWORD},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert "set-cookie" not in r.headers


async def test_safe_methods_need_no_token(reviewer: LoggedIn) -> None:
    assert (await reviewer.client.get(f"{API}/auth/me")).status_code == 200
