"""Phase 3 end to end (tasks inline, FakeProvider, real embeddings): segmentation, extraction,
validation, duplicates, reconciliation, indexing, finalize, and the LLM failure paths."""

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pymupdf
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import router as router_module
from app.ai.providers.base import (
    LLMRequest,
    LLMResult,
    ProviderConfigError,
    ProviderRetryable,
)
from app.ai.router import LLMRouter
from app.db.models import (
    Batch,
    Document,
    Invoice,
    Job,
    LineItem,
    ProcessingEvent,
    SearchChunk,
    ValidationIssue,
)
from app.storage import LocalStorage
from tests.conftest import StoredDoc

Run = list[tuple[str, tuple[Any, ...]]]


def invoice_pdf(path: Path, number: str, *, supplier: str | None = None, total: str = "1,190.00",
                pages: int = 1) -> Path:  # fmt: skip
    """A one-invoice digital PDF with a unique number (other tests can't make it a duplicate)."""
    supplier = supplier or f"Unique {number} Supplies GmbH"
    doc = pymupdf.open()
    lines = [supplier, "INVOICE", f"Invoice No: {number}", "Date: 2026-03-14",
             "Bill to: Globex Corporation", "Description        Qty   Unit price     Amount",
             "Consulting services     10       100.00   1,000.00", "Subtotal        1,000.00",
             "VAT 19%        190.00", f"Total        {total} EUR"]  # fmt: skip
    for _ in range(pages):
        page = doc.new_page()
        for i, text in enumerate(lines):
            page.insert_text((72, 72 + 22 * i), text, fontsize=11)
    doc.save(path)
    return path


def _ingest(doc_id: Any) -> None:
    from app.workers import tasks

    tasks.enqueue("ingest_document", str(doc_id))  # inline_tasks runs the whole chain


def _invoices(session: Session, doc_id: UUID) -> list[Invoice]:
    session.expire_all()
    return list(
        session.scalars(
            select(Invoice).where(Invoice.document_id == doc_id).order_by(Invoice.segment_no)
        )
    )


def _issues(session: Session, invoice_id: UUID) -> list[str]:
    return list(
        session.scalars(
            select(ValidationIssue.rule_code).where(
                ValidationIssue.invoice_id == invoice_id, ValidationIssue.resolved_at.is_(None)
            )
        )
    )


def test_digital_invoice_end_to_end(
    stored_doc: Callable[..., StoredDoc], inline_tasks: Run, wsession: Session, tmp_path: Path
) -> None:
    number = f"E2E-{uuid4().hex[:8].upper()}"
    doc = stored_doc(str(invoice_pdf(tmp_path / "inv.pdf", number)))
    _ingest(doc.id)

    (inv,) = _invoices(wsession, doc.id)
    assert (inv.invoice_number, str(inv.total), inv.currency, inv.provider) == (
        number, "1190.0000", "EUR", "fake",
    )  # fmt: skip
    assert inv.prompt_version == "v2" and inv.prompt_hash and inv.run_no == 1
    assert (inv.page_start, inv.page_end, inv.review_status) == (1, 1, "auto_approved")
    assert _issues(wsession, inv.id) == []
    assert "total" in inv.extraction["_meta"]["boxes"]  # evidence box for the viewer
    lines = wsession.scalars(select(LineItem).where(LineItem.invoice_id == inv.id)).all()
    assert [(li.description, str(li.amount)) for li in lines] == [
        ("Consulting services", "1000.0000")
    ]
    document = wsession.get(Document, doc.id)
    assert document is not None and (document.status, document.stage) == ("completed", "indexing")
    assert document.segment_count == 1 and document.completed_at is not None
    chunks = wsession.scalars(select(SearchChunk).where(SearchChunk.document_id == doc.id)).all()
    assert {c.invoice_id for c in chunks} == {inv.id} and len(chunks) == 2  # invoice + page
    stages = [j.stage for j in wsession.scalars(select(Job).where(Job.document_id == doc.id))]
    assert stages == ["ingest", "pages", "segment", "extract", "validate", "index", "finalize"]
    events = wsession.scalars(
        select(ProcessingEvent.detail).where(
            ProcessingEvent.document_id == doc.id, ProcessingEvent.event == "llm_call"
        )
    ).all()
    assert events and all(e and e["provider"] == "fake" and "user_content" not in e for e in events)


