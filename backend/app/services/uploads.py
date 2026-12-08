"""Accept an upload batch: store each file (size-capped, hashed), sniff it, optionally scan it,
record every file (rejected ones as failed, never dropped), commit, and only then enqueue."""

from __future__ import annotations

import re
import socket
import struct
import unicodedata
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import UUID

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


def sanitize_filename(name: str | None) -> str:
    """Display name only (storage keys never use it): last path part, no control chars."""
    cleaned = unicodedata.normalize("NFC", name or "")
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


async def accept_upload(
    session: AsyncSession,
    storage: LocalStorage,
    settings: Settings,
    files: list[IncomingFile],
    user_id: UUID,
) -> BatchOut:
    """Store, check and record every file of one batch; enqueue ingestion after the commit."""
    batch = Batch(created_by=user_id)
    session.add(batch)
    await session.flush()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    docs: list[Document] = []
    for upload in files:
        doc = Document(
            batch_id=batch.id, original_filename=sanitize_filename(upload.filename),
            detected_type="unsupported", mime_type="application/octet-stream",
            size_bytes=upload.size or 0, status="queued",
        )  # fmt: skip
        docs.append(doc)
        try:
            stored = await run_in_threadpool(storage.save_stream, upload.file, max_bytes)
        except AppError as exc:  # FILE_TOO_LARGE: nothing stored
            _reject(doc, exc)
            session.add(doc)
            continue
        doc.sha256, doc.storage_key, doc.size_bytes = stored.sha256, stored.key, stored.size
        # A purge of an older duplicate could have removed this shared object meanwhile.
        await lock_object_async(session, stored.key)
        if not storage.path(stored.key).exists():
            upload.file.seek(0)
            await run_in_threadpool(storage.save_stream, upload.file, max_bytes)
        session.add(doc)
        await session.flush()
        try:
            doc.detected_type, doc.mime_type = await _check_file(storage, settings, stored.key)
        except AppError as exc:
            if exc.http_status == 503:
                raise
            _reject(doc, exc)
            if not await object_in_use_async(session, stored.key, doc.id):
                storage.delete(stored.key)  # rejected content isn't kept
            doc.file_purged_at = utcnow()
            continue
        doc.duplicate_of = await session.scalar(
            select(Document.id)
            .where(Document.sha256 == stored.sha256, Document.id != doc.id)
            .order_by(Document.created_at, Document.id)
            .limit(1)
        )
        log.info(
            "upload.accepted",
            document_id=str(doc.id),
            detected_type=doc.detected_type,
            size_bytes=doc.size_bytes,
            duplicate=doc.duplicate_of is not None,
        )
    await session.commit()
    queued = [d.id for d in docs if d.status == "queued"]
    for document_id in queued:  # only after the commit: a worker never sees a missing row
        try:
            await run_in_threadpool(enqueue, "ingest_document", str(document_id))
        except Exception:  # broker down: rows stay queued; `cli reprocess` re-sends them
            log.error("upload.enqueue_failed", document_id=str(document_id), exc_info=True)
    log.info("upload.batch", batch_id=str(batch.id), files=len(docs), queued=len(queued))
    return BatchOut(
        batch_id=batch.id,
        documents=[
            UploadedDocument(
                id=d.id,
                original_filename=d.original_filename,
                status=d.status,
                error_code=d.error_code,
                error_detail=d.error_detail,
                duplicate_of=d.duplicate_of,
            )  # fmt: skip
            for d in docs
        ],
    )


def _reject(doc: Document, exc: AppError) -> None:
    doc.status = "failed"
    doc.error_code = exc.code.value
    doc.error_detail = exc.detail
    doc.completed_at = utcnow()
    log.info("upload.rejected", reason=exc.code.value, size_bytes=doc.size_bytes)
