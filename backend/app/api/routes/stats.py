"""Dashboard numbers: counts by status, failure reasons, throughput and the review backlog."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api import API_PREFIX
from app.api.deps import DbSession
from app.core.security import utcnow
from app.db.models import Document, Invoice, current_invoice

router = APIRouter(prefix=API_PREFIX, tags=["stats"])


class Count(BaseModel):
    key: str
    count: int


class StatsOut(BaseModel):
    documents_by_status: list[Count]
    invoices_by_review_status: list[Count]
    failure_reasons: list[Count]
    completed_last_24h: int
    completed_last_7d: int
    pages_last_24h: int
    median_seconds_to_finish_7d: float | None
    review_backlog: int
    oldest_in_review: datetime | None


@router.get("/stats", response_model=StatsOut)
async def stats(db: DbSession) -> StatsOut:
    """A handful of aggregate queries; no document content."""
    now = utcnow()
    day, week = now - timedelta(days=1), now - timedelta(days=7)
    by_status = (
        await db.execute(select(Document.status, func.count()).group_by(Document.status))
    ).all()
    by_review = (
        await db.execute(
            select(Invoice.review_status, func.count())
            .where(current_invoice())
            .group_by(Invoice.review_status)
        )
    ).all()
    failures = (
        await db.execute(
            select(Document.error_code, func.count())
            .where(Document.status == "failed", Document.error_code.is_not(None))
            .group_by(Document.error_code)
            .order_by(func.count().desc())
            .limit(10)
        )
    ).all()
    finished = Document.completed_at.is_not(None) & (Document.status != "failed")
    done_day = await db.scalar(select(func.count()).where(finished, Document.completed_at >= day))
    done_week = await db.scalar(select(func.count()).where(finished, Document.completed_at >= week))
    pages_day = await db.scalar(
        select(func.coalesce(func.sum(Document.page_count), 0)).where(
            finished, Document.completed_at >= day
        )
    )
    median = await db.scalar(
        select(
            func.percentile_cont(0.5).within_group(
                func.extract("epoch", Document.completed_at - Document.created_at)
            )
        ).where(finished, Document.completed_at >= week)
    )
    backlog = await db.execute(
        select(func.count(), func.min(Invoice.created_at))
        .where(Invoice.review_status == "needs_review", current_invoice()))  # fmt: skip
    count, oldest = backlog.one()
    return StatsOut(
        documents_by_status=[Count(key=k, count=v) for k, v in by_status],
        invoices_by_review_status=[Count(key=k, count=v) for k, v in by_review],
        failure_reasons=[Count(key=k, count=v) for k, v in failures],
        completed_last_24h=int(done_day or 0),
        completed_last_7d=int(done_week or 0),
        pages_last_24h=int(pages_day or 0),
        median_seconds_to_finish_7d=float(median) if median is not None else None,
        review_backlog=int(count or 0),
        oldest_in_review=oldest,
    )
