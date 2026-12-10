"""Search responses. Snippets carry \\u0002/\\u0003 highlight markers, never HTML."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from pydantic import BaseModel


class SearchHitOut(BaseModel):
    document_id: UUID
    invoice_id: UUID | None
    page_no: int | None
    original_filename: str
    document_status: str
    invoice_number: str | None
    supplier_name: str | None
    invoice_date: date | None
    total: str | None
    currency: str | None
    review_status: str | None
    snippet: str | None


class SearchOut(BaseModel):
    items: list[SearchHitOut]
    next_cursor: str | None = None
    mode: str
