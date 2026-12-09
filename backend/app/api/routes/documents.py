"""Uploads, document listing and detail, results, page images, originals, history, reprocess."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import timedelta
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

import anyio
import structlog
from fastapi import APIRouter, Header, Path, Request
from fastapi.responses import FileResponse, JSONResponse
from redis.asyncio import Redis
from sqlalchemy import func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.api import API_PREFIX
from app.api.deps import (
    AppSettings,
    AuthUser,
    DbSession,
    PaginationDep,
    RedisClient,
    encode_cursor,
)
from app.core import ratelimit
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.security import has_role, utcnow
from app.db.models import (
    Batch,
    Document,
    Invoice,
    Job,
    LineItem,
    Page,
    ProcessingEvent,
    ValidationIssue,
)
from app.schemas.common import Page as PageOf
from app.schemas.documents import (
    BatchOut,
    DocumentOut,
    DocumentStatus,
    EventOut,
    HistoryOut,
    JobOut,
)
from app.schemas.invoices import PageInfo, ResultsOut, invoice_out
from app.services.reprocess import reset_for_reprocess
from app.services.uploads import accept_upload, open_batch, strip_format_chars
from app.storage import get_storage
from app.workers.celery_app import QUEUES, enqueue

log = structlog.get_logger(__name__)
router = APIRouter(prefix=f"{API_PREFIX}/documents", tags=["documents"])

IDEMPOTENCY_TTL_S = 24 * 3600
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_\-:.]{8,200}$")
_DISPOSITION_UNSAFE = re.compile(r'[\x00-\x1f\x7f"\\/;]')


async def _get_doc(db: AsyncSession, document_id: UUID) -> Document:
    doc = await db.get(Document, document_id)
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Document not found")
    return doc


_MULTIPART_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["files"],
                    "properties": {
                        "files": {"type": "array", "items": {"type": "string", "format": "binary"}}
                    },
                }
            }
        },
    }
}


async def check_capacity(
    db: AsyncSession,
    redis: Redis,
    settings: Settings,
    user_id: UUID,
    *,
    new_documents: int = 0,
    new_bytes: int = 0,
) -> None:
    """Back-pressure and per-user quotas, all checked before any upload body is read.

    503 QUEUE_FULL when the broker backlog is deeper than MAX_QUEUE_DEPTH; 429 RATE_LIMITED when
    the user has too many documents waiting/in progress or has uploaded too much today.
    """
    async with redis.pipeline(transaction=False) as pipe:
        for queue in QUEUES:
            pipe.llen(queue)
        depth = sum(int(n) for n in await pipe.execute())
    if depth > settings.max_queue_depth:
        log.warning("upload.queue_full", depth=depth, limit=settings.max_queue_depth)
        raise AppError(ErrorCode.QUEUE_FULL, 503, "The system is busy, try again shortly",
                       headers={"Retry-After": "30"})  # fmt: skip
    mine = select(Batch.id).where(Batch.created_by == user_id).scalar_subquery()
    active = await db.scalar(
        select(func.count()).where(
            Document.batch_id.in_(mine), Document.status.in_(("queued", "processing"))
        )
    )
    if int(active or 0) + new_documents > settings.max_active_documents_per_user:
        log.info("upload.quota", quota="active_documents", active=active)
        raise AppError(ErrorCode.RATE_LIMITED, 429, "You have too many documents in progress",
                       headers={"Retry-After": "60"})  # fmt: skip
    if new_bytes:
        since = utcnow() - timedelta(days=1)
        used = await db.scalar(
            select(func.coalesce(func.sum(Document.size_bytes), 0)).where(
                Document.batch_id.in_(mine), Document.created_at >= since
            )
        )
        if int(used or 0) + new_bytes > settings.max_upload_mb_per_user_per_day * 1024 * 1024:
            log.info("upload.quota", quota="daily_bytes")
            raise AppError(ErrorCode.RATE_LIMITED, 429, "Daily upload volume reached",
                           headers={"Retry-After": "3600"})  # fmt: skip


@router.post("", status_code=202, response_model=BatchOut, openapi_extra=_MULTIPART_BODY)
async def upload(
    request: Request,
    user: AuthUser,
    db: DbSession,
    redis: RedisClient,
    settings: AppSettings,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Accept a batch: each file is stored, type-checked and queued (or recorded as failed).

    There is no body parameter on purpose: FastAPI would parse (and spool) the whole multipart
    body before solving dependencies. Authentication, CSRF, limits and quotas all run first;
    the form is read only after they pass.
    """
    if idempotency_key is not None and not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        raise AppError(ErrorCode.VALIDATION_FAILED, 422, "Invalid Idempotency-Key")
    declared = int(request.headers.get("content-length") or 0)
    await ratelimit.enforce(redis, ratelimit.UPLOADS_PER_USER, f"user:{user.id}")
    await check_capacity(db, redis, settings, user.id, new_documents=1, new_bytes=declared)
    idem_key = None
    if idempotency_key is not None:
        idem_key = f"idem:{user.id}:{hashlib.sha256(idempotency_key.encode()).hexdigest()}"
        previous = await redis.get(idem_key)
        if previous == "pending" or (
            previous is None
            and not await redis.set(idem_key, "pending", nx=True, ex=IDEMPOTENCY_TTL_S)
        ):
            raise AppError(ErrorCode.VERSION_CONFLICT, 409, "This upload is already in progress")
        if previous is not None:
            log.info("upload.idempotent_replay")
            return JSONResponse(json.loads(previous), status_code=202)
    batch: BatchOut | None = None
    try:
        form = await request.form(
            max_files=settings.max_files_per_batch, max_fields=10, max_part_size=64 * 1024
        )
        try:
            files = [f for f in form.getlist("files") if isinstance(f, StarletteUploadFile)]
            if not files:
                raise AppError(ErrorCode.VALIDATION_FAILED, 422, "No files in the upload")
            if len(files) > 1:  # the first file was charged before reading the body
                await ratelimit.enforce(
                    redis, ratelimit.UPLOADS_PER_USER, f"user:{user.id}", cost=len(files) - 1
                )
            # Real sizes: a chunked body has no Content-Length, so the pre-check saw 0 bytes.
            await check_capacity(
                db, redis, settings, user.id,
                new_documents=len(files), new_bytes=sum(f.size or 0 for f in files),
            )  # fmt: skip
            batch = await open_batch(db, user.id)
            await accept_upload(db, get_storage(settings.storage_root), settings, files, batch)
        finally:
            await form.close()
    except BaseException:
        if idem_key:
            with anyio.CancelScope(shield=True):
                await _settle_failed_idempotency(redis, idem_key, batch)
        raise
    body = batch.model_dump(mode="json")
    if idem_key:
        await redis.set(idem_key, json.dumps(body), ex=IDEMPOTENCY_TTL_S)
    return JSONResponse(body, status_code=202)


