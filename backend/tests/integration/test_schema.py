"""Migration 0001: full schema, constraints, indexes, ownership and least-privilege grants."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.models import Base
from tests.factories import (
    create_document,
    create_invoice,
    create_line_item,
    create_page,
)

TABLES = {
    "users",
    "auth_events",
    "batches",
    "documents",
    "pages",
    "invoices",
    "line_items",
    "validation_issues",
    "corrections",
    "jobs",
    "processing_events",
    "search_chunks",
}


async def _denied(db: AsyncSession, sql: str) -> bool:
    try:
        async with db.begin_nested():
            await db.execute(text(sql))
    except DBAPIError as exc:
        message = str(exc.orig)
        return any(m in message for m in ("permission denied", "must be owner", "read-only"))
    return False


async def test_models_match_migration(db: AsyncSession) -> None:
    def diff(sync_conn: Connection) -> list[object]:
        ctx = MigrationContext.configure(sync_conn, opts={"compare_type": True})
        return compare_metadata(ctx, Base.metadata)

    conn = await db.connection()
    changes = await conn.run_sync(diff)
    relevant = [
        c
        for c in changes
        if isinstance(c, tuple)
        and c[0] in {"add_table", "remove_table", "add_column", "remove_column"}
        and not (c[0] == "remove_table" and c[1].name == "alembic_version")
    ] + [
        c
        for c in changes
        if isinstance(c, list) and c and c[0][0] in {"modify_type", "modify_nullable"}
    ]
    assert relevant == []


async def test_tables_owned_by_owner_role(db: AsyncSession) -> None:
    rows = await db.execute(
        text("select tablename, tableowner from pg_tables where schemaname = 'public'")
    )
    owners = dict(rows.all())
    assert TABLES <= set(owners)
    assert {owners[t] for t in TABLES} == {"docintel_owner"}


async def test_every_foreign_key_is_indexed(db: AsyncSession) -> None:
    rows = await db.execute(
        text(
            """
            select conrelid::regclass::text, a.attname
            from pg_constraint c
            join pg_attribute a on a.attrelid = c.conrelid and a.attnum = any(c.conkey)
            where c.contype = 'f' and c.connamespace = 'public'::regnamespace
              and not exists (
                select 1 from pg_index i
                where i.indrelid = c.conrelid and i.indkey[0] = a.attnum
              )
            """
        )
    )
    assert rows.all() == []


async def test_special_indexes_exist(db: AsyncSession) -> None:
    rows = await db.execute(
        text("select indexname, indexdef from pg_indexes where schemaname='public'")
    )
    defs = dict(rows.all())
    assert "USING hnsw (embedding vector_cosine_ops)" in defs["search_chunks_embedding_idx"]
    assert "USING gin (tsv)" in defs["search_chunks_tsv_idx"]
    assert "gin_trgm_ops" in defs["invoices_supplier_trgm_idx"]
    assert "WHERE (review_status = 'needs_review'" in defs["invoices_review_queue_idx"]
    assert "WHERE (resolved_at IS NULL)" in defs["validation_issues_open_idx"]


async def test_full_chain_insert_as_app_role(db: AsyncSession) -> None:
    doc = await create_document(db)
    await create_page(db, document_id=doc.id)
    invoice = await create_invoice(db, document_id=doc.id)
    await create_line_item(db, invoice_id=invoice.id)
    assert invoice.version == 1
    assert invoice.total == Decimal("119.0000")
    assert doc.id.version == 7  # uuidv7(): time-ordered ids
    vector = "[" + ",".join(["0.1"] * 384) + "]"
    await db.execute(
        text(
            "insert into search_chunks (document_id, invoice_id, content, embedding) "
            "values (:d, :i, :c, cast(:v as vector))"
        ),
        {"d": doc.id, "i": invoice.id, "c": "Acme invoice INV-42", "v": vector},
    )
    tsv = await db.scalar(
        text("select tsv::text from search_chunks where document_id = :d"), {"d": doc.id}
    )
    assert tsv is not None and "'acme'" in tsv


@pytest.mark.parametrize(
    "sql",
    [
        "update invoices set currency = 'usd' where document_id = :d",
        "update invoices set version = 0 where document_id = :d",
        "update invoices set page_end = 0 where document_id = :d",
        "update documents set status = 'bogus' where id = :d",
        "update documents set stage = 'teleporting' where id = :d",
    ],
)
async def test_check_constraints(db: AsyncSession, sql: str) -> None:
    doc = await create_document(db)
    await create_invoice(db, document_id=doc.id)
    with pytest.raises(DBAPIError, match="check constraint"):
        async with db.begin_nested():
            await db.execute(text(sql), {"d": doc.id})


@pytest.mark.parametrize(
    "sql",
    [
        "delete from auth_events",
        "update auth_events set event = 'login_ok'",
        "delete from processing_events",
        "update processing_events set event = 'x'",
        "delete from corrections",
        "update corrections set field_path = 'x'",
        "delete from documents",
        "delete from invoices",
        "delete from users",
        "update users set role = 'admin'",
        "update users set is_active = true",
        "truncate validation_issues",
        "drop table pages",
        "alter table users add column pwned text",
        "create table pwned (id int)",
    ],
)
async def test_app_role_is_least_privilege(db: AsyncSession, sql: str) -> None:
    assert await _denied(db, sql), sql


async def test_app_role_may_rebuild_derived_rows(db: AsyncSession) -> None:
    for table in ("validation_issues", "line_items", "search_chunks"):
        assert not await _denied(db, f"delete from {table} where false")  # noqa: S608 (constants)


@pytest.fixture
async def readonly_db() -> AsyncIterator[AsyncSession]:
    url = os.environ.get("READONLY_DATABASE_URL")
    if not url:
        pytest.skip("READONLY_DATABASE_URL not set")
    engine = create_async_engine(
        url.replace("postgresql://", "postgresql+asyncpg://"), poolclass=NullPool
    )
    async with AsyncSession(engine) as session:
        yield session
    await engine.dispose()


async def test_readonly_role_cannot_write(readonly_db: AsyncSession) -> None:
    assert await readonly_db.scalar(text("select count(email) from users")) is not None
    assert await _denied(readonly_db, "insert into batches (created_by) values (gen_random_uuid())")


@pytest.mark.parametrize(
    "sql",
    ["select password_hash from users", "select * from users", "select * from auth_events"],
)
async def test_readonly_role_cannot_read_secrets_or_login_audit(
    readonly_db: AsyncSession, sql: str
) -> None:
    assert await _denied(readonly_db, sql)


async def test_updated_at_follows_updates(db: AsyncSession) -> None:
    doc = await create_document(db)
    invoice = await create_invoice(db, document_id=doc.id)
    old = datetime(2000, 1, 1, tzinfo=UTC)
    for table, row_id, column in (
        ("documents", doc.id, "pages_done"),
        ("invoices", invoice.id, "tax"),
    ):
        # An explicit value is kept (backfills); any other update bumps updated_at to now().
        await db.execute(
            text(f"update {table} set updated_at = :t where id = :i"),  # noqa: S608 (constants)
            {"t": old, "i": row_id},
        )
        read_back = text(f"select updated_at from {table} where id = :i")  # noqa: S608
        assert await db.scalar(read_back, {"i": row_id}) == old
        await db.execute(
            text(f"update {table} set {column} = {column} where id = :i"),  # noqa: S608 (constants)
            {"i": row_id},
        )
        bumped = await db.scalar(read_back, {"i": row_id})
        assert bumped is not None and bumped.year > 2000


async def test_postgres_logs_errors_tersely(db: AsyncSession) -> None:
    """R2-6: DETAIL lines ("Failing row contains ...") would put page text in the server log."""
    assert await db.scalar(text("show log_error_verbosity")) == "terse"
    assert await db.scalar(text("show log_min_error_statement")) == "panic"  # no STATEMENT lines
