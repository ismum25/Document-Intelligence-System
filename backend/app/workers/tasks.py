"""Thin Celery tasks. Each takes IDs only, records a `jobs` row and processing events, binds
document_id/job_id into the log context, calls the pipeline, and maps failures to ErrorCodes.

Exceptions never escape a task (Celery would log their repr, which may hold driver messages):
file problems and unexpected errors mark the document failed; transient infrastructure errors
retry with exponential backoff and jitter, at most 3 times.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import cast
from uuid import UUID

import structlog
from celery import Task
from celery.exceptions import SoftTimeLimitExceeded
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import update
from sqlalchemy.exc import InterfaceError, OperationalError

from app.core.config import get_settings
from app.core.errors import AppError, ErrorCode
from app.core.logging import bind_context
from app.core.security import utcnow
from app.db.models import Job, ProcessingEvent
from app.db.session import worker_session
from app.pipeline import ingest
from app.services.progress import get_sync_redis
from app.services.retention import purge_older_than
from app.storage import get_storage
from app.workers.celery_app import celery_app, enqueue

log = structlog.get_logger(__name__)

RETRYABLE = (OperationalError, InterfaceError, RedisConnectionError, RedisTimeoutError)
MAX_RETRIES = 3
MAX_DELIVERIES = MAX_RETRIES + 2  # beyond this the worker died on it repeatedly (OOM, hard limit)


def _backoff(retries: int) -> int:
    return int(min(600, 5 * 3**retries) * random.uniform(0.8, 1.2))  # noqa: S311 (jitter)


def _start_job(document_id: UUID, stage: str, attempt: int, task_id: str | None) -> int:
    with worker_session() as session:
        job = Job(
            document_id=document_id, stage=stage, attempt=attempt, status="running",
            celery_task_id=task_id,
        )  # fmt: skip
        session.add(job)
        session.flush()
        session.add(ProcessingEvent(document_id=document_id, job_id=job.id, event="stage_started"))
        session.commit()
        return job.id


def _finish_job(
    document_id: UUID, job_id: int, outcome: str, duration_ms: int, error_code: str | None
) -> None:
    with worker_session() as session:
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(
                status="succeeded" if outcome == "succeeded" else "failed",
                error_code=error_code,
                finished_at=utcnow(),
            )
        )
        session.add(
            ProcessingEvent(
                document_id=document_id,
                job_id=job_id,
                event="stage_finished" if outcome == "succeeded" else outcome,
                detail={"outcome": outcome, "error_code": error_code},
                duration_ms=duration_ms,
            )
        )
        session.commit()


def _redelivered_too_often(task_id: str | None) -> bool:
    if task_id is None:
        return False
    redis = get_sync_redis()
    key = f"deliveries:{task_id}"
    count = cast(int, redis.incr(key))
    redis.expire(key, 86_400)
    return count > MAX_DELIVERIES


def run_task(task: Task, stage: str, document_id: str, work: Callable[[], object]) -> None:
    """Job bookkeeping, timing, logging and error mapping around one task run of `work`."""
    request = task.request
    doc_id = UUID(document_id)
    attempt = request.retries + 1
    structlog.contextvars.clear_contextvars()
    bind_context(task=task.name, document_id=document_id)
    job_id = _start_job(doc_id, stage, attempt, request.id)
    bind_context(job_id=job_id)
    log.info("task.start", attempt=attempt)
    started = time.perf_counter()
    outcome, error_code = "succeeded", None
    try:
        if _redelivered_too_often(request.id):
            raise AppError(ErrorCode.CORRUPT_FILE, 422, "Processing this file kept crashing")
        work()
    except AppError as exc:  # the file itself is the problem
        outcome, error_code = "failed", exc.code.value
        log.warning("task.file_rejected", error_code=error_code)
        ingest.mark_failed(doc_id, error_code, exc.detail)
    except RETRYABLE as exc:
        if request.retries < MAX_RETRIES:
            countdown = _backoff(request.retries)
            outcome = "retried"
            log.warning("task.retry", error_type=type(exc).__name__, countdown_s=countdown)
            raise task.retry(exc=exc, countdown=countdown, max_retries=MAX_RETRIES) from None
        outcome, error_code = "failed", ErrorCode.INTERNAL_ERROR.value
        log.error("task.failed", error_code=error_code, exc_info=True)
        ingest.mark_failed(
            doc_id, error_code, "A temporary problem stopped processing; reprocess it"
        )
    except Exception:
        outcome, error_code = "failed", ErrorCode.INTERNAL_ERROR.value
        log.error("task.failed", error_code=error_code, exc_info=True)
        ingest.mark_failed(doc_id, error_code, "Processing failed unexpectedly")
    finally:
        duration_ms = round((time.perf_counter() - started) * 1000)
        try:
            _finish_job(doc_id, job_id, outcome, duration_ms, error_code)
        finally:
            log.info("task.end", outcome=outcome, error_code=error_code, duration_ms=duration_ms)


@celery_app.task(name="ingest_document", bind=True, soft_time_limit=280, time_limit=300)
def ingest_document(self: Task, document_id: str) -> None:
    """Re-sniff, validate, count pages and fan out page ranges (or parse sheets)."""

    def work() -> None:
        try:
            ingest.ingest_document(UUID(document_id), enqueue)
        except SoftTimeLimitExceeded as exc:
            raise AppError(
                ErrorCode.PROCESSING_TIMEOUT, 422, "Reading this file took too long"
            ) from exc

    run_task(self, "ingest", document_id, work)


@celery_app.task(name="process_page_range", bind=True, soft_time_limit=140, time_limit=150)
def process_page_range(self: Task, document_id: str, first: int, last: int) -> None:
    """Text for pages first..last; on the soft time limit, hand the rest to a new task."""

    def work() -> None:
        done = first - 1
        try:
            for done in ingest.process_pages(UUID(document_id), first, last):  # noqa: B007
                pass
        except SoftTimeLimitExceeded as exc:
            if done < first:  # not even one page fit in the limit
                raise AppError(ErrorCode.PROCESSING_TIMEOUT, 422, "A page took too long") from exc
            enqueue("process_page_range", document_id, done + 1, last)
            log.warning("pages.continued", next_page=done + 1, last=last)
            return
        ingest.after_pages(UUID(document_id), enqueue)

    run_task(self, "pages", document_id, work)


@celery_app.task(name="finalize_document", bind=True, soft_time_limit=50, time_limit=60)
def finalize_document(self: Task, document_id: str) -> None:
    """Set completed/needs_review, completed_at, and send the final progress event."""
    run_task(self, "finalize", document_id, lambda: ingest.finalize_document(UUID(document_id)))


@celery_app.task(name="purge_originals", bind=True, soft_time_limit=3500, time_limit=3600)
def purge_originals(self: Task, older_than_days: int) -> int:
    """Retention: delete originals and page images older than N days (results are kept)."""
    structlog.contextvars.clear_contextvars()
    bind_context(task=self.name)
    started = time.perf_counter()
    log.info("task.start", older_than_days=older_than_days)
    settings = get_settings()
    with worker_session() as session:
        count = purge_older_than(session, get_storage(settings.storage_root), older_than_days)
    log.info("task.end", documents=count, duration_ms=round((time.perf_counter() - started) * 1000))
    return count
