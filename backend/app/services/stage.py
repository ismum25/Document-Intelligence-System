"""Exactly-once stage transitions (compare-and-set in Postgres, not a Celery chord)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models import Document, Page

log = structlog.get_logger(__name__)


def advance(
    session: Session,
    document_id: UUID,
    from_stage: str | None,
    to_stage: str,
    *,
    run_no: int | None = None,
    **values: Any,
) -> bool:
    """Move the document from `from_stage` to `to_stage` (plus `values`, in the same update).

    Only one concurrent caller can win; with `run_no`, a task from an older run never wins.
    """
    current = Document.stage.is_(None) if from_stage is None else Document.stage == from_stage
    conditions = [Document.id == document_id, current]
    if run_no is not None:
        conditions.append(Document.run_no == run_no)
    won = session.execute(
        update(Document).where(*conditions).values(stage=to_stage, **values).returning(Document.id)
    ).first()
    session.commit()
    if won:
        log.info("stage.advanced", from_stage=from_stage, to_stage=to_stage)
    return won is not None


def pages_done(session: Session, document_id: UUID) -> int:
    """Pages written by the document's current processing run."""
    run_no = select(Document.run_no).where(Document.id == document_id).scalar_subquery()
    count = session.scalar(
        select(func.count()).where(Page.document_id == document_id, Page.run_no == run_no)
    )
    return int(count or 0)


def all_pages_done(session: Session, document_id: UUID) -> bool:
    """True once every page of the current run has text."""
    page_count = session.scalar(select(Document.page_count).where(Document.id == document_id))
    return page_count is not None and pages_done(session, document_id) >= page_count
