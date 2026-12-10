"""Progress: update the documents row, then publish a small event for SSE subscribers.

Events carry IDs, counts, stage and status names only, never document text. Page-count
updates are throttled to 2 per second per document; stage/status changes always go out.
"""

from __future__ import annotations

import json
from functools import cache
from typing import Any
from uuid import UUID

import structlog
from redis import Redis
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import Document, Page

log = structlog.get_logger(__name__)

THROTTLE_MS = 500
TERMINAL = frozenset({"completed", "needs_review", "failed"})


@cache
def get_sync_redis() -> Redis:
    """Worker-side Redis client, created lazily (after the prefork fork) once per process."""
    return Redis.from_url(
        get_settings().redis_url.get_secret_value(),
        decode_responses=True,
        socket_timeout=5,
        socket_connect_timeout=5,
        health_check_interval=30,
    )


def doc_channel(document_id: UUID | str) -> str:
    return f"progress:doc:{document_id}"


def batch_channel(batch_id: UUID | str) -> str:
    return f"progress:batch:{batch_id}"


def event_of(doc: Document) -> dict[str, Any]:
    """The public progress shape of a document (also the SSE snapshot entry)."""
    return {
        "document_id": str(doc.id),
        "batch_id": str(doc.batch_id),
        "status": doc.status,
        "stage": doc.stage,
        "pages_done": doc.pages_done,
        "page_count": doc.page_count,
        "error_code": doc.error_code,
    }


def publish(
    session: Session,
    redis: Redis,
    document_id: UUID,
    *,
    recount_pages: bool = False,
    run_no: int | None = None,
    **changes: Any,
) -> dict[str, Any] | None:
    """Apply `changes` (status, stage, page_count, error_code, ...) and notify subscribers.

    With `run_no`, nothing happens (None is returned) if the document has moved on to another
    processing run, so a stale task can't overwrite or fail the current one.
    """
    values = dict(changes)
    if recount_pages:
        current_run = select(Document.run_no).where(Document.id == document_id).scalar_subquery()
        values["pages_done"] = (
            select(func.count())
            .where(Page.document_id == document_id, Page.run_no == current_run)
            .scalar_subquery()
        )
    conditions = [Document.id == document_id]
    if run_no is not None:
        conditions.append(Document.run_no == run_no)
    doc = session.execute(
        update(Document).where(*conditions).values(**values).returning(Document)
    ).scalar_one_or_none()
    session.commit()
    if doc is None:
        log.info("progress.stale_run_ignored", run_no=run_no)
        return None
    event = event_of(doc)
    important = bool({"status", "stage", "error_code"} & changes.keys())
    if important or redis.set(f"progress:throttle:{document_id}", 1, px=THROTTLE_MS, nx=True):
        payload = json.dumps(event)
        redis.publish(doc_channel(document_id), payload)
        redis.publish(batch_channel(doc.batch_id), payload)
        log.debug(
            "progress.published",
            status=event["status"],
            stage=event["stage"],
            pages_done=event["pages_done"],
            page_count=event["page_count"],
        )
    return event
