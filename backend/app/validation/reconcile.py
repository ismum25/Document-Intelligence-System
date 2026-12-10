"""Reconciliation. PDF<->ledger: an invoice must match its row in a ledger uploaded in the same
batch (total, date, currency). PDF<->PDF: two copies of one invoice must agree.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.db.models import Document, Invoice, current_invoice
from app.validation.rules import LedgerMatch


def _ledger_rows(batch_id: UUID) -> object:
    return (
        select(Invoice)
        .join(Document, Document.id == Invoice.document_id)
        .where(Document.batch_id == batch_id, Invoice.provider == "rules", current_invoice())
    )


def ledger_match(session: Session, inv: Invoice, batch_id: UUID) -> tuple[bool, LedgerMatch | None]:
    """(the batch has a ledger, the ledger row for this invoice). Ledger rows aren't matched."""
    if inv.provider == "rules":
        return False, None
    has_ledger = bool(session.scalar(select(exists(_ledger_rows(batch_id)))))  # type: ignore[arg-type]
    if not has_ledger or not inv.invoice_number_norm:
        return has_ledger, None
    rows = session.scalars(
        _ledger_rows(batch_id).where(Invoice.invoice_number_norm == inv.invoice_number_norm)  # type: ignore[attr-defined]
    ).all()
    if not rows:
        return True, None
    # One row with this number is the match, whatever the ledger calls the supplier (spellings
    # differ between systems); several rows are told apart by the supplier.
    row = (
        rows[0]
        if len(rows) == 1
        else next((r for r in rows if r.supplier_norm == inv.supplier_norm), None)
    )
    if row is None:
        return True, None
    return True, LedgerMatch(row.id, row.total, row.invoice_date, row.currency)


def conflicting_copies(session: Session, inv: Invoice) -> list[tuple[UUID, str]]:
    """Other documents' copies of the same invoice key that disagree, with what differs."""
    if inv.provider == "rules" or not (inv.supplier_norm and inv.invoice_number_norm):
        return []
    others = session.scalars(
        select(Invoice)
        .where(
            Invoice.supplier_norm == inv.supplier_norm,
            Invoice.invoice_number_norm == inv.invoice_number_norm,
            Invoice.document_id != inv.document_id,
            Invoice.provider.is_distinct_from("rules"),
            Invoice.review_status != "rejected",
            current_invoice(),
        )
        .limit(5)
    ).all()
    conflicts = []
    for other in others:
        differs = [
            name
            for name, a, b in (
                ("total", inv.total, other.total),
                ("date", inv.invoice_date, other.invoice_date),
                ("currency", inv.currency, other.currency),
            )
            if a is not None and b is not None and a != b
        ]
        if differs:
            conflicts.append((other.id, " and ".join(differs)))
    return conflicts
