"""Happy path through the API: login -> me -> logout -> me is 401."""

from argon2 import PasswordHasher
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import API
from tests.factories import DEFAULT_PASSWORD, create_user


async def test_login_me_logout(client: AsyncClient, db: AsyncSession) -> None:
    user = await create_user(db, role="admin")
    r = await client.post(
        f"{API}/auth/login", json={"email": user.email, "password": DEFAULT_PASSWORD}
    )
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"id", "email", "role", "csrf_token"}  # no hash, no token
    assert (body["id"], body["email"], body["role"]) == (str(user.id), user.email, "admin")

    me = await client.get(f"{API}/auth/me")
    assert me.status_code == 200
    assert me.json() == body

    out = await client.post(f"{API}/auth/logout", headers={"X-CSRF-Token": body["csrf_token"]})
    assert out.status_code == 204
    after = await client.get(f"{API}/auth/me")
    assert after.status_code == 401
    assert after.json()["code"] == "UNAUTHENTICATED"


async def test_login_upgrades_weak_hash(client: AsyncClient, db: AsyncSession) -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(DEFAULT_PASSWORD)
    user = await create_user(db)
    user.password_hash = weak
    await db.flush()
    r = await client.post(
        f"{API}/auth/login", json={"email": user.email, "password": DEFAULT_PASSWORD}
    )
    assert r.status_code == 200
    await db.refresh(user)
    assert user.password_hash != weak and user.password_hash.startswith("$argon2id$")
    assert user.last_login_at is not None
