"""Accept an upload batch: store each file (size-capped, hashed), sniff it, optionally scan it,
record every file (rejected ones as failed, never dropped), commit, and only then enqueue.

Each file is its own transaction: an error part-way through a batch never leaves stored objects
without a row, and the per-object advisory lock is held for one short insert, never across a
sniff or a virus scan (so two batches can't deadlock and a purge never waits on a scan).
"""

from __future__ import annotations

import re
import socket
import struct
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import UUID

import anyio
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.security import utcnow
from app.db.models import Batch, Document
from app.pipeline.filetype import rejected, sniff
from app.schemas.documents import BatchOut, UploadedDocument
from app.services.retention import lock_object_async, object_in_use_async
from app.storage import LocalStorage
from app.workers.celery_app import enqueue

log = structlog.get_logger(__name__)

_UNSAFE_NAME = re.compile(r'[\x00-\x1f\x7f"<>]')
CLAMD_TIMEOUT_S = 30
CLAMD_CHUNK = 64 * 1024


class IncomingFile(Protocol):
    """What we need from a multipart part (FastAPI's UploadFile fits)."""

    filename: str | None
    size: int | None
    file: BinaryIO


def strip_format_chars(text: str) -> str:
    """Remove Unicode format characters (category Cf), e.g. bidi overrides that make
    'a\u202egnp.pdf' display as 'afdp.png'."""
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def sanitize_filename(name: str | None) -> str:
    """Display name only (storage keys never use it): last path part, no control/format chars."""
    cleaned = strip_format_chars(unicodedata.normalize("NFC", name or ""))
    cleaned = re.split(r"[\\/]", cleaned)[-1]
    cleaned = _UNSAFE_NAME.sub("", cleaned).strip(" .")
    return cleaned[:255] or "upload"


def scan_with_clamav(path: Path, address: str) -> None:
    """Stream the file to clamd (INSTREAM). MALWARE_DETECTED on a hit; 503 if clamd is down."""
    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=CLAMD_TIMEOUT_S) as sock:
            sock.sendall(b"zINSTREAM\0")
            with path.open("rb") as fh:
                while chunk := fh.read(CLAMD_CHUNK):
                    sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.sendall(struct.pack(">I", 0))
            reply = b""
            while not reply.endswith(b"\0") and len(reply) < 4096:
                part = sock.recv(1024)
                if not part:
                    break
                reply += part
    except OSError as exc:
        log.error("upload.scan_unavailable", error_type=type(exc).__name__)
        raise AppError(ErrorCode.QUEUE_FULL, 503, "Virus scanning is unavailable, try again later",
                       headers={"Retry-After": "30"}) from exc  # fmt: skip
    if b"FOUND" in reply:
        raise rejected(ErrorCode.MALWARE_DETECTED, "The file was flagged by the virus scanner")
    if not reply.rstrip(b"\0").endswith(b"OK"):
        log.error("upload.scan_error")
        raise AppError(ErrorCode.QUEUE_FULL, 503, "Virus scanning failed, try again later",
                       headers={"Retry-After": "30"})  # fmt: skip


async def _check_file(storage: LocalStorage, settings: Settings, key: str) -> tuple[str, str]:
    path = storage.path(key)
    detected = await run_in_threadpool(sniff, path)
    if settings.clamav_address:
        await run_in_threadpool(scan_with_clamav, path, settings.clamav_address)
    return detected.kind, detected.mime


async def _discard_if_unused(
    session: AsyncSession, storage: LocalStorage, key: str, document_id: UUID | None
) -> bool:
    """Delete a just-stored object unless a live document uses it (caller commits)."""
    await lock_object_async(session, key)
    exclude = document_id or UUID(int=0)
    if await object_in_use_async(session, key, exclude):
        return False
    storage.delete(key)
    return True


async def open_batch(session: AsyncSession, user_id: UUID) -> BatchOut:
    """Create (and commit) the batch row; files are added to it by `accept_upload`."""
    batch = Batch(created_by=user_id)
    session.add(batch)
    await session.commit()
    return BatchOut(batch_id=batch.id, documents=[])


