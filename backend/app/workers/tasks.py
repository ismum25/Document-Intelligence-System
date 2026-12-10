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
from typing import Any, cast
from uuid import UUID

import structlog
from celery import Task
from celery.exceptions import SoftTimeLimitExceeded
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import select, update
from sqlalchemy.exc import InterfaceError, OperationalError

from app.ai.budget import BudgetGuard
from app.ai.providers.base import ProviderConfigError, ProviderRetryable
from app.core.config import get_settings
from app.core.errors import AppError, ErrorCode
from app.core.logging import bind_context
from app.core.security import utcnow
from app.db.models import Document, Job, ProcessingEvent
from app.db.session import worker_session
from app.pipeline import ingest
from app.services.progress import get_sync_redis
from app.services.retention import purge_older_than
from app.storage import get_storage
from app.workers.celery_app import celery_app, enqueue

log = structlog.get_logger(__name__)

RETRYABLE = (OperationalError, InterfaceError, RedisConnectionError, RedisTimeoutError)
MAX_RETRIES = 3
LLM_BACKOFF_S = (60, 300, 900)  # both providers down: retry after 1, 5, 15 minutes
BUDGET_RECHECK_S = 3000  # under the 1 h visibility timeout; the budget is re-checked on wake
MAX_DELIVERIES = MAX_RETRIES + 2  # beyond this the worker died on it repeatedly (OOM, hard limit)


def _backoff(retries: int) -> int:
    return int(min(600, 5 * 3**retries) * random.uniform(0.8, 1.2))  # noqa: S311 (jitter)


def _start_job(document_id: UUID, stage: str, attempt: int, task_id: str | None) -> tuple[int, int]:
    """Open a `jobs` row; returns (job_id, the document's current run_no).

    A `running` row left by an earlier delivery of the same Celery task means that worker died
    mid-task (OOM, hard time limit): it is closed as WORKER_LOST.
    """
    with worker_session() as session:
        if task_id:
            session.execute(
                update(Job)
                .where(Job.celery_task_id == task_id, Job.status == "running")
                .values(status="failed", error_code="WORKER_LOST", finished_at=utcnow())
            )
        current_run = session.scalar(select(Document.run_no).where(Document.id == document_id))
        job = Job(
            document_id=document_id, stage=stage, attempt=attempt, status="running",
            celery_task_id=task_id,
        )  # fmt: skip
        session.add(job)
        session.flush()
        session.add(ProcessingEvent(document_id=document_id, job_id=job.id, event="stage_started"))
        session.commit()
        return job.id, int(current_run or 0)