async def _settle_failed_idempotency(redis: Redis, key: str, batch: BatchOut | None) -> None:
    """After a failed upload: replay what was already accepted, or free the key for a retry.

    Files commit one by one, so a retry under the same key must not re-upload those again.
    """
    if batch is not None and batch.documents:
        log.warning("upload.partial_batch", accepted=len(batch.documents))
        await redis.set(key, json.dumps(batch.model_dump(mode="json")), ex=IDEMPOTENCY_TTL_S)
    else:
        await redis.delete(key)


@router.get("", response_model=PageOf[DocumentOut])
async def list_documents(
    db: DbSession,
    settings: AppSettings,
    page: PaginationDep,
    status: DocumentStatus | None = None,
    detected_type: Literal["pdf", "image", "xlsx", "xls", "csv", "unsupported"] | None = None,
    batch_id: UUID | None = None,
) -> PageOf[DocumentOut]:
    """Newest first, keyset-paginated; filters are bound parameters."""
    query = select(Document).order_by(Document.created_at.desc(), Document.id.desc())
    if status:
        query = query.where(Document.status == status)
    if detected_type:
        query = query.where(Document.detected_type == detected_type)
    if batch_id:
        query = query.where(Document.batch_id == batch_id)
    if page.after:
        after_ts, after_id = page.after
        query = query.where(
            tuple_(Document.created_at, Document.id) < tuple_(literal(after_ts), literal(after_id))
        )
    rows = list(await db.scalars(query.limit(page.limit + 1)))
    more = len(rows) > page.limit
    rows = rows[: page.limit]
    cursor = encode_cursor(rows[-1].created_at, rows[-1].id, settings) if more and rows else None
    return PageOf[DocumentOut](items=[DocumentOut.of(d) for d in rows], next_cursor=cursor)


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(document_id: UUID, db: DbSession) -> DocumentOut:
    """Status, stage and pages_done."""
    return DocumentOut.of(await _get_doc(db, document_id))


