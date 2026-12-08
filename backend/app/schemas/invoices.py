"""Invoice read models. Money is a decimal string; the server computes the tape's sums."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from app.db.models import Invoice, LineItem, ValidationIssue


def dec(value: Decimal | None) -> str | None:
    """Decimal -> plain string ("119.0000"); never a float."""
    return None if value is None else format(value, "f")


class LineItemOut(BaseModel):
    position: int
    description: str | None
    quantity: str | None
    unit_price: str | None
    amount: str | None
    page_no: int | None


class IssueOut(BaseModel):
    id: int
    rule_code: str
    severity: str
    field: str | None
    message: str
    expected: str | None
    actual: str | None
    related_invoice_id: UUID | None


class TapeOut(BaseModel):
    """Reconciliation tape: what the lines and header add up to, and the differences."""

    lines_total: str | None
    subtotal: str | None
    tax: str | None
    computed_total: str | None
    total: str | None
    lines_vs_subtotal: str | None
    total_difference: str | None


class InvoiceOut(BaseModel):
    id: UUID
    segment_no: int
    page_start: int | None
    page_end: int | None
    sheet_row: int | None
    invoice_number: str | None
    invoice_date: date | None
    supplier_name: str | None
    customer_name: str | None
    subtotal: str | None
    tax: str | None
    total: str | None
    currency: str | None
    review_status: str
    provider: str | None
    model: str | None
    version: int
    extraction: dict[str, Any]
    line_items: list[LineItemOut]
    issues: list[IssueOut]
    tape: TapeOut


def tape_of(invoice: Invoice, lines: list[LineItem]) -> TapeOut:
    """Server-side arithmetic so the browser never adds money in floats."""
    amounts = [li.amount for li in lines if li.amount is not None]
    lines_total = sum(amounts, Decimal(0)) if amounts else None
    computed = (
        invoice.subtotal + invoice.tax
        if invoice.subtotal is not None and invoice.tax is not None
        else None
    )
    return TapeOut(
        lines_total=dec(lines_total),
        subtotal=dec(invoice.subtotal),
        tax=dec(invoice.tax),
        computed_total=dec(computed),
        total=dec(invoice.total),
        lines_vs_subtotal=dec(lines_total - invoice.subtotal)
        if lines_total is not None and invoice.subtotal is not None
        else None,
        total_difference=dec(computed - invoice.total)
        if computed is not None and invoice.total is not None
        else None,
    )


def invoice_out(
    invoice: Invoice, lines: list[LineItem], issues: list[ValidationIssue]
) -> InvoiceOut:
    """Assemble the response for one invoice (open issues only)."""
    return InvoiceOut(
        id=invoice.id,
        segment_no=invoice.segment_no,
        page_start=invoice.page_start,
        page_end=invoice.page_end,
        sheet_row=invoice.sheet_row,
        invoice_number=invoice.invoice_number,
        invoice_date=invoice.invoice_date,
        supplier_name=invoice.supplier_name,
        customer_name=invoice.customer_name,
        subtotal=dec(invoice.subtotal),
        tax=dec(invoice.tax),
        total=dec(invoice.total),
        currency=invoice.currency,
        review_status=invoice.review_status,
        provider=invoice.provider,
        model=invoice.model,
        version=invoice.version,
        extraction=invoice.extraction,
        line_items=[
            LineItemOut(
                position=li.position,
                description=li.description,
                quantity=dec(li.quantity),
                unit_price=dec(li.unit_price),
                amount=dec(li.amount),
                page_no=li.page_no,
            )  # fmt: skip
            for li in lines
        ],
        issues=[
            IssueOut(
                id=i.id,
                rule_code=i.rule_code,
                severity=i.severity,
                field=i.field,
                message=i.message,
                expected=i.expected,
                actual=i.actual,
                related_invoice_id=i.related_invoice_id,
            )  # fmt: skip
            for i in issues
        ],
        tape=tape_of(invoice, lines),
    )


class ResultsOut(BaseModel):
    document_id: UUID
    status: str
    invoices: list[InvoiceOut]