def test_multi_invoice_pdf_is_split_by_page_markers(
    stored_doc: Callable[..., StoredDoc], inline_tasks: Run, wsession: Session
) -> None:
    doc = stored_doc("multi_invoice.pdf")
    _ingest(doc.id)
    invoices = _invoices(wsession, doc.id)
    assert [(i.page_start, i.page_end) for i in invoices] == [(1, 2), (3, 3)]
    assert [i.invoice_number for i in invoices] == ["INV-2026-001", "INV-2026-003"]
    sent = [n for n, _ in inline_tasks]
    assert sent.count("extract_segment") == 2 and sent.count("validate_document") == 1


def test_ledger_rows_become_invoices_without_llm_calls(
    stored_doc: Callable[..., StoredDoc], inline_tasks: Run, wsession: Session, tmp_path: Path
) -> None:
    tag = uuid4().hex[:6].upper()
    csv = tmp_path / "ledger.csv"
    csv.write_text(
        "Invoice No;Invoice Date;Supplier;Net;VAT;Total;Currency\n"
        f"L-{tag}-1;14.03.2026;Ledger {tag} AG;1.000,00;190,00;1.190,00;EUR\n"
        f"L-{tag}-2;15.03.2026;Ledger {tag} AG;100,00;19,00;150,00;EUR\n",
        encoding="cp1252",
    )
    doc = stored_doc(str(csv), kind="csv", mime="text/csv")
    _ingest(doc.id)
    first, second = _invoices(wsession, doc.id)
    assert (first.provider, first.sheet_row, str(first.total)) == ("rules", 2, "1190.0000")
    assert first.extraction["total"]["evidence"]["text"] == "CSV!F2: 1.190,00"
    assert _issues(wsession, first.id) == [] and first.review_status == "auto_approved"
    assert "TOTAL_MISMATCH" in _issues(wsession, second.id)  # 100 + 19 != 150
    llm_calls = wsession.scalars(
        select(ProcessingEvent).where(
            ProcessingEvent.document_id == doc.id, ProcessingEvent.event == "llm_call"
        )
    ).all()
    assert llm_calls == []  # every header was a known synonym


def _doc_in_batch(
    session: Session, storage: LocalStorage, batch_id: UUID, path: Path, kind: str, mime: str
) -> UUID:
    with path.open("rb") as fh:
        obj = storage.save_stream(fh, 10**7)
    doc = Document(
        batch_id=batch_id, original_filename=path.name, detected_type=kind, mime_type=mime,
        size_bytes=obj.size, sha256=obj.sha256, storage_key=obj.key,
    )  # fmt: skip
    session.add(doc)
    session.commit()
    return doc.id


