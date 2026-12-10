"""Duplicate detection. Exact: same normalized supplier and invoice number. Fuzzy: similar
supplier (trigram > 0.85), same total, invoice date within 3 days, different number.

An advisory lock on the duplicate key serialises two copies validated at the same moment, and
only the later of two rows is flagged, so exactly one of them reads as the duplicate.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, literal, select, tuple_
from sqlalchemy.orm import Session

from app.db.models import Invoice, current_invoice

SIMILARITY = 0.85
DATE_WINDOW = timedelta(days=3)


def _peers(inv: Invoice) -> list[Any]:
    """Candidates: current, not rejected, of the same kind (ledger rows only match ledger rows),
    created before this one."""
    same_kind = (
        Invoice.provider == "rules"
        if inv.provider == "rules"
        else (Invoice.provider.is_distinct_from("rules"))
    )
    return [
        Invoice.id != inv.id,
        current_invoice(),
        Invoice.review_status != "rejected",
        same_kind,
        tuple_(Invoice.created_at, Invoice.id) < tuple_(literal(inv.created_at), literal(inv.id)),
    ]


def check(session: Session, inv: Invoice) -> tuple[list[UUID], list[UUID]]:
    """(exact duplicates, possible duplicates) of `inv`, oldest first. Takes the key's lock."""
    exact: list[UUID] = []
    if inv.supplier_norm and inv.invoice_number_norm:
        key = f"{inv.supplier_norm}|{inv.invoice_number_norm}"
        session.execute(select(func.pg_advisory_xact_lock(func.hashtext(key))))
        exact = list(session.scalars(
            select(Invoice.id)
            .where(Invoice.supplier_norm == inv.supplier_norm,
                   Invoice.invoice_number_norm == inv.invoice_number_norm, *_peers(inv))
            .order_by(Invoice.created_at, Invoice.id)
            .limit(5)
        ))  # fmt: skip
    possible: list[UUID] = []
    if inv.supplier_norm and inv.total is not None and inv.invoice_date is not None:
        possible = list(session.scalars(
            select(Invoice.id)
            .where(
                Invoice.total == inv.total,
                Invoice.invoice_date.between(inv.invoice_date - DATE_WINDOW,
                                             inv.invoice_date + DATE_WINDOW),
                func.similarity(Invoice.supplier_norm, inv.supplier_norm) > SIMILARITY,
                Invoice.invoice_number_norm.is_distinct_from(inv.invoice_number_norm),
                *_peers(inv),
            )
            .order_by(Invoice.created_at, Invoice.id)
            .limit(5)
        ))  # fmt: skip
    return exact, possible
