"""Validation engine: build the context, run every rule, replace the invoice's open issues and
set its review status (plan.md §6.3). Human decisions (approved/rejected) are never overridden.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

import structlog
from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Document, Invoice, LineItem, Page, ValidationIssue, current_invoice
from app.validation import duplicates, reconcile
from app.validation.rules import Context, InvoiceData, Issue, Line, run_rules

log = structlog.get_logger(__name__)

MACHINE_STATUSES = ("auto_approved", "needs_review")
DECIDED = frozenset({"auto_approved", "approved", "rejected"})
_CREDIT_NOTE = re.compile(r"(?i)\b(credit\s*note|gutschrift|avoir|nota de cr[eé]dito)\b")


def invoice_data(inv: Invoice, lines: Sequence[LineItem]) -> InvoiceData:
    return InvoiceData(
        invoice_number=inv.invoice_number,
        invoice_date=inv.invoice_date,
        supplier_name=inv.supplier_name,
        customer_name=inv.customer_name,
        subtotal=inv.subtotal,
        tax=inv.tax,
        total=inv.total,
        currency=inv.currency,
        extraction=inv.extraction or {},
        lines=tuple(
            Line(li.position, li.description, li.quantity, li.unit_price, li.amount)
            for li in sorted(lines, key=lambda li: li.position)
        ),
    )


def _is_credit_note(session: Session, inv: Invoice, doc: Document) -> bool:
    first = inv.page_start or 1
    text = session.scalar(
        select(Page.text).where(Page.document_id == doc.id, Page.page_no == first)
    )
    return bool(text and _CREDIT_NOTE.search(text[:5000]))


def build_context(session: Session, inv: Invoice, doc: Document) -> Context:
    exact, possible = duplicates.check(session, inv)
    has_ledger, match = reconcile.ledger_match(session, inv, doc.batch_id)
    meta = (inv.extraction or {}).get("_meta") or {}
    return Context(
        today=datetime.now(UTC).date(),
        is_credit_note=_is_credit_note(session, inv, doc),
        ungrounded=tuple((g["field"], g["reason"]) for g in meta.get("grounding", [])),
        exact_duplicates=tuple(exact),
        possible_duplicates=tuple(possible),
        duplicate_file_of=doc.duplicate_of,
        batch_has_ledger=has_ledger,
        ledger_match=match,
        conflicting_copies=tuple(reconcile.conflicting_copies(session, inv)),
    )


def review_status_for(
    data: InvoiceData,
    issues: Sequence[Issue],
    ctx: Context,
    provider: str | None,
    settings: Settings,
) -> str:
    """needs_review on: an error, a missing required field, low confidence, an ungrounded field,
    a fallback-provider result (REVIEW_FALLBACK_RESULTS), or an extraction that didn't run."""
    primary = settings.llm_providers[0] if settings.llm_providers else None
    fallback = provider not in (None, "rules", primary)
    reasons = (
        any(i.severity == "error" for i in issues)
        or any(i.code in ("LOW_CONFIDENCE_FIELD", "UNGROUNDED_FIELD") for i in issues)
        or bool(ctx.ungrounded)
        or (fallback and settings.review_fallback_results)
        or bool((data.extraction.get("_meta") or {}).get("error"))
        or provider is None
    )
    return "needs_review" if reasons else "auto_approved"


def validate_invoice(
    session: Session, inv: Invoice, doc: Document, settings: Settings
) -> list[Issue]:
    """Run every rule on `inv`, replace its open issues, update its review status (no commit)."""
    lines = session.scalars(select(LineItem).where(LineItem.invoice_id == inv.id)).all()
    data = invoice_data(inv, lines)
    ctx = build_context(session, inv, doc)
    issues = run_rules(data, ctx)
    session.execute(
        delete(ValidationIssue).where(
            ValidationIssue.invoice_id == inv.id, ValidationIssue.resolved_at.is_(None)
        )
    )
    if issues:
        session.execute(
            insert(ValidationIssue),
            [
                {
                    "invoice_id": inv.id,
                    "rule_code": i.code,
                    "severity": i.severity,
                    "field": i.field,
                    "message": i.message,
                    "expected": i.expected,
                    "actual": i.actual,
                    "related_invoice_id": i.related_invoice_id,
                }  # fmt: skip
                for i in issues
            ],
        )
    if inv.review_status in MACHINE_STATUSES:
        inv.review_status = review_status_for(data, issues, ctx, inv.provider, settings)
    return issues


def document_status_for(statuses: Sequence[str]) -> str:
    """completed when every invoice is decided (auto-approved, approved or rejected)."""
    return "completed" if statuses and all(s in DECIDED for s in statuses) else "needs_review"


def refresh_document_status(session: Session, document_id: UUID) -> str | None:
    """Recompute a finished document's status from its invoices (after review actions)."""
    doc = session.get(Document, document_id)
    if doc is None or doc.status not in ("completed", "needs_review"):
        return None
    statuses = list(session.scalars(
        select(Invoice.review_status).where(Invoice.document_id == document_id, current_invoice())
    ))  # fmt: skip
    status = document_status_for(statuses)
    if status != doc.status:
        session.execute(update(Document).where(Document.id == document_id).values(status=status))
    return status


def validate_document(
    session: Session, document_id: UUID, run_no: int, settings: Settings,
    on_other_document: Callable[[UUID], None] | None = None,
) -> Counter[str] | None:  # fmt: skip
    """Validate every current invoice of the document (one short transaction each).

    A ledger arriving after its PDFs changes their reconciliation, so a document with ledger
    rows also revalidates the batch's other finished, undecided invoices.
    """
    doc = session.get(Document, document_id)
    if doc is None or doc.run_no != run_no or doc.stage != "validating":
        return None
    invoices = session.scalars(
        select(Invoice)
        .where(Invoice.document_id == document_id, Invoice.run_no == run_no)
        .order_by(Invoice.segment_no)
    ).all()
    counts: Counter[str] = Counter()
    for inv in invoices:
        counts.update(i.severity for i in validate_invoice(session, inv, doc, settings))
        session.commit()  # releases the duplicate-key lock
    if any(inv.provider == "rules" for inv in invoices):
        _revalidate_batch_peers(session, doc, settings, on_other_document)
    log.info(
        "validation.summary",
        invoices=len(invoices),
        errors=counts["error"],
        warnings=counts["warning"],
    )
    return counts


def _revalidate_batch_peers(
    session: Session, doc: Document, settings: Settings,
    on_other_document: Callable[[UUID], None] | None,
) -> None:  # fmt: skip
    peers = session.execute(
        select(Invoice, Document)
        .join(Document, Document.id == Invoice.document_id)
        .where(
            Document.batch_id == doc.batch_id,
            Document.id != doc.id,
            Document.status.in_(("completed", "needs_review")),
            Invoice.review_status.in_(MACHINE_STATUSES),
            Invoice.provider.is_distinct_from("rules"),
            current_invoice(),
        )
    ).all()
    touched: set[UUID] = set()
    for inv, other in peers:
        validate_invoice(session, inv, other, settings)
        touched.add(other.id)
        session.commit()
    for other_id in touched:
        refresh_document_status(session, other_id)
        session.commit()
        if on_other_document is not None:
            on_other_document(other_id)
