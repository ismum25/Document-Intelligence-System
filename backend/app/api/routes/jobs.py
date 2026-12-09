"""Admin bulk actions."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.api import API_PREFIX
from app.api.deps import AppSettings, CurrentUser, DbSession, RedisClient, require_role
from app.api.routes.documents import check_capacity
from app.core.errors import AppError
from app.db.models import Document
from app.services.reprocess import reset_for_reprocess
from app.workers.celery_app import enqueue

log = structlog.get_logger(__name__)
router = APIRouter(prefix=f"{API_PREFIX}/jobs", tags=["jobs"])

AdminUser = Annotated[CurrentUser, Depends(require_role("admin"))]


class ReprocessFailedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error_code: str | None = Field(default=None, max_length=40, pattern=r"^[A-Z_]+$")
    batch_id: UUID | None = None
    since: datetime | None = None
    limit: int = Field(default=100, ge=1, le=500)


class ReprocessFailedOut(BaseModel):
    queued: int
    skipped: int


@router.post("/reprocess-failed", response_model=ReprocessFailedOut)
async def reprocess_failed(
    user: AdminUser, db: DbSession, redis: RedisClient, settings: AppSettings,
    body: ReprocessFailedIn | None = None,
) -> ReprocessFailedOut:  # fmt: skip
    """Requeue failed documents (optionally filtered); returns how many were queued."""
    body = body or ReprocessFailedIn()
    await check_capacity(db, redis, settings, user.id)
    query = select(Document.id).where(
        Document.status == "failed",
        Document.storage_key.is_not(None),
        Document.file_purged_at.is_(None),
    )
    if body.error_code:
        query = query.where(Document.error_code == body.error_code)
    if body.batch_id:
        query = query.where(Document.batch_id == body.batch_id)
    if body.since:
        query = query.where(Document.created_at >= body.since)
    ids = list(await db.scalars(query.order_by(Document.created_at).limit(body.limit)))
    await db.commit()
    queued = skipped = 0
    for document_id in ids:
        try:
            doc = await db.run_sync(
                reset_for_reprocess, document_id, user.id, is_admin=True, force=False
            )
        except AppError:  # reviewed results, or picked up meanwhile: leave it alone
            await db.rollback()
            skipped += 1
            continue
        await run_in_threadpool(enqueue, "ingest_document", str(doc.id), doc.run_no)
        queued += 1
    log.info("jobs.reprocess_failed", queued=queued, skipped=skipped)
    return ReprocessFailedOut(queued=queued, skipped=skipped)
