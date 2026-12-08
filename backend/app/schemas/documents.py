"""Document, batch and history responses. Explicit allow-lists: no storage keys, paths or hashes."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from app.db.models import Document, Job, ProcessingEvent

DocumentStatus = Literal["queued", "processing", "completed", "needs_review", "failed"]
DetectedKind = Literal["pdf", "image", "xlsx", "xls", "csv", "unsupported"]


class DocumentOut(BaseModel):
    id: UUID
    batch_id: UUID
    original_filename: str
    detected_type: DetectedKind
    mime_type: str
    size_bytes: int
    status: DocumentStatus
    stage: str | None
    page_count: int | None
    pages_done: int
    error_code: str | None
    error_detail: str | None
    duplicate_of: UUID | None
    file_available: bool
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None

    @classmethod
    def of(cls, doc: Document) -> DocumentOut:
        return cls(
            id=doc.id,
            batch_id=doc.batch_id,
            original_filename=doc.original_filename,
            detected_type=doc.detected_type,
            mime_type=doc.mime_type,
            size_bytes=doc.size_bytes,
            status=doc.status,
            stage=doc.stage,
            page_count=doc.page_count,
            pages_done=doc.pages_done,
            error_code=doc.error_code,
            error_detail=doc.error_detail,
            duplicate_of=doc.duplicate_of,
            file_available=doc.storage_key is not None and doc.file_purged_at is None,
            created_at=doc.created_at,
            updated_at=doc.updated_at,
            completed_at=doc.completed_at,
        )


class UploadedDocument(BaseModel):
    id: UUID
    original_filename: str
    status: DocumentStatus
    error_code: str | None
    error_detail: str | None
    duplicate_of: UUID | None


class BatchOut(BaseModel):
    """202 response to an upload: one entry per file, accepted or rejected (never dropped)."""

    batch_id: UUID
    documents: list[UploadedDocument]


class EventOut(BaseModel):
    event: str
    detail: dict[str, Any] | None
    duration_ms: int | None
    job_id: int | None
    user_id: UUID | None
    created_at: datetime

    @classmethod
    def of(cls, e: ProcessingEvent) -> EventOut:
        return cls(
            event=e.event, detail=e.detail, duration_ms=e.duration_ms, job_id=e.job_id,
            user_id=e.user_id, created_at=e.created_at,
        )  # fmt: skip


class JobOut(BaseModel):
    id: int
    stage: str
    attempt: int
    status: str
    error_code: str | None
    started_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, j: Job) -> JobOut:
        return cls(
            id=j.id, stage=j.stage, attempt=j.attempt, status=j.status, error_code=j.error_code,
            started_at=j.started_at, finished_at=j.finished_at,
        )  # fmt: skip


class HistoryOut(BaseModel):
    events: list[EventOut]
    jobs: list[JobOut]