@router.get("/{document_id}/results", response_model=ResultsOut)
async def get_results(document_id: UUID, db: DbSession) -> ResultsOut:
    """Invoices with fields, evidence, line items, open issues and the computed tape."""
    doc = await _get_doc(db, document_id)
    invoices = list(
        await db.scalars(
            select(Invoice)
            .where(Invoice.document_id == doc.id, Invoice.run_no == doc.run_no)
            .order_by(Invoice.segment_no)
        )
    )
    pages = (
        await db.execute(
            select(
                Page.page_no, Page.source, Page.sheet_name, Page.ocr_confidence,
                Page.image_key.is_not(None),
                Page.layout["width"].as_integer(), Page.layout["height"].as_integer(),
            )
            .where(Page.document_id == doc.id, Page.run_no == doc.run_no)
            .order_by(Page.page_no)
        )
    ).all()  # fmt: skip
    ids = [i.id for i in invoices]
    lines = list(
        await db.scalars(
            select(LineItem).where(LineItem.invoice_id.in_(ids)).order_by(LineItem.position)
        )
    )
    issues = list(
        await db.scalars(
            select(ValidationIssue)
            .where(ValidationIssue.invoice_id.in_(ids), ValidationIssue.resolved_at.is_(None))
            .order_by(ValidationIssue.id)
        )
    )
    return ResultsOut(
        document_id=doc.id,
        status=doc.status,
        pages=[
            PageInfo(
                page_no=no,
                source=source,
                sheet_name=sheet,
                ocr_confidence=conf,
                has_image=bool(has_image) and doc.file_purged_at is None,
                width=w,
                height=h,
            )  # fmt: skip
            for no, source, sheet, conf, has_image, w, h in pages
        ],
        invoices=[
            invoice_out(
                inv,
                [li for li in lines if li.invoice_id == inv.id],
                [i for i in issues if i.invoice_id == inv.id],
            )
            for inv in invoices
        ],
    )


@router.get("/{document_id}/pages/{page_no}/image", response_class=FileResponse)
async def page_image(
    document_id: UUID, page_no: Annotated[int, Path(ge=1)], db: DbSession, settings: AppSettings
) -> FileResponse:
    """The server-rendered page PNG (never the original bytes)."""
    doc = await _get_doc(db, document_id)
    key = await db.scalar(
        select(Page.image_key).where(Page.document_id == doc.id, Page.page_no == page_no)
    )
    path = get_storage(settings.storage_root).path(key) if key else None
    if path is None or doc.file_purged_at is not None or not path.exists():
        raise AppError(ErrorCode.NOT_FOUND, 404, "No image for this page")
    return FileResponse(
        path,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


def content_disposition(filename: str) -> str:
    """`attachment` with a sanitized ASCII fallback and an RFC 5987 UTF-8 name."""
    normalized = strip_format_chars(unicodedata.normalize("NFC", filename))
    name = _DISPOSITION_UNSAFE.sub("", normalized).strip(" .") or "file"
    ascii_name = name.encode("ascii", "replace").decode().replace("?", "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/{document_id}/file", response_class=FileResponse)
async def original_file(document_id: UUID, db: DbSession, settings: AppSettings) -> FileResponse:
    """The original, always as a download (never inline) with nosniff."""
    doc = await _get_doc(db, document_id)
    path = get_storage(settings.storage_root).path(doc.storage_key) if doc.storage_key else None
    if path is None or doc.file_purged_at is not None or not path.exists():
        raise AppError(ErrorCode.NOT_FOUND, 404, "The original file is no longer stored")
    return FileResponse(
        path,
        media_type=doc.mime_type,
        headers={
            "Content-Disposition": content_disposition(doc.original_filename),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/{document_id}/history", response_model=HistoryOut)
async def history(document_id: UUID, db: DbSession) -> HistoryOut:
    """Processing events and job attempts, oldest first."""
    doc = await _get_doc(db, document_id)
    events = await db.scalars(
        select(ProcessingEvent)
        .where(ProcessingEvent.document_id == doc.id)
        .order_by(ProcessingEvent.created_at, ProcessingEvent.id)
    )
    jobs = await db.scalars(select(Job).where(Job.document_id == doc.id).order_by(Job.id))
    return HistoryOut(events=[EventOut.of(e) for e in events], jobs=[JobOut.of(j) for j in jobs])


@router.post("/{document_id}/reprocess", response_model=DocumentOut, status_code=202)
async def reprocess(
    document_id: UUID,
    user: AuthUser,
    db: DbSession,
    redis: RedisClient,
    settings: AppSettings,
    force: bool = False,
) -> DocumentOut:
    """Run the pipeline again. Reviewed results need an admin and `force=true`.

    Reprocessing queues as much work as an upload, so it shares the upload limiter, the queue
    back-pressure and the active-documents quota.
    """
    await ratelimit.enforce(redis, ratelimit.UPLOADS_PER_USER, f"user:{user.id}")
    await check_capacity(db, redis, settings, user.id, new_documents=1)
    doc = await db.run_sync(
        reset_for_reprocess,
        document_id,
        user.id,
        is_admin=has_role(user.role, "admin"),
        force=force,
    )
    await run_in_threadpool(enqueue, "ingest_document", str(doc.id), doc.run_no)
    return DocumentOut.of(doc)
