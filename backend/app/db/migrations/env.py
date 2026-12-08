"""Alembic environment. Runs as the migrator role and creates objects as docintel_owner."""

from __future__ import annotations

import logging
import os

from alembic import context
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import make_url

from app.db.models import Base

if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

target_metadata = Base.metadata


def _migrator_url() -> str:
    # Only the migrator URL is needed here, so the migrate container gets no other secret.
    raw = os.environ.get("MIGRATOR_DATABASE_URL")
    if not raw:
        raise RuntimeError("MIGRATOR_DATABASE_URL is not set")
    return make_url(raw).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def run_migrations_online() -> None:
    engine = create_engine(_migrator_url(), poolclass=pool.NullPool, hide_parameters=True)
    with engine.connect() as connection:
        # Tables belong to the NOLOGIN owner role, not to the login role that ran the migration.
        connection.execute(text("set role docintel_owner"))
        connection.execute(text("set lock_timeout = '10s'"))
        connection.commit()
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("offline migrations are not supported; run `make migrate`")
run_migrations_online()
