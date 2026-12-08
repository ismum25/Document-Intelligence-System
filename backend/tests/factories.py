"""Builders for test rows: users, batches, documents, pages, invoices and line items.

Each takes the session plus overrides, flushes (so server defaults like ids are loaded) and
returns the ORM object. Nothing commits: the per-test transaction is rolled back.
"""

from __future__ import annotations

import hashlib
import secrets
from decimal import Decimal
from functools import cache
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.db.models import Batch, Document, Invoice, LineItem, Page, User

DEFAULT_PASSWORD = "correct horse battery staple"


@cache
def _hash(password: str) -> str:
    return hash_password(password)  # argon2 is slow on purpose; hash each password once


async def _add[T](db: AsyncSession, row: T) -> T:
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return row


async def create_user(
    db: AsyncSession, *, email: str | None = None, password: str = DEFAULT_PASSWORD, **kw: Any
) -> User:
    kw.setdefault("role", "reviewer")
    email = email or f"user-{secrets.token_hex(4)}@example.com"
    return await _add(db, User(email=email, password_hash=_hash(password), **kw))


async def create_batch(db: AsyncSession, *, created_by: UUID | None = None) -> Batch:
    if created_by is None:
        created_by = (await create_user(db)).id
    return await _add(db, Batch(created_by=created_by))


async def create_document(db: AsyncSession, *, batch_id: UUID | None = None, **kw: Any) -> Document:
    if batch_id is None:
        batch_id = (await create_batch(db)).id
    content = secrets.token_bytes(16)
    digest = hashlib.sha256(content).hexdigest()
    defaults: dict[str, Any] = {
        "original_filename": "invoice.pdf",
        "detected_type": "pdf",
        "mime_type": "application/pdf",
        "size_bytes": len(content),
        "sha256": bytes.fromhex(digest),
        "storage_key": f"objects/{digest[:2]}/{digest[2:4]}/{digest}",
    }
    return await _add(db, Document(batch_id=batch_id, **{**defaults, **kw}))


async def create_page(db: AsyncSession, *, document_id: UUID, page_no: int = 1, **kw: Any) -> Page:
    defaults: dict[str, Any] = {"source": "text_layer", "text": "INVOICE 42\nTotal 100.00 EUR"}
    return await _add(db, Page(document_id=document_id, page_no=page_no, **{**defaults, **kw}))


async def create_invoice(
    db: AsyncSession, *, document_id: UUID | None = None, segment_no: int = 0, **kw: Any
) -> Invoice:
    if document_id is None:
        document_id = (await create_document(db)).id
    defaults: dict[str, Any] = {
        "page_start": 1,
        "page_end": 1,
        "invoice_number": "INV-42",
        "invoice_number_norm": "INV42",
        "supplier_name": "Acme GmbH",
        "supplier_norm": "acme",
        "subtotal": Decimal("100.0000"),
        "tax": Decimal("19.0000"),
        "total": Decimal("119.0000"),
        "currency": "EUR",
        "review_status": "needs_review",
        "extraction": {},
    }
    return await _add(
        db, Invoice(document_id=document_id, segment_no=segment_no, **{**defaults, **kw})
    )


async def create_line_item(
    db: AsyncSession, *, invoice_id: UUID, position: int = 0, **kw: Any
) -> LineItem:
    defaults: dict[str, Any] = {
        "description": "Widget",
        "quantity": Decimal("2"),
        "unit_price": Decimal("50.00"),
        "amount": Decimal("100.00"),
        "page_no": 1,
    }
    return await _add(db, LineItem(invoice_id=invoice_id, position=position, **{**defaults, **kw}))
