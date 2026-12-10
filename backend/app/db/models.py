"""SQLAlchemy models, one class per table.

The DDL source of truth is migration 0001 (check constraints, GIN/HNSW/partial indexes and
grants live there); `tests/integration/test_schema.py` fails if these models drift from it.
Money is Numeric(18,4) mapped to Decimal, never float.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CHAR,
    BigInteger,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    LargeBinary,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import CITEXT, INET, JSONB, REAL, TSVECTOR
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMBEDDING_DIM = 384


class Base(DeclarativeBase):
    type_annotation_map = {
        UUID: PG_UUID(as_uuid=True),
        datetime: DateTime(timezone=True),
        date: Date,
        Decimal: Numeric(18, 4),
        str: Text,
        int: Integer,
        dict[str, Any]: JSONB,
    }


def _uuid_pk() -> Mapped[UUID]:
    return mapped_column(primary_key=True, server_default=sql_text("uuidv7()"))


def _identity_pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(always=True), primary_key=True)


def _created_at() -> Mapped[datetime]:
    return mapped_column(server_default=sql_text("now()"))


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(CITEXT, unique=True)
    password_hash: Mapped[str]
    role: Mapped[str]
    is_active: Mapped[bool] = mapped_column(server_default=sql_text("true"))
    failed_logins: Mapped[int] = mapped_column(server_default=sql_text("0"))
    locked_until: Mapped[datetime | None]
    last_login_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created_at()


class AuthEvent(Base):
    __tablename__ = "auth_events"

    id: Mapped[int] = _identity_pk()
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    email_attempted: Mapped[str | None]
    event: Mapped[str]
    ip: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class Batch(Base):
    __tablename__ = "batches"

    id: Mapped[UUID] = _uuid_pk()
    created_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _created_at()


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[UUID] = _uuid_pk()
    batch_id: Mapped[UUID] = mapped_column(ForeignKey("batches.id"))
    original_filename: Mapped[str]
    detected_type: Mapped[str]
    mime_type: Mapped[str]
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[bytes | None] = mapped_column(LargeBinary)  # null: rejected before storage
    storage_key: Mapped[str | None]
    page_count: Mapped[int | None]
    segment_count: Mapped[int | None]
    status: Mapped[str] = mapped_column(server_default=sql_text("'queued'"))
    stage: Mapped[str | None]
    pages_done: Mapped[int] = mapped_column(server_default=sql_text("0"))
    error_code: Mapped[str | None]
    error_detail: Mapped[str | None]
    duplicate_of: Mapped[UUID | None] = mapped_column(ForeignKey("documents.id"))
    file_purged_at: Mapped[datetime | None]
    run_no: Mapped[int] = mapped_column(server_default=sql_text("1"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()
    completed_at: Mapped[datetime | None]


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (UniqueConstraint("document_id", "page_no"),)

    id: Mapped[int] = _identity_pk()
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    page_no: Mapped[int]
    sheet_name: Mapped[str | None]
    source: Mapped[str]
    text: Mapped[str]
    layout: Mapped[dict[str, Any] | None]
    ocr_confidence: Mapped[float | None] = mapped_column(REAL)
    image_key: Mapped[str | None]
    run_no: Mapped[int] = mapped_column(server_default=sql_text("1"))


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (UniqueConstraint("document_id", "segment_no"),)

    id: Mapped[UUID] = _uuid_pk()
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    segment_no: Mapped[int]
    page_start: Mapped[int | None]
    page_end: Mapped[int | None]
    sheet_row: Mapped[int | None]
    invoice_number: Mapped[str | None]
    invoice_number_norm: Mapped[str | None]
    invoice_date: Mapped[date | None]
    supplier_name: Mapped[str | None]
    supplier_norm: Mapped[str | None]
    customer_name: Mapped[str | None]
    subtotal: Mapped[Decimal | None]
    tax: Mapped[Decimal | None]
    total: Mapped[Decimal | None]
    currency: Mapped[str | None] = mapped_column(CHAR(3))
    review_status: Mapped[str]
    extraction: Mapped[dict[str, Any]]
    provider: Mapped[str | None]
    model: Mapped[str | None]
    prompt_version: Mapped[str | None]
    prompt_hash: Mapped[str | None]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    version: Mapped[int] = mapped_column(server_default=sql_text("1"))
    run_no: Mapped[int] = mapped_column(server_default=sql_text("1"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()


class LineItem(Base):
    __tablename__ = "line_items"
    __table_args__ = (UniqueConstraint("invoice_id", "position"),)

    id: Mapped[int] = _identity_pk()
    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"))
    position: Mapped[int]
    description: Mapped[str | None]
    quantity: Mapped[Decimal | None]
    unit_price: Mapped[Decimal | None]
    amount: Mapped[Decimal | None]
    page_no: Mapped[int | None]


class ValidationIssue(Base):
    __tablename__ = "validation_issues"

    id: Mapped[int] = _identity_pk()
    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"))
    rule_code: Mapped[str]
    severity: Mapped[str]
    field: Mapped[str | None]
    message: Mapped[str]
    expected: Mapped[str | None]
    actual: Mapped[str | None]
    related_invoice_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="SET NULL")
    )
    resolved_at: Mapped[datetime | None]
    resolved_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _created_at()


class Correction(Base):
    __tablename__ = "corrections"

    id: Mapped[int] = _identity_pk()
    invoice_id: Mapped[UUID] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"))
    field_path: Mapped[str]
    old_value: Mapped[Any | None] = mapped_column(JSONB)
    new_value: Mapped[Any | None] = mapped_column(JSONB)
    corrected_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _created_at()


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = _identity_pk()
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    stage: Mapped[str]
    attempt: Mapped[int]
    status: Mapped[str]
    celery_task_id: Mapped[str | None]
    error_code: Mapped[str | None]
    error_detail: Mapped[str | None]
    started_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[datetime | None]


class ProcessingEvent(Base):
    __tablename__ = "processing_events"

    id: Mapped[int] = _identity_pk()
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    job_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("jobs.id", ondelete="SET NULL")
    )
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    event: Mapped[str]
    detail: Mapped[dict[str, Any] | None]
    duration_ms: Mapped[int | None]
    created_at: Mapped[datetime] = _created_at()


class SearchChunk(Base):
    __tablename__ = "search_chunks"

    id: Mapped[int] = _identity_pk()
    document_id: Mapped[UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    invoice_id: Mapped[UUID | None] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"))
    page_no: Mapped[int | None]
    content: Mapped[str]
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR, Computed("to_tsvector('simple'::regconfig, content)", persisted=True)
    )
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIM))


def current_invoice() -> Any:
    """Condition: the invoice belongs to its document's current processing run.

    Reprocessing never deletes invoices (the app role can't: corrections would cascade), so a
    run that finds fewer segments leaves older rows behind; every reader filters with this.
    """
    from sqlalchemy import select

    # correlate(Invoice) only: queries that also join documents must not swallow its FROM.
    return Invoice.run_no == (
        select(Document.run_no)
        .where(Document.id == Invoice.document_id)
        .correlate(Invoice)
        .scalar_subquery()
    )
