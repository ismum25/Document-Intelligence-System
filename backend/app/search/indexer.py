"""Index a document for search: one chunk per invoice (header fields + line items) and one per
page (text up to ~2,000 characters). Embeddings are computed outside any transaction; the old
chunks are then replaced in one short transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.db.models import Document, Invoice, LineItem, Page, SearchChunk
from app.schemas.invoices import dec
from app.search.embed import Embedder

log = structlog.get_logger(__name__)

PAGE_CHARS = 2000
MAX_LINE_ITEMS = 50


@dataclass(frozen=True)
class Chunk:
    invoice_id: UUID | None
    page_no: int | None
    content: str


def invoice_chunk(inv: Invoice, descriptions: list[str]) -> str:
    parts = [
        f"Invoice {inv.invoice_number}" if inv.invoice_number else "Invoice",
        inv.supplier_name and f"from {inv.supplier_name}",
        inv.customer_name and f"to {inv.customer_name}",
        inv.invoice_date and f"dated {inv.invoice_date.isoformat()}",
        inv.total is not None and f"total {dec(inv.total)} {inv.currency or ''}".strip(),
    ]
    text = " ".join(p for p in parts if p)
    if descriptions:
        text += ". Items: " + "; ".join(descriptions[:MAX_LINE_ITEMS])
    return text


def build_chunks(session: Session, document_id: UUID, run_no: int) -> list[Chunk]:
    invoices = session.scalars(
        select(Invoice)
        .where(Invoice.document_id == document_id, Invoice.run_no == run_no)
        .order_by(Invoice.segment_no)
    ).all()
    lines = session.execute(
        select(LineItem.invoice_id, LineItem.description)
        .where(LineItem.invoice_id.in_([i.id for i in invoices]))
        .order_by(LineItem.position)
    ).all()
    chunks = [
        Chunk(
            inv.id, inv.page_start, invoice_chunk(inv, [d for i, d in lines if i == inv.id and d])
        )
        for inv in invoices
    ]
    pages = session.execute(
        select(Page.page_no, Page.text)
        .where(Page.document_id == document_id, Page.run_no == run_no)
        .order_by(Page.page_no)
    ).all()
    for page_no, text in pages:
        if not text.strip():
            continue
        covering = [
            i for i in invoices
            if i.sheet_row is None and (i.page_start or 0) <= page_no <= (i.page_end or 0)
        ]  # fmt: skip
        owner = covering[0].id if len(covering) == 1 else None
        chunks.append(Chunk(owner, page_no, text[:PAGE_CHARS]))
    return chunks


def index_document(document_id: UUID, run_no: int, embedder: Embedder) -> int | None:
    """Rebuild the document's chunks; returns how many, or None if the run moved on."""
    from app.db.session import worker_session
    from app.pipeline.ingest import lock_run

    with worker_session() as session:
        doc = session.get(Document, document_id)
        if doc is None or doc.run_no != run_no or doc.stage != "indexing":
            return None
        chunks = build_chunks(session, document_id, run_no)
    vectors: Any = embedder.embed([c.content for c in chunks]) if chunks else []
    with worker_session() as session:
        if lock_run(session, document_id, run_no) is None:
            return None
        session.execute(delete(SearchChunk).where(SearchChunk.document_id == document_id))
        if chunks:
            session.execute(
                insert(SearchChunk),
                [
                    {
                        "document_id": document_id,
                        "invoice_id": c.invoice_id,
                        "page_no": c.page_no,
                        "content": c.content,
                        "embedding": vec.tolist(),
                    }  # fmt: skip
                    for c, vec in zip(chunks, vectors, strict=True)
                ],
            )
        session.commit()
    log.info("index.done", chunks=len(chunks))
    return len(chunks)
