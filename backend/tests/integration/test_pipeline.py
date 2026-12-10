"""Ingestion end to end (tasks run inline): every fixture type becomes `pages` rows."""

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.logging import configure_logging
from app.db.models import Document, Job, Page, ProcessingEvent
from app.pipeline import ingest
from app.pipeline.filetype import XLS_MIME, XLSX_MIME
from app.services.reprocess import reset_for_reprocess
from app.storage import LocalStorage
from tests.conftest import StoredDoc

needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="container only")
Run = list[tuple[str, tuple[Any, ...]]]


def _run_ingest(inline: Run, doc_id: Any) -> None:
    from app.workers import tasks

    tasks.enqueue("ingest_document", str(doc_id))  # patched by inline_tasks


def _pages(session: Session, doc_id: Any) -> list[Page]:
    session.expire_all()
    return list(
        session.scalars(select(Page).where(Page.document_id == doc_id).order_by(Page.page_no))
    )


GOOD = [
    ("digital_invoice.pdf", "pdf", "application/pdf", 1, "text_layer", "INV-2026-001"),
    ("multi_invoice.pdf", "pdf", "application/pdf", 3, "text_layer", "INV-2026-001"),
    pytest.param(
        "scanned_invoice.pdf", "pdf", "application/pdf", 1, "ocr", "INVOICE", marks=needs_tesseract
    ),
    pytest.param("invoice.jpg", "image", "image/jpeg", 1, "ocr", "INVOICE", marks=needs_tesseract),
    pytest.param(
        "invoice.png", "image", "image/png", 1, "ocr", "INV-2026-001", marks=needs_tesseract
    ),
    pytest.param(
        "invoice_multipage.tiff", "image", "image/tiff", 2, "ocr", "INVOICE", marks=needs_tesseract
    ),
    ("workbook.xlsx", "xlsx", XLSX_MIME, 2, "spreadsheet", "Ledger!A2: INV-2026-001"),
    ("ledger.xls", "xls", XLS_MIME, 1, "spreadsheet", "INV-2026-011"),
    ("ledger_cp1252.csv", "csv", "text/csv", 1, "spreadsheet", "Müller & Söhne GmbH"),
]


