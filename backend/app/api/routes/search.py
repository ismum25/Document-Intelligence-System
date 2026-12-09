"""Hybrid search over invoices and pages (keyword + semantic, fused), with filters."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Query
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.api import API_PREFIX
from app.api.deps import AppSettings, AuthUser, DbSession, RedisClient, sign_token, verify_token
from app.core import ratelimit
from app.core.errors import AppError, ErrorCode
from app.schemas.documents import DocumentStatus
from app.schemas.invoices import dec
from app.schemas.search import SearchHitOut, SearchOut
from app.search import hybrid
from app.search.embed import get_embedder

log = structlog.get_logger(__name__)
router = APIRouter(prefix=API_PREFIX, tags=["search"])

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
Amount = Annotated[Decimal | None, Query(ge=-(10**14), le=10**14, max_digits=18, decimal_places=4)]


@router.get("/search", response_model=SearchOut)
async def search(
    user: AuthUser,
    db: DbSession,
    redis: RedisClient,
    settings: AppSettings,
    q: Annotated[str, Query(max_length=200)] = "",
    mode: Literal["hybrid", "keyword", "semantic"] = "hybrid",
    supplier: Annotated[str | None, Query(max_length=200)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    amount_min: Amount = None,
    amount_max: Amount = None,
    currency: Annotated[str | None, Query(pattern=r"^[A-Z]{3}$")] = None,
    status: DocumentStatus | None = None,
    review_status: Literal["auto_approved", "needs_review", "approved", "rejected"] | None = None,
    batch_id: UUID | None = None,
    cursor: Annotated[str | None, Query(max_length=300)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SearchOut:
    """Snippets mark matches with \\u0002...\\u0003; the client renders them as <mark>."""
    await ratelimit.enforce(redis, ratelimit.SEARCH_PER_USER, f"user:{user.id}")
    # Postgres text can't hold NUL; control characters mean nothing in a search anyway.
    q = _CONTROL.sub(" ", q)
    supplier = _CONTROL.sub(" ", supplier) if supplier else None
    after = None
    if cursor:
        try:
            after = hybrid.parse_cursor_payload(verify_token(cursor, settings))
        except (ValueError, ArithmeticError) as exc:
            raise AppError(ErrorCode.VALIDATION_FAILED, 400, "Invalid cursor") from exc
    vector = None
    if q.strip() and mode != "keyword":
        try:
            vector = (await run_in_threadpool(get_embedder().embed_query, q)).tolist()
        except Exception:  # model missing or broken: keyword search still answers
            log.warning("search.embedder_unavailable", exc_info=True)
            mode = "keyword"
    await db.execute(text("set local hnsw.ef_search = 100"))  # >= the 50 nearest we ask for
    filters = hybrid.SearchFilters(
        supplier=supplier, date_from=date_from, date_to=date_to, amount_min=amount_min,
        amount_max=amount_max, currency=currency, status=status, review_status=review_status,
        batch_id=batch_id,
    )  # fmt: skip
    page = await hybrid.search(db, q, mode, filters, query_vector=vector, limit=limit, after=after)
    log.info("search.done", mode=mode, hits=len(page.hits), q_len=len(q))
    next_cursor = (
        sign_token(hybrid.cursor_payload(page.hits[-1].cursor_key), settings)
        if page.more and page.hits
        else None
    )
    return SearchOut(
        items=[
            SearchHitOut(
                document_id=h.document_id,
                invoice_id=h.invoice_id,
                page_no=h.page_no,
                original_filename=h.original_filename,
                document_status=h.document_status,
                invoice_number=h.invoice_number,
                supplier_name=h.supplier_name,
                invoice_date=h.invoice_date,
                total=dec(h.total),
                currency=h.currency,
                review_status=h.review_status,
                snippet=h.snippet,
            )  # fmt: skip
            for h in page.hits
        ],
        next_cursor=next_cursor,
        mode=mode,
    )
