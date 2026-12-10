"""Reprocessing: reset a document for a new run, snapshotting what is about to be replaced."""

from __future__ import annotations

from uuid import UUID

import structlog
from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from app.core.errors import AppError, ErrorCode
from app.db.models import Correction, Document, Invoice, ProcessingEvent
from app.schemas.invoices import dec

log = structlog.get_logger(__name__)


def reset_for_reprocess(
    session: Session,
    document_id: UUID,
    user_id: UUID | None,
    *,
    is_admin: bool,
    force: bool,
    stale_processing: bool = False,
) -> Document:
    """Queue a new run of `document_id` (commits); the caller enqueues ingestion afterwards.

    Reviewers may reprocess finished or failed documents. If people already approved,
    rejected or corrected its invoices, only an admin with `force` may (results get replaced).
    `stale_processing` (admin CLI recovery) also accepts a document stuck in queued/processing.
    The row is locked FOR UPDATE: concurrent requests serialise, and in-flight page writes
    (which hold FOR SHARE) finish first. On refusal the caller's transaction (and the lock) is
    left to the caller, which rolls back or closes it.
    """
    doc = session.get(Document, document_id, with_for_update=True, populate_existing=True)
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Document not found")
    if doc.status in ("queued", "processing") and not stale_processing:
        raise AppError(ErrorCode.VERSION_CONFLICT, 409, "The document is already being processed")
    if doc.storage_key is None or doc.file_purged_at is not None:
        raise AppError(ErrorCode.VALIDATION_FAILED, 409, "The original file is no longer stored")
    invoices = list(
        session.scalars(
            select(Invoice).where(Invoice.document_id == doc.id, Invoice.run_no == doc.run_no)
        )
    )
    human_work = any(i.review_status in ("approved", "rejected") for i in invoices) or bool(
        session.scalar(
            select(
                exists().where(Correction.invoice_id == Invoice.id, Invoice.document_id == doc.id)
            )
        )
    )
    if human_work and not (is_admin and force):
        raise AppError(
            ErrorCode.FORBIDDEN,
            403,
            "Reviewed results exist: an admin must reprocess with force=true",
        )
    session.add(
        ProcessingEvent(
            document_id=doc.id,
            user_id=user_id,
            event="reprocess_requested",
            detail={
                "previous_status": doc.status,
                "previous_error_code": doc.error_code,
                "previous_run": doc.run_no,
                "forced": force,
                "invoices": [
                    {
                        "id": str(i.id),
                        "review_status": i.review_status,
                        "version": i.version,
                        "invoice_number": i.invoice_number,
                        "total": dec(i.total),
                        "currency": i.currency,
                    }  # fmt: skip
                    for i in invoices
                ],
            },
        )
    )
    session.execute(
        update(Document)
        .where(Document.id == doc.id)
        .values(
            status="queued", stage=None, pages_done=0, page_count=None, segment_count=None,
            error_code=None, error_detail=None, completed_at=None, run_no=Document.run_no + 1,
        )
    )  # fmt: skip
    session.commit()
    session.refresh(doc)
    log.info("document.reprocess_queued", document_id=str(doc.id), run_no=doc.run_no, forced=force)
    return doc