@pytest.mark.parametrize(("name", "kind", "mime", "pages", "source", "needle"), GOOD)
def test_fixture_becomes_pages(
    name: str,
    kind: str,
    mime: str,
    pages: int,
    source: str,
    needle: str,
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: Run,
    wsession: Session,
    storage: LocalStorage,
    make_settings: Callable[..., Settings],
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "worker.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    doc = stored_doc(name, kind=kind, mime=mime)
    _run_ingest(inline_tasks, doc.id)

    rows = _pages(wsession, doc.id)
    document = wsession.get(Document, doc.id)
    assert document is not None
    assert document.status in ("completed", "needs_review")
    assert (document.page_count, document.pages_done) == (pages, pages)
    assert document.stage == "indexing" and document.error_code is None  # the whole pipeline ran
    assert [p.page_no for p in rows] == list(range(1, pages + 1))
    assert all(p.source == source and p.run_no == 1 for p in rows)
    assert needle in "\n".join(p.text for p in rows)
    if source == "spreadsheet":
        assert rows[0].layout is not None and rows[0].layout["kind"] == "sheet"
        assert rows[0].sheet_name
    else:
        assert all(
            p.image_key and storage.path(p.image_key).read_bytes()[:4] == b"\x89PNG" for p in rows
        )
        assert all(p.layout and p.layout["lines"][0]["id"] == f"p{p.page_no}.l1" for p in rows)
    if source == "ocr":
        assert all(p.ocr_confidence is not None and p.ocr_confidence > 0.5 for p in rows)

    jobs = list(wsession.scalars(select(Job).where(Job.document_id == doc.id)))
    assert {j.status for j in jobs} == {"succeeded"}
    assert {"ingest", "finalize"} <= {j.stage for j in jobs}
    events = {
        e.event
        for e in wsession.scalars(
            select(ProcessingEvent).where(ProcessingEvent.document_id == doc.id)
        )
    }
    assert {"stage_started", "stage_finished", "finalized"} <= events

    log = log_file.read_text()
    assert '"task.end"' in log and '"duration_ms"' in log and str(doc.id) in log
    assert ('"ocr.page_done"' in log and '"mean_confidence"' in log) if source == "ocr" else True
    assert "Consulting services" not in log and "Globex" not in log  # never document text


@pytest.mark.parametrize(
    ("name", "kind", "mime", "code"),
    [
        ("corrupt.pdf", "pdf", "application/pdf", "CORRUPT_FILE"),
        ("encrypted.pdf", "pdf", "application/pdf", "ENCRYPTED_PDF"),
        ("empty.pdf", "pdf", "application/pdf", "EMPTY_DOCUMENT"),
        ("bomb.png", "image", "image/png", "FILE_TOO_LARGE"),
        (
            "renamed_exe.pdf",
            "pdf",
            "application/pdf",
            "UNSUPPORTED_TYPE",
        ),  # re-sniffed by the worker
    ],
)
def test_bad_files_fail_with_error_code(
    name: str,
    kind: str,
    mime: str,
    code: str,
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: Run,
    wsession: Session,
) -> None:
    doc = stored_doc(name, kind=kind, mime=mime)
    _run_ingest(inline_tasks, doc.id)
    wsession.expire_all()
    document = wsession.get(Document, doc.id)
    assert document is not None
    assert (document.status, document.error_code) == ("failed", code)
    assert document.error_detail and document.completed_at is not None
    assert [(n, a[0]) for n, a in inline_tasks] == [("ingest_document", str(doc.id))]  # no fan-out
    job = wsession.scalars(select(Job).where(Job.document_id == doc.id)).one()
    assert (job.status, job.error_code) == ("failed", code)


def test_reprocess_runs_again_with_a_new_run_number(
    stored_doc: Callable[..., StoredDoc], inline_tasks: Run, wsession: Session
) -> None:
    doc = stored_doc("digital_invoice.pdf")
    _run_ingest(inline_tasks, doc.id)
    reset_for_reprocess(wsession, doc.id, doc.user_id, is_admin=False, force=False)
    document = wsession.get(Document, doc.id)
    assert document is not None and (document.status, document.run_no, document.pages_done) == (
        "queued",
        2,
        0,
    )
    _run_ingest(inline_tasks, doc.id)
    rows = _pages(wsession, doc.id)
    wsession.refresh(document)
    assert document.status in ("completed", "needs_review") and [p.run_no for p in rows] == [2]
    snapshot = wsession.scalars(
        select(ProcessingEvent).where(
            ProcessingEvent.document_id == doc.id, ProcessingEvent.event == "reprocess_requested"
        )
    ).one()
    assert (
        snapshot.user_id == doc.user_id and snapshot.detail and snapshot.detail["previous_run"] == 1
    )


def test_soft_time_limit_hands_remaining_pages_to_a_new_task(
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: Run,
    wsession: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = ingest.process_pages
    calls = {"n": 0}

    def flaky(document_id: Any, first: int, last: int, run_no: int) -> Any:
        calls["n"] += 1
        for i, page_no in enumerate(real(document_id, first, last, run_no)):
            yield page_no
            if calls["n"] == 1 and i == 0:
                raise SoftTimeLimitExceeded()

    monkeypatch.setattr(ingest, "process_pages", flaky)
    doc = stored_doc("multi_invoice.pdf")
    _run_ingest(inline_tasks, doc.id)
    ranges = [a[1:] for n, a in inline_tasks if n == "process_page_range"]
    assert ranges == [(1, 3, 1), (2, 3, 1)]  # (first, last, run_no)
    wsession.expire_all()
    document = wsession.get(Document, doc.id)
    assert document is not None and document.pages_done == 3
    assert document.status in ("completed", "needs_review")


def test_only_the_compare_and_set_winner_fans_out(
    stored_doc: Callable[..., StoredDoc], wsession: Session
) -> None:
    """R2-7: a second delivery of the same run must not send every page range again."""
    sent: list[tuple[Any, ...]] = []
    doc = stored_doc("multi_invoice.pdf")
    ingest.ingest_document(doc.id, lambda *a: sent.append(a), run_no=1)
    ingest.ingest_document(doc.id, lambda *a: sent.append(a), run_no=1)  # redelivery
    assert sent == [("process_page_range", str(doc.id), 1, 3, 1)]
    # A Celery *retry* of the ingest (its fan-out may have failed) re-sends; duplicates are safe.
    ingest.ingest_document(doc.id, lambda *a: sent.append(a), run_no=1, resume=True)
    assert len(sent) == 2


def test_stale_runs_cannot_touch_the_current_run(
    stored_doc: Callable[..., StoredDoc], inline_tasks: Run, wsession: Session
) -> None:
    """R2-8: messages from run N must not fail, write pages for, or finalize run N+1."""
    doc = stored_doc("digital_invoice.pdf")
    _run_ingest(inline_tasks, doc.id)
    reset_for_reprocess(wsession, doc.id, doc.user_id, is_admin=False, force=False)  # run 2
    ingest.mark_failed(doc.id, "CORRUPT_FILE", "stale failure", run_no=1)
    assert list(ingest.process_pages(doc.id, 1, 1, run_no=1)) == []
    assert ingest.finalize_document(doc.id, run_no=1) is None
    wsession.expire_all()
    document = wsession.get(Document, doc.id)
    assert document is not None and (document.status, document.error_code, document.run_no) == (
        "queued",
        None,
        2,
    )
    from app.workers import tasks

    tasks.ingest_document.apply(args=[str(doc.id), 1]).get()  # a stale ingest message
    wsession.expire_all()
    assert wsession.get(Document, doc.id).status == "queued"  # type: ignore[union-attr]
    job = wsession.scalars(
        select(Job).where(Job.document_id == doc.id).order_by(Job.id.desc())
    ).first()
    assert job is not None and job.status == "succeeded"
    stale = wsession.scalars(
        select(ProcessingEvent).where(
            ProcessingEvent.job_id == job.id, ProcessingEvent.event == "stale_skipped"
        )
    ).all()
    assert stale
