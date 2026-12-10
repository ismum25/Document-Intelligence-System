"""Task wrappers: failures become error codes (never driver text), retries, poison messages."""

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db.models import Document, Job
from app.pipeline import ingest
from app.services.progress import get_sync_redis
from app.workers import tasks
from tests.conftest import StoredDoc


def _doc(session: Session, doc_id: Any) -> Document:
    session.expire_all()
    doc = session.get(Document, doc_id)
    assert doc is not None
    return doc


def test_unexpected_error_is_generic_internal_error(
    stored_doc: Callable[..., StoredDoc], wsession: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("Failing row contains (SECRET invoice text)")

    monkeypatch.setattr(ingest, "ingest_document", boom)
    doc = stored_doc("digital_invoice.pdf")
    tasks.ingest_document.apply(args=[str(doc.id)]).get()
    row = _doc(wsession, doc.id)
    assert (row.status, row.error_code) == ("failed", "INTERNAL_ERROR")
    assert row.error_detail == "Processing failed unexpectedly"
    job = wsession.scalars(select(Job).where(Job.document_id == doc.id)).one()
    assert (job.status, job.error_code) == ("failed", "INTERNAL_ERROR") and job.finished_at


def test_transient_errors_retry_then_fail(
    stored_doc: Callable[..., StoredDoc], wsession: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def db_down(*_: Any, **__: Any) -> None:
        calls["n"] += 1
        raise OperationalError("select 1", {}, Exception("connection refused"))

    monkeypatch.setattr(ingest, "ingest_document", db_down)
    doc = stored_doc("digital_invoice.pdf")
    try:
        tasks.ingest_document.apply(args=[str(doc.id)]).get()
    except Exception:  # noqa: S110 (eager retries surface as Retry on some celery versions)
        pass
    assert calls["n"] == tasks.MAX_RETRIES + 1
    row = _doc(wsession, doc.id)
    assert (row.status, row.error_code) == ("failed", "INTERNAL_ERROR")
    attempts = sorted(
        j.attempt for j in wsession.scalars(select(Job).where(Job.document_id == doc.id))
    )
    assert attempts == [1, 2, 3, 4]


def test_poison_message_stops_after_repeated_deliveries(
    stored_doc: Callable[..., StoredDoc], wsession: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = {"n": 0}
    monkeypatch.setattr(
        ingest, "ingest_document", lambda *_, **__: ran.__setitem__("n", ran["n"] + 1)
    )
    doc = stored_doc("digital_invoice.pdf")
    get_sync_redis().set("deliveries:poison-task-1", tasks.MAX_DELIVERIES)
    tasks.ingest_document.apply(args=[str(doc.id)], task_id="poison-task-1").get()
    assert ran["n"] == 0
    row = _doc(wsession, doc.id)
    assert (row.status, row.error_code) == ("failed", "CORRUPT_FILE")


def test_worker_lost_jobs_are_closed_on_redelivery(
    stored_doc: Callable[..., StoredDoc], wsession: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-13: a delivery killed mid-task left its jobs row 'running' forever."""
    monkeypatch.setattr(ingest, "ingest_document", lambda *_, **__: None)
    doc = stored_doc("digital_invoice.pdf")
    first_job, _ = tasks._start_job(doc.id, "ingest", 1, "redelivered-task-1")  # worker dies here
    tasks.ingest_document.apply(args=[str(doc.id)], task_id="redelivered-task-1").get()
    wsession.expire_all()
    lost = wsession.get(Job, first_job)
    assert lost is not None and (lost.status, lost.error_code) == ("failed", "WORKER_LOST")