def _finish_job(
    document_id: UUID, job_id: int, outcome: str, duration_ms: int, error_code: str | None
) -> None:
    with worker_session() as session:
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(
                status="succeeded"
                if outcome in ("succeeded", "stale_skipped", "deferred")
                else "failed",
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


def run_task(
    task: Task,
    stage: str,
    document_id: str,
    work: Callable[[int], str | None],
    run_no: int | None = None,
) -> None:
    """Job bookkeeping, timing, logging and error mapping around one task run of `work(run_no)`.

    `run_no` is the processing run the message belongs to (None: the current one). A message
    from an older run is skipped, and failures only ever mark their own run failed.
    """
    request = task.request
    doc_id = UUID(document_id)
    attempt = request.retries + 1
    structlog.contextvars.clear_contextvars()
    bind_context(task=task.name, document_id=document_id)
    started = time.perf_counter()
    outcome, error_code = "succeeded", None
    try:
        job_id, current_run = _start_job(doc_id, stage, attempt, request.id)
    except RETRYABLE as exc:
        _retry_or_give_up(task, exc, doc_id, run_no)
        return
    run = run_no if run_no is not None else current_run
    bind_context(job_id=job_id, run_no=run)
    log.info("task.start", attempt=attempt)
    try:
        if run != current_run:
            outcome = "stale_skipped"
            log.info("task.stale_run", current_run=current_run)
        elif _redelivered_too_often(request.id):
            raise AppError(ErrorCode.CORRUPT_FILE, 422, "Processing this file kept crashing")
        else:
            outcome = work(run) or "succeeded"
    except ProviderConfigError:
        outcome, error_code = "failed", ErrorCode.LLM_CONFIG_ERROR.value
        log.error("task.failed", error_code=error_code)
        ingest.mark_failed(doc_id, error_code, "The AI service rejected our configuration; an "
                           "admin must fix it, then reprocess", run)  # fmt: skip
    except ProviderRetryable:
        if request.retries < MAX_RETRIES:
            _finish_quietly(doc_id, job_id, "retried", started, None)
            countdown = LLM_BACKOFF_S[min(request.retries, len(LLM_BACKOFF_S) - 1)]
            log.warning("task.retry", error_type="ProviderRetryable", countdown_s=countdown)
            raise task.retry(countdown=countdown, max_retries=MAX_RETRIES) from None
        outcome, error_code = "failed", ErrorCode.LLM_UNAVAILABLE.value
        log.error("task.failed", error_code=error_code)
        ingest.mark_failed(doc_id, error_code, "The AI services were unavailable; reprocess "
                           "it later", run)  # fmt: skip
    except AppError as exc:  # the file itself is the problem
        outcome, error_code = "failed", exc.code.value
        log.warning("task.file_rejected", error_code=error_code)
        ingest.mark_failed(doc_id, error_code, exc.detail, run)
    except RETRYABLE as exc:
        outcome = "retried" if request.retries < MAX_RETRIES else "failed"
        error_code = None if outcome == "retried" else ErrorCode.INTERNAL_ERROR.value
        _finish_quietly(doc_id, job_id, outcome, started, error_code)
        _retry_or_give_up(task, exc, doc_id, run)
        return
    except Exception:
        outcome, error_code = "failed", ErrorCode.INTERNAL_ERROR.value
        log.error("task.failed", error_code=error_code, exc_info=True)
        ingest.mark_failed(doc_id, error_code, "Processing failed unexpectedly", run)
    _finish_quietly(doc_id, job_id, outcome, started, error_code)


def _finish_quietly(
    doc_id: UUID, job_id: int, outcome: str, started: float, error_code: str | None
) -> None:
    duration_ms = round((time.perf_counter() - started) * 1000)
    try:
        _finish_job(doc_id, job_id, outcome, duration_ms, error_code)
    except RETRYABLE:
        log.warning("job.finish_failed")
    finally:
        log.info("task.end", outcome=outcome, error_code=error_code, duration_ms=duration_ms)


def _retry_or_give_up(task: Task, exc: Exception, doc_id: UUID, run_no: int | None) -> None:
    """Transient infrastructure error: retry with backoff, or fail the run after the last try."""
    if task.request.retries < MAX_RETRIES:
        countdown = _backoff(task.request.retries)
        log.warning("task.retry", error_type=type(exc).__name__, countdown_s=countdown)
        raise task.retry(exc=exc, countdown=countdown, max_retries=MAX_RETRIES) from None
    code = ErrorCode.INTERNAL_ERROR.value
    log.error("task.failed", error_code=code, exc_info=exc)
    try:
        ingest.mark_failed(
            doc_id, code, "A temporary problem stopped processing; reprocess it", run_no
        )
    except RETRYABLE:
        log.error("task.mark_failed_failed")  # the stale-processing recovery CLI covers this


@celery_app.task(name="ingest_document", bind=True, soft_time_limit=280, time_limit=300)
def ingest_document(self: Task, document_id: str, run_no: int | None = None) -> None:
    """Re-sniff, validate, count pages and fan out page ranges (or parse sheets)."""

    def work(run: int) -> None:
        try:
            ingest.ingest_document(
                UUID(document_id), enqueue, run_no=run, resume=self.request.retries > 0
            )
        except SoftTimeLimitExceeded as exc:
            raise AppError(
                ErrorCode.PROCESSING_TIMEOUT, 422, "Reading this file took too long"
            ) from exc

    run_task(self, "ingest", document_id, work, run_no)


@celery_app.task(name="process_page_range", bind=True, soft_time_limit=140, time_limit=150)
def process_page_range(
    self: Task, document_id: str, first: int, last: int, run_no: int | None = None
) -> None:
    """Text for pages first..last; on the soft time limit, hand the rest to a new task."""

    def work(run: int) -> None:
        done = first - 1
        try:
            for done in ingest.process_pages(UUID(document_id), first, last, run):  # noqa: B007
                pass
        except SoftTimeLimitExceeded as exc:
            if done < first:  # not even one page fit in the limit
                raise AppError(ErrorCode.PROCESSING_TIMEOUT, 422, "A page took too long") from exc
            enqueue("process_page_range", document_id, done + 1, last, run)
            log.warning("pages.continued", next_page=done + 1, last=last)
            return
        ingest.after_pages(UUID(document_id), run, enqueue)

    run_task(self, "pages", document_id, work, run_no)


@celery_app.task(name="finalize_document", bind=True, soft_time_limit=50, time_limit=60)
def finalize_document(self: Task, document_id: str, run_no: int | None = None) -> None:
    """Set completed/needs_review, completed_at, and send the final progress event."""

    def work(run: int) -> None:
        ingest.finalize_document(UUID(document_id), run)

    run_task(self, "finalize", document_id, work, run_no)


@celery_app.task(name="segment_document", bind=True, soft_time_limit=240, time_limit=270)
def segment_document(self: Task, document_id: str, run_no: int | None = None) -> None:
    """Split into invoices (LLM tie-breaks), store ledger rows, queue one extraction each."""
    from app.ai.router import get_router
    from app.pipeline import segment

    def work(run: int) -> None:
        try:
            segment.segment_document(UUID(document_id), run, _router_or_none(get_router), enqueue)
        except SoftTimeLimitExceeded as exc:
            raise ProviderRetryable("segmentation timed out") from exc

    run_task(self, "segment", document_id, work, run_no)


def _router_or_none(factory: Callable[[], object]) -> Any:
    try:
        return factory()
    except ProviderConfigError:  # no provider configured: heuristics and synonyms only
        log.warning("llm.no_provider")
        return None


@celery_app.task(name="extract_segment", bind=True, soft_time_limit=420, time_limit=450)
def extract_segment(
    self: Task, document_id: str, segment_no: int, first: int, last: int,
    run_no: int | None = None,
) -> None:  # fmt: skip
    """LLM extraction of one invoice segment (fallback chain, grounding, one recheck)."""
    from app.ai import extract
    from app.ai.router import get_router

    def work(run: int) -> str | None:
        if BudgetGuard(get_sync_redis(), get_settings()).daily_exhausted():
            wait = min(BUDGET_RECHECK_S, BudgetGuard.seconds_until_tomorrow())
            log.error("budget.extraction_paused", error_code="BUDGET_EXCEEDED", retry_in_s=wait)
            enqueue("extract_segment", document_id, segment_no, first, last, run, countdown=wait)
            return "deferred"
        try:
            extract.extract_segment(UUID(document_id), segment_no, first, last, run, get_router())
        except SoftTimeLimitExceeded as exc:
            raise ProviderRetryable("extraction timed out") from exc
        extract.after_extract(UUID(document_id), run, enqueue)
        return None

    run_task(self, "extract", document_id, work, run_no)


@celery_app.task(name="validate_document", bind=True, soft_time_limit=300, time_limit=330)
def validate_document(self: Task, document_id: str, run_no: int | None = None) -> None:
    """Rules, duplicates and reconciliation for every invoice; then indexing."""
    from app.services import stage
    from app.validation.engine import validate_document as validate

    def work(run: int) -> None:
        doc_id = UUID(document_id)
        with worker_session() as session:
            if validate(session, doc_id, run, get_settings(), _republish) is None:
                log.info("validate.skipped", reason="stale run or stage")
                return
            if stage.advance(session, doc_id, "validating", "indexing", run_no=run):
                enqueue("index_document", document_id, run)
                ingest.publish_quietly(
                    session, get_sync_redis(), doc_id, run_no=run, stage="indexing"
                )

    run_task(self, "validate", document_id, work, run_no)


def _republish(document_id: UUID) -> None:
    """Another document's status changed (late ledger): tell its subscribers."""
    from app.services import progress

    with worker_session() as session:
        status = session.scalar(select(Document.status).where(Document.id == document_id))
        try:
            if status is not None:
                progress.publish(session, get_sync_redis(), document_id, status=status)
        except RETRYABLE:
            session.rollback()


@celery_app.task(name="index_document", bind=True, soft_time_limit=600, time_limit=660)
def index_document(self: Task, document_id: str, run_no: int | None = None) -> None:
    """Search chunks and embeddings; then finalize."""
    from app.search.embed import get_embedder
    from app.search.indexer import index_document as build_index

    def work(run: int) -> None:
        if build_index(UUID(document_id), run, get_embedder()) is not None:
            enqueue("finalize_document", document_id, run)

    run_task(self, "index", document_id, work, run_no)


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
