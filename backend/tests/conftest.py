"""Test harness.

- Unit tests (tests/unit) need nothing running: they build Settings with `make_settings` and use
  fakeredis. Run them locally with `uv run pytest tests/unit`.
- Integration and security tests need the Postgres + Redis from docker-compose.test.yml
  (`make test`). The schema is migrated once per session as the migrator role; each test runs
  inside a transaction (connected as the DML-only app role) that is rolled back afterwards.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core import security
from app.core.config import Settings
from app.db.models import Batch, Document, User
from app.db.session import get_async_session, make_async_engine, worker_session
from app.main import create_app
from app.storage import LocalStorage, get_storage
from tests.factories import DEFAULT_PASSWORD, create_user

BACKEND_DIR = Path(__file__).resolve().parent.parent
ORIGIN = "https://localhost"
API = "/api/v1"

_BASE_SETTINGS: dict[str, Any] = {
    "env": "test",
    "public_origin": ORIGIN,
    "database_url": "postgresql://docintel_app:pw@localhost:5432/docintel",
    "redis_url": "redis://docintel:pw@localhost:6379/0",
    "session_secret": "unit-test-session-secret-0123456789abcdefghijk",
    "log_format": "console",
}


@pytest.fixture
def make_settings() -> Callable[..., Settings]:
    """Settings independent of the environment; pass overrides as keyword arguments."""

    def build(**overrides: Any) -> Settings:
        return Settings(**{**_BASE_SETTINGS, **overrides})

    return build


@dataclass
class Clock:
    """A controllable clock for session timeouts, lockout and rate-limit windows."""

    t: float = field(default_factory=time.time)

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    frozen = Clock()
    monkeypatch.setattr(security, "now", frozen.now)
    return frozen


# --- integration fixtures (Postgres + Redis from docker-compose.test.yml) ------------------


@pytest.fixture(scope="session")
def env_settings() -> Settings:
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("needs Postgres + Redis: run `make test`")
    return Settings()


@pytest.fixture(scope="session")
def migrated(env_settings: Settings) -> None:
    from alembic import command
    from alembic.config import Config

    command.upgrade(Config(str(BACKEND_DIR / "alembic.ini")), "head")


@pytest.fixture(scope="session")
async def engine(env_settings: Settings, migrated: None) -> AsyncIterator[AsyncEngine]:
    eng = make_async_engine(env_settings, poolclass=NullPool)  # same config as the API
    yield eng
    await eng.dispose()


@pytest.fixture
async def db(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose commits are savepoints inside one transaction that is rolled back."""
    async with engine.connect() as conn:
        outer = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()
            await outer.rollback()


@pytest.fixture
async def redis(env_settings: Settings) -> AsyncIterator[Redis]:
    client = Redis.from_url(env_settings.redis_url.get_secret_value(), decode_responses=True)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
def app(env_settings: Settings, db: AsyncSession, redis: Redis) -> FastAPI:
    application = create_app(env_settings)
    application.state.redis = redis

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db

    application.dependency_overrides[get_async_session] = _db
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """An anonymous same-origin browser."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as c:
        yield c


@dataclass
class LoggedIn:
    client: AsyncClient
    user: User
    csrf: str


async def login(client: AsyncClient, email: str, password: str = DEFAULT_PASSWORD) -> str:
    """Log `client` in and return the CSRF token."""
    response = await client.post(f"{API}/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    csrf: str = response.json()["csrf_token"]
    return csrf


async def _logged_in(app: FastAPI, db: AsyncSession, role: str) -> AsyncIterator[LoggedIn]:
    user = await create_user(db, role=role)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as c:
        csrf = await login(c, user.email)
        yield LoggedIn(client=c, user=user, csrf=csrf)


@pytest.fixture
async def reviewer(app: FastAPI, db: AsyncSession) -> AsyncIterator[LoggedIn]:
    async for logged_in in _logged_in(app, db, "reviewer"):
        yield logged_in


@pytest.fixture
async def admin(app: FastAPI, db: AsyncSession) -> AsyncIterator[LoggedIn]:
    async for logged_in in _logged_in(app, db, "admin"):
        yield logged_in


# --- worker-side helpers: committed rows, stored files, tasks run inline -------------------

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def wsession(env_settings: Settings, migrated: None) -> Iterator[Session]:
    """A committing sync session (what workers use). Rows persist in the throwaway test DB."""
    with worker_session() as session:
        yield session


@pytest.fixture
def storage(env_settings: Settings) -> LocalStorage:
    return get_storage(env_settings.storage_root)


@dataclass
class StoredDoc:
    id: UUID
    batch_id: UUID
    user_id: UUID
    storage_key: str


@pytest.fixture
def stored_doc(wsession: Session, storage: LocalStorage) -> Callable[..., StoredDoc]:
    """Store a fixture file and create a committed user, batch and queued document for it."""

    def make(
        name: str, *, kind: str = "pdf", mime: str = "application/pdf", **kw: Any
    ) -> StoredDoc:
        with (FIXTURES / name).open("rb") as fh:  # an absolute `name` overrides FIXTURES
            obj = storage.save_stream(fh, 50 * 1024 * 1024)
        user = User(email=f"w-{uuid4().hex[:8]}@example.com", password_hash="x", role="reviewer")
        wsession.add(user)
        wsession.flush()
        batch = Batch(created_by=user.id)
        wsession.add(batch)
        wsession.flush()
        doc = Document(
            batch_id=batch.id,
            original_filename=name,
            detected_type=kind,
            mime_type=mime,
            size_bytes=obj.size,
            sha256=obj.sha256,
            storage_key=obj.key,
            **kw,
        )
        wsession.add(doc)
        wsession.commit()
        return StoredDoc(id=doc.id, batch_id=batch.id, user_id=user.id, storage_key=obj.key)

    return make


@pytest.fixture
def inline_tasks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
    """Run enqueued Celery tasks synchronously, in order; returns the (name, args) log."""
    from app.api.routes import documents as documents_routes
    from app.api.routes import jobs as jobs_routes
    from app.services import uploads
    from app.workers import tasks

    sent: list[tuple[str, tuple[Any, ...]]] = []
    pending: list[tuple[str, tuple[Any, ...]]] = []
    running = False

    def run(name: str, *args: Any) -> None:
        nonlocal running
        sent.append((name, args))
        pending.append((name, args))
        if running:  # depth-first would recurse; queue it like a broker does
            return
        running = True
        try:
            while pending:
                task_name, task_args = pending.pop(0)
                getattr(tasks, task_name).apply(args=list(task_args)).get()
        finally:
            running = False

    for module in (tasks, uploads, documents_routes, jobs_routes):
        monkeypatch.setattr(module, "enqueue", run)
    return sent


@pytest.fixture
def sent_tasks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
    """Record enqueued tasks without running them (API tests)."""
    from app.api.routes import documents as documents_routes
    from app.api.routes import jobs as jobs_routes
    from app.services import uploads

    sent: list[tuple[str, tuple[Any, ...]]] = []

    def record(name: str, *args: Any) -> None:
        sent.append((name, args))

    for module in (uploads, documents_routes, jobs_routes):
        monkeypatch.setattr(module, "enqueue", record)
    return sent
