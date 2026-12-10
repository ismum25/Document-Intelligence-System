"""Mini golden set (CI): 10 generated invoices through the whole pipeline with the
deterministic provider. Guards field accuracy and fault detection against regressions in OCR
text, segmentation, normalisation, grounding and validation."""

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Invoice, ValidationIssue
from tests.conftest import StoredDoc
from tests.integration.test_extraction import invoice_pdf

MIN_FIELD_ACCURACY = 0.95


def test_golden_mini_set(
    stored_doc: Callable[..., StoredDoc],
    inline_tasks: list[tuple[str, tuple[Any, ...]]],
    wsession: Session,
    tmp_path: Path,
) -> None:
    from app.workers import tasks

    truth = []
    for i in range(10):
        number = f"G{i}-{uuid4().hex[:6].upper()}"
        wrong = i % 3 == 2  # 3 of 10 (i = 2, 5, 8) print a total that doesn't add up
        total = "1,200.00" if wrong else "1,190.00"
        doc = stored_doc(str(invoice_pdf(tmp_path / f"g{i}.pdf", number, total=total)))
        tasks.enqueue("ingest_document", str(doc.id))
        truth.append((doc.id, number, Decimal("1200.00" if wrong else "1190.00"), wrong))

    right = checked = flagged = expected = 0
    wsession.expire_all()
    for doc_id, number, total, wrong in truth:
        inv = wsession.scalars(select(Invoice).where(Invoice.document_id == doc_id)).one()
        fields = [
            inv.invoice_number == number,
            str(inv.invoice_date) == "2026-03-14",
            inv.supplier_name == f"Unique {number} Supplies GmbH",
            inv.customer_name == "Globex Corporation",
            inv.subtotal == Decimal("1000"),
            inv.tax == Decimal("190"),
            inv.total == total,
            inv.currency == "EUR",
        ]
        right += sum(fields)
        checked += len(fields)
        issues = select(ValidationIssue.rule_code).where(ValidationIssue.invoice_id == inv.id)
        codes = set(wsession.scalars(issues))
        expected += wrong
        flagged += wrong and "TOTAL_MISMATCH" in codes
        assert wrong or "TOTAL_MISMATCH" not in codes  # no false alarms on clean invoices
    assert right / checked >= MIN_FIELD_ACCURACY, f"field accuracy {right / checked:.2%}"
    assert flagged == expected == 3