def test_duplicates_and_late_ledger_reconciliation(
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: Run,
    wsession: Session,
    storage: LocalStorage,
    tmp_path: Path,
) -> None:
    number = f"DUP-{uuid4().hex[:8].upper()}"
    pdf = invoice_pdf(tmp_path / "a.pdf", number)
    first = stored_doc(str(pdf))
    _ingest(first.id)
    second = stored_doc(str(pdf), duplicate_of=first.id)
    _ingest(second.id)
    (original,) = _invoices(wsession, first.id)
    (copy,) = _invoices(wsession, second.id)
    assert "DUPLICATE_INVOICE" not in _issues(wsession, original.id)  # only the later one
    assert {"DUPLICATE_INVOICE", "DUPLICATE_FILE"} <= set(_issues(wsession, copy.id))
    assert copy.review_status == "needs_review"

    # A batch: the PDF finishes first (clean); its ledger arrives later with another total.
    batch = wsession.get(Batch, first.batch_id)
    assert batch is not None
    number2 = f"REC-{uuid4().hex[:8].upper()}"
    pdf2 = invoice_pdf(tmp_path / "b.pdf", number2, supplier=f"Recon {number2} GmbH")
    pdf_id = _doc_in_batch(wsession, storage, batch.id, pdf2, "pdf", "application/pdf")
    _ingest(pdf_id)
    (inv,) = _invoices(wsession, pdf_id)
    assert inv.review_status == "auto_approved"
    ledger = tmp_path / "ledger.csv"
    ledger.write_text(
        "Invoice No,Supplier,Total,Currency\n"
        f"{number2},Recon {number2} GmbH,1200.00,EUR\n"
        f"OTHER-{number2},Recon {number2} GmbH,10.00,EUR\n"  # a ledger has 2+ rows
    )
    ledger_id = _doc_in_batch(wsession, storage, batch.id, ledger, "csv", "text/csv")
    _ingest(ledger_id)
    (inv,) = _invoices(wsession, pdf_id)
    assert "RECON_AMOUNT_MISMATCH" in _issues(wsession, inv.id)
    assert inv.review_status == "needs_review"
    pdf_doc = wsession.get(Document, pdf_id)
    assert pdf_doc is not None and pdf_doc.status == "needs_review"  # the late ledger reopened it


class _Failing:
    name = "gemini"

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def model_for(self, req: LLMRequest) -> str:
        return "m"

    def call(self, req: LLMRequest) -> LLMResult:
        self.calls += 1
        raise self.error


@pytest.mark.parametrize(
    ("error", "code"),
    [(ProviderConfigError("http 401"), "LLM_CONFIG_ERROR"),
     (ProviderRetryable("http 503"), "LLM_UNAVAILABLE")],
)  # fmt: skip
def test_llm_failures_fail_the_document_with_a_code(
    error: Exception,
    code: str,
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: Run,
    wsession: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Failing(error)
    router = LLMRouter([provider], sleep=lambda _: None)
    monkeypatch.setattr(router_module, "get_router", lambda: router)
    doc = stored_doc(str(invoice_pdf(tmp_path / "x.pdf", f"F-{uuid4().hex[:8]}")))
    _ingest(doc.id)
    wsession.expire_all()
    document = wsession.get(Document, doc.id)
    assert document is not None and (document.status, document.error_code) == ("failed", code)
    expected_calls = 1 if code == "LLM_CONFIG_ERROR" else 2 * 4  # retry inside x 4 deliveries
    assert provider.calls == expected_calls


class _Capturing:
    """The fake extractor, recording what each call carried."""

    name = "fake"

    def __init__(self) -> None:
        from app.ai.providers.fake import FakeProvider

        self.inner = FakeProvider()
        self.requests: list[LLMRequest] = []

    def model_for(self, req: LLMRequest) -> str:
        return "capturing"

    def call(self, req: LLMRequest) -> LLMResult:
        self.requests.append(req)
        return self.inner.call(req)


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="container only")
def test_scanned_pages_reach_the_model_with_their_images(
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: Run,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OCR misreads digits: scans and photos go to the model as images on the first call;
    digital pages (text layer) go as text only."""
    provider = _Capturing()
    monkeypatch.setattr(router_module, "get_router", lambda: LLMRouter([provider]))
    scan = stored_doc("scanned_invoice.pdf")
    _ingest(scan.id)
    first = next(r for r in provider.requests if r.purpose == "extract")
    assert first.images and first.images[0][:4] == b"\x89PNG"
    provider.requests.clear()
    digital = stored_doc("digital_invoice.pdf")
    _ingest(digital.id)
    assert all(not r.images for r in provider.requests if r.purpose == "extract")
