"""Stored objects are content-addressed and shared between duplicate uploads.

Before an object is deleted (retention purge, rejected upload), every live user of its key is
checked under an advisory lock on the key; writers take the same lock and re-store the bytes
if a purge removed them in between, so a duplicate never loses its file.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import structlog
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.security import utcnow
from app.db.models import Document, Page, ProcessingEvent
from app.storage import LocalStorage, Storage

log = structlog.get_logger(__name__)


def _lock_stmt(key: str):  # type: ignore[no-untyped-def]  # SQLAlchemy Select
    return select(func.pg_advisory_xact_lock(func.hashtext(key)))


def lock_object(session: Session, key: str) -> None:
    """Serialise users of `key` until the transaction ends."""
    session.execute(_lock_stmt(key))


async def lock_object_async(session: AsyncSession, key: str) -> None:
    """`lock_object` for the API's async session."""
    await session.execute(_lock_stmt(key))


def _in_use_query(key: str, exclude_document_id: UUID):  # type: ignore[no-untyped-def]
    live_doc = and_(
        Document.storage_key == key,
        Document.file_purged_at.is_(None),
        Document.id != exclude_document_id,
    )
    live_page = exists().where(
        Page.image_key == key,
        Page.document_id != exclude_document_id,
        Page.document_id == Document.id,
        Document.file_purged_at.is_(None),
    )
    return select(or_(exists().where(live_doc), live_page))


def object_in_use(session: Session, key: str, exclude_document_id: UUID) -> bool:
    """Is `key` still the original or a page image of another unpurged document?"""
    return bool(session.scalar(_in_use_query(key, exclude_document_id)))


async def object_in_use_async(session: AsyncSession, key: str, exclude_document_id: UUID) -> bool:
    """`object_in_use` for the API's async session."""
    return bool(await session.scalar(_in_use_query(key, exclude_document_id)))


def purge_document_files(session: Session, storage: Storage, document_id: UUID) -> tuple[int, int]:
    """Delete a document's original and page images unless shared; mark it purged.

    Commits. Returns `(deleted, kept_shared)`. Extracted results and history are kept.
    """
    # FOR UPDATE: a concurrent reprocess (which also locks the row) can't start on a file that is
    # being deleted, and in-flight documents are never purged.
    doc = session.get(Document, document_id, with_for_update=True, populate_existing=True)
    if doc is None or doc.file_purged_at is not None or doc.status in ("queued", "processing"):
        session.rollback()
        return 0, 0
    keys = {
        k for k in session.scalars(select(Page.image_key).where(Page.document_id == doc.id)) if k
    }
    if doc.storage_key:
        keys.add(doc.storage_key)
    deleted = shared = 0
    for key in sorted(keys):  # fixed order: no lock-order deadlocks between purges
        lock_object(session, key)
        if object_in_use(session, key, doc.id):
            shared += 1
            continue
        storage.delete(key)
        deleted += 1
    session.execute(update(Page).where(Page.document_id == doc.id).values(image_key=None))
    doc.file_purged_at = utcnow()
    session.add(
        ProcessingEvent(
            document_id=doc.id,
            event="file_purged",
            detail={"objects_deleted": deleted, "objects_shared": shared},
        )
    )
    session.commit()
    log.info("retention.purged", document_id=str(doc.id), deleted=deleted, kept_shared=shared)
    return deleted, shared


def purge_older_than(session: Session, storage: Storage, days: int) -> int:
    """Purge originals and page images of documents older than `days`. Returns the count."""
    cutoff = utcnow() - timedelta(days=days)
    ids = list(
        session.scalars(
            select(Document.id).where(
                Document.created_at < cutoff,
                Document.file_purged_at.is_(None),
                Document.status.not_in(("queued", "processing")),
            )
        )
    )
    session.commit()
    for document_id in ids:
        purge_document_files(session, storage, document_id)
    swept = storage.sweep_tmp() if isinstance(storage, LocalStorage) else 0
    log.info("retention.done", older_than_days=days, documents=len(ids), tmp_swept=swept)
    return len(ids)
