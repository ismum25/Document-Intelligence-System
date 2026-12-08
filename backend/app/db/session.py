"""Database connections: async pool for the API, small sync pool for workers and the CLI.

Rule: never hold a transaction open across an LLM or OCR call.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings

_async_engine: AsyncEngine | None = None
_async_sessions: async_sessionmaker[AsyncSession] | None = None
_sync_sessions: sessionmaker[Session] | None = None


# hide_parameters: DB errors otherwise embed bound values (emails, page text) in their message,
# and those messages reach the logs.
_API_POOL: dict[str, Any] = {
    "pool_size": 10,
    "max_overflow": 5,
    "pool_pre_ping": True,
    "pool_timeout": 10,
}


def make_async_engine(settings: Settings, **pool: Any) -> AsyncEngine:
    """API engine (asyncpg): 15 s statement timeout, parameters hidden from errors.

    `pool` overrides the default 10 + 5 overflow pool (tests pass `poolclass=NullPool`).
    """
    return create_async_engine(
        settings.async_database_url(),
        hide_parameters=True,
        **(pool or _API_POOL),
        connect_args={
            "timeout": 10,
            "server_settings": {
                "application_name": "api",
                "statement_timeout": "15000",
                "idle_in_transaction_session_timeout": "30000",
            },
        },
    )


def init_async_engine(settings: Settings) -> AsyncEngine:
    """Create the API pool (app startup)."""
    global _async_engine, _async_sessions
    _async_engine = make_async_engine(settings)
    _async_sessions = async_sessionmaker(_async_engine, expire_on_commit=False)
    return _async_engine


async def dispose_async_engine() -> None:
    """Close the API pool (app shutdown)."""
    global _async_engine, _async_sessions
    if _async_engine is not None:
        await _async_engine.dispose()
    _async_engine = None
    _async_sessions = None


async def get_async_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, rolled back if the handler doesn't commit."""
    if _async_sessions is None:
        raise RuntimeError("database engine not initialised (lifespan not run)")
    async with _async_sessions() as session:
        yield session


def make_sync_engine(settings: Settings, *, application_name: str = "worker") -> Engine:
    """Worker/CLI pool (psycopg): 2 connections per process, 60 s statement timeout."""
    return create_engine(
        settings.sync_database_url(),
        hide_parameters=True,
        pool_size=2,
        max_overflow=2,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 10,
            "application_name": application_name,
            "options": "-c statement_timeout=60000 -c idle_in_transaction_session_timeout=60000",
        },
    )


@contextmanager
def worker_session() -> Iterator[Session]:
    """A short-lived sync session; commit explicitly, anything else is rolled back."""
    global _sync_sessions
    if _sync_sessions is None:
        _sync_sessions = sessionmaker(make_sync_engine(get_settings()), expire_on_commit=False)
    with _sync_sessions() as session:
        yield session