async def accept_upload(
    session: AsyncSession,
    storage: LocalStorage,
    settings: Settings,
    files: Sequence[IncomingFile],
    batch: BatchOut,
) -> BatchOut:
    """Store, check and record every file of one batch; enqueue each file after its commit.

    Each committed file is appended to `batch.documents` at once, so if a later file raises, the
    caller still knows (and can replay under the Idempotency-Key) what was already accepted. A
    virus-scanner outage fails the affected files with a retryable message instead of the batch.
    """
    max_bytes = settings.max_upload_mb * 1024 * 1024
    scanner_down: AppError | None = None
    for upload in files:
        doc = Document(
            batch_id=batch.batch_id, original_filename=sanitize_filename(upload.filename),
            detected_type="unsupported", mime_type="application/octet-stream",
            size_bytes=upload.size or 0, status="queued",
        )  # fmt: skip
        try:
            stored = await run_in_threadpool(storage.save_stream, upload.file, max_bytes)
        except AppError as exc:  # FILE_TOO_LARGE: nothing stored
            _reject(doc, exc)
            session.add(doc)
            await session.commit()
            batch.documents.append(_uploaded(doc))
            continue
        doc.sha256, doc.storage_key, doc.size_bytes = stored.sha256, stored.key, stored.size
        try:
            try:
                if scanner_down is not None:
                    raise scanner_down
                doc.detected_type, doc.mime_type = await _check_file(storage, settings, stored.key)
            except AppError as exc:
                if exc.http_status == 503:  # scanner down: not this file's fault, retry it later
                    scanner_down = exc
                    exc = AppError(exc.code, 503, "Virus scanning was unavailable; upload this "
                                   "file again in a few minutes")  # fmt: skip
                _reject(doc, exc)
                session.add(doc)
                await session.flush()
                if await _discard_if_unused(session, storage, stored.key, doc.id):
                    doc.file_purged_at = utcnow()  # rejected content isn't kept
                await session.commit()
                batch.documents.append(_uploaded(doc))
                continue
            await lock_object_async(session, stored.key)
            # A purge of an older duplicate could have removed this shared object meanwhile.
            if not storage.path(stored.key).exists():
                upload.file.seek(0)
                await run_in_threadpool(storage.save_stream, upload.file, max_bytes)
            doc.duplicate_of = await session.scalar(
                select(Document.id)
                .where(Document.sha256 == stored.sha256)
                .order_by(Document.created_at, Document.id)
                .limit(1)
            )
            session.add(doc)
            await session.commit()  # releases the lock
        except BaseException:
            await session.rollback()  # the commit is the try's last step: this file has no row
            with anyio.CancelScope(shield=True):
                await _discard_if_unused(session, storage, stored.key, None)
                await session.commit()
            raise
        batch.documents.append(_uploaded(doc))
        log.info(
            "upload.accepted",
            document_id=str(doc.id),
            detected_type=doc.detected_type,
            size_bytes=doc.size_bytes,
            duplicate=doc.duplicate_of is not None,
        )
        try:  # only after the commit: a worker never sees a missing row
            await run_in_threadpool(enqueue, "ingest_document", str(doc.id))
        except Exception:  # broker down: the row stays queued; `cli reprocess` re-sends it
            log.error("upload.enqueue_failed", document_id=str(doc.id), exc_info=True)
    log.info(
        "upload.batch",
        batch_id=str(batch.batch_id),
        files=len(batch.documents),
        queued=sum(d.status == "queued" for d in batch.documents),
    )
    return batch


def _uploaded(doc: Document) -> UploadedDocument:
    return UploadedDocument(
        id=doc.id, original_filename=doc.original_filename, status=doc.status,
        error_code=doc.error_code, error_detail=doc.error_detail, duplicate_of=doc.duplicate_of,
    )  # fmt: skip


def _reject(doc: Document, exc: AppError) -> None:
    doc.status = "failed"
    doc.error_code = exc.code.value
    doc.error_detail = exc.detail
    doc.completed_at = utcnow()
    log.info("upload.rejected", reason=exc.code.value, size_bytes=doc.size_bytes)
