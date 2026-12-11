"""Validation rules (plan.md §6.4): one small pure function per rule code.

Each rule is `(invoice, ctx) -> list[Issue]`. Messages are plain sentences with the numbers in
them. Adding a rule means writing one function and adding it to RULES.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from app.ai.normalize import currency_precision

# Tolerances (named so the eval and reviewers can see exactly what "close enough" means).
LINE_MATH_TOLERANCE = Decimal("0.01")
TOTAL_TOLERANCE = Decimal("0.01")
LINES_PER_ITEM_TOLERANCE = Decimal("0.01")
LINES_RELATIVE_TOLERANCE = Decimal("0.005")  # 0.5% of the subtotal
TAX_RATE_SLACK_PP = Decimal("0.5")  # percentage points around a common rate
# Standard and reduced VAT/GST rates in common use (EU incl. PT 6/13/23, UK, CH, IN 5/12/18/28).
COMMON_TAX_RATES = tuple(
    Decimal(r)
    for r in (
        "0",
        "2.5",
        "3",
        "4",
        "5",
        "5.5",
        "6",
        "7",
        "7.7",
        "8",
        "8.1",
        "9",
        "10",
        "12",
        "13",
        "14",
        "15",
        "16",
        "17",
        "18",
        "19",
        "20",
        "21",
        "22",
        "23",
        "24",
        "25",
        "27",
        "28",
    )
)
EARLIEST_DATE = date(2000, 1, 1)
REQUIRED_FIELDS = ("invoice_number", "invoice_date", "supplier_name", "total", "currency")
FIELD_LABELS = {
    "invoice_number": "invoice number", "invoice_date": "invoice date",
    "supplier_name": "supplier", "customer_name": "customer", "subtotal": "subtotal",
    "tax": "tax", "total": "total", "currency": "currency",
}  # fmt: skip

Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class Issue:
    code: str
    severity: Severity
    field: str | None
    message: str
    expected: str | None = None
    actual: str | None = None
    related_invoice_id: UUID | None = None


@dataclass(frozen=True)
class Line:
    position: int
    description: str | None
    quantity: Decimal | None
    unit_price: Decimal | None
    amount: Decimal | None


@dataclass(frozen=True)
class InvoiceData:
    """The typed values validation looks at (columns plus the raw extraction JSON)."""

    invoice_number: str | None
    invoice_date: date | None
    supplier_name: str | None
    customer_name: str | None
    subtotal: Decimal | None
    tax: Decimal | None
    total: Decimal | None
    currency: str | None
    extraction: dict[str, Any]
    lines: tuple[Line, ...] = ()

    def raw(self, name: str) -> Any:
        node = self.extraction.get(name)
        return node.get("value") if isinstance(node, dict) else None

    def confidence(self, name: str) -> str | None:
        node = self.extraction.get(name)
        return node.get("confidence") if isinstance(node, dict) else None


@dataclass(frozen=True)
class LedgerMatch:
    ledger_invoice_id: UUID
    total: Decimal | None
    invoice_date: date | None
    currency: str | None


@dataclass(frozen=True)
class Context:
    today: date
    is_credit_note: bool = False
    ungrounded: tuple[tuple[str, str], ...] = ()  # (field, reason)
    exact_duplicates: tuple[UUID, ...] = ()
    possible_duplicates: tuple[UUID, ...] = ()
    duplicate_file_of: UUID | None = None
    batch_has_ledger: bool = False
    ledger_match: LedgerMatch | None = None
    conflicting_copies: tuple[tuple[UUID, str], ...] = ()  # (invoice id, what differs)
    extra: dict[str, Any] = field(default_factory=dict)


def money(value: Decimal | None, currency: str | None = None) -> str:
    """Display form for messages: the currency's minor units (2 by default), no grouping."""
    if value is None:
        return "nothing"
    places = currency_precision(currency)
    return format(value.quantize(Decimal(1).scaleb(-places)), "f")


def _decimals(value: Decimal) -> int:
    exponent = value.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def missing_required_field(inv: InvoiceData, ctx: Context) -> list[Issue]:
    # An unreadable total or date gets INVALID_AMOUNT / INVALID_DATE instead; an unreadable
    # currency (a bare "$") has no other rule, so it counts as missing.
    return [
        Issue(
            "MISSING_REQUIRED_FIELD",
            "error",
            name,
            f"The {FIELD_LABELS[name]} is missing. Add it from the document.",
        )  # fmt: skip
        for name in REQUIRED_FIELDS
        if getattr(inv, name) is None
        and not (name in ("total", "invoice_date") and inv.raw(name) is not None)
    ]


def invalid_amount(inv: InvoiceData, ctx: Context) -> list[Issue]:
    issues = []
    places = currency_precision(inv.currency)
    for name in ("subtotal", "tax", "total"):
        value, raw = getattr(inv, name), inv.raw(name)
        label = FIELD_LABELS[name]
        if value is None and raw is not None:
            issues.append(Issue("INVALID_AMOUNT", "error", name,
                                f"The {label} '{str(raw)[:40]}' isn't a valid amount.",
                                actual=str(raw)[:40]))  # fmt: skip
        elif value is not None and value < 0 and not ctx.is_credit_note:
            issues.append(Issue("INVALID_AMOUNT", "error", name,
                                f"The {label} is negative ({value}) but this isn't a credit note.",
                                actual=str(value)))  # fmt: skip
        elif value is not None and _decimals(value) > places:
            shown = format(value.normalize(), "f")
            issues.append(Issue("INVALID_AMOUNT", "error", name,
                                f"The {label} {shown} has more decimals than "
                                f"{inv.currency or 'the currency'} allows ({places}).",
                                actual=shown))  # fmt: skip
    return issues


def invalid_date(inv: InvoiceData, ctx: Context) -> list[Issue]:
    raw = inv.raw("invoice_date")
    if inv.invoice_date is None:
        if raw is None:
            return []
        return [Issue("INVALID_DATE", "error", "invoice_date",
                      f"The invoice date '{str(raw)[:40]}' couldn't be read as a date.",
                      actual=str(raw)[:40])]  # fmt: skip
    if inv.invoice_date > ctx.today:
        return [Issue("INVALID_DATE", "error", "invoice_date",
                      f"The invoice date {inv.invoice_date} is in the future.",
                      actual=inv.invoice_date.isoformat())]  # fmt: skip
    if inv.invoice_date < EARLIEST_DATE:
        return [Issue("INVALID_DATE", "error", "invoice_date",
                      f"The invoice date {inv.invoice_date} is before 2000.",
                      actual=inv.invoice_date.isoformat())]  # fmt: skip
    return []


def line_item_math(inv: InvoiceData, ctx: Context) -> list[Issue]:
    issues = []
    for line in inv.lines:
        if line.quantity is None or line.unit_price is None or line.amount is None:
            continue
        expected = line.quantity * line.unit_price
        if abs(expected - line.amount) > LINE_MATH_TOLERANCE:
            issues.append(Issue(
                "LINE_ITEM_MATH", "warning", f"line_items[{line.position}].amount",
                f"Line {line.position + 1}: {format(line.quantity.normalize(), 'f')} × "
                f"{money(line.unit_price, inv.currency)} = {money(expected, inv.currency)}, "
                f"but the line shows {money(line.amount, inv.currency)}.",
                expected=money(expected, inv.currency), actual=money(line.amount, inv.currency),
            ))  # fmt: skip
    return issues


def _close(lines_total: Decimal, target: Decimal, count: int) -> bool:
    tolerance = max(LINES_PER_ITEM_TOLERANCE * count, abs(target) * LINES_RELATIVE_TOLERANCE)
    return abs(lines_total - target) <= tolerance


def lines_include_tax(
    amounts: list[Decimal], subtotal: Decimal, tax: Decimal | None, total: Decimal | None
) -> bool:
    """Lines priced with tax included (most till receipts): they add up to the total, not
    the subtotal."""
    lines_total, n = sum(amounts, Decimal(0)), len(amounts)
    return (
        tax is not None
        and total is not None
        and not _close(lines_total, subtotal, n)
        and _close(lines_total, total, n)
    )


def lines_reconcile(
    amounts: list[Decimal], subtotal: Decimal, tax: Decimal | None, total: Decimal | None
) -> bool:
    """Line amounts add up to the subtotal (net prices) or, tax included, to the total."""
    lines_total = sum(amounts, Decimal(0))
    return _close(lines_total, subtotal, len(amounts)) or lines_include_tax(
        amounts, subtotal, tax, total
    )


def lines_ne_subtotal(inv: InvoiceData, ctx: Context) -> list[Issue]:
    amounts = [ln.amount for ln in inv.lines if ln.amount is not None]
    if not amounts or inv.subtotal is None:
        return []
    lines_total = sum(amounts, Decimal(0))
    if lines_reconcile(amounts, inv.subtotal, inv.tax, inv.total):
        return []
    c = inv.currency
    return [Issue("LINES_NE_SUBTOTAL", "error", "subtotal",
                  f"The line items add up to {money(lines_total, c)}, but the subtotal is "
                  f"{money(inv.subtotal, c)}.",
                  expected=money(lines_total, c), actual=money(inv.subtotal, c))]  # fmt: skip


def total_mismatch(inv: InvoiceData, ctx: Context) -> list[Issue]:
    if inv.subtotal is None or inv.tax is None or inv.total is None:
        return []
    computed = inv.subtotal + inv.tax
    if abs(computed - inv.total) <= TOTAL_TOLERANCE:
        return []
    c = inv.currency
    return [Issue("TOTAL_MISMATCH", "error", "total",
                  f"Subtotal + tax = {money(computed, c)}, but the printed total is "
                  f"{money(inv.total, c)}.",
                  expected=money(computed, c), actual=money(inv.total, c))]  # fmt: skip


def tax_rate_unusual(inv: InvoiceData, ctx: Context) -> list[Issue]:
    if inv.subtotal is None or inv.tax is None or inv.subtotal <= 0:
        return []
    rate = inv.tax / inv.subtotal * 100
    if any(abs(rate - r) <= TAX_RATE_SLACK_PP for r in COMMON_TAX_RATES):
        return []
    shown = format(rate.quantize(Decimal("0.1")), "f")
    return [Issue("TAX_RATE_UNUSUAL", "warning", "tax",
                  f"Tax is {shown}% of the subtotal, which isn't a common rate.",
                  actual=f"{shown}%")]  # fmt: skip


def duplicate_invoice(inv: InvoiceData, ctx: Context) -> list[Issue]:
    if not ctx.exact_duplicates:
        return []
    return [Issue("DUPLICATE_INVOICE", "error", "invoice_number",
                  f"Invoice {inv.invoice_number} from {inv.supplier_name} was already processed.",
                  related_invoice_id=ctx.exact_duplicates[0])]  # fmt: skip


def possible_duplicate(inv: InvoiceData, ctx: Context) -> list[Issue]:
    return [
        Issue(
            "POSSIBLE_DUPLICATE",
            "warning",
            None,
            f"A similar invoice from a similar supplier has the same total "
            f"({money(inv.total, inv.currency)}) and a date within 3 days.",
            related_invoice_id=other,
        )  # fmt: skip
        for other in ctx.possible_duplicates[:3]
    ]


def duplicate_file(inv: InvoiceData, ctx: Context) -> list[Issue]:
    if ctx.duplicate_file_of is None:
        return []
    return [Issue("DUPLICATE_FILE", "warning", None,
                  "The same file was uploaded before.")]  # fmt: skip


def low_confidence_field(inv: InvoiceData, ctx: Context) -> list[Issue]:
    ungrounded = {f for f, _ in ctx.ungrounded}  # those already get UNGROUNDED_FIELD
    return [
        Issue(
            "LOW_CONFIDENCE_FIELD",
            "warning",
            name,
            f"The {FIELD_LABELS[name]} was hard to read. Check it against the page.",
        )  # fmt: skip
        for name in FIELD_LABELS
        if inv.raw(name) is not None and inv.confidence(name) == "low" and name not in ungrounded
    ]


_GROUNDING_TEXT = {
    "no_evidence": "has no evidence quoted from the document",
    "page_outside_segment": "cites a page outside this invoice",
    "evidence_not_found": "couldn't be found on the cited page",
    "amount_mismatch": "doesn't match the amount printed in its evidence",
    "currency_not_shown": "isn't printed: its evidence has no currency code or symbol",
}


def ungrounded_field(inv: InvoiceData, ctx: Context) -> list[Issue]:
    return [
        Issue(
            "UNGROUNDED_FIELD",
            "warning",
            name,
            f"The {FIELD_LABELS.get(name, name)} {_GROUNDING_TEXT.get(reason, 'is unverified')}. "
            "Check it against the page.",
        )  # fmt: skip
        for name, reason in ctx.ungrounded
    ]


def recon_amount_mismatch(inv: InvoiceData, ctx: Context) -> list[Issue]:
    match = ctx.ledger_match
    if match is None:
        return []
    issues = []
    c = inv.currency
    if (
        match.total is not None
        and inv.total is not None
        and abs(match.total - inv.total) > TOTAL_TOLERANCE
    ):
        issues.append(Issue("RECON_AMOUNT_MISMATCH", "error", "total",
                            f"The ledger says {money(match.total, c)}, the invoice says "
                            f"{money(inv.total, c)}.", expected=money(match.total, c),
                            actual=money(inv.total, c),
                            related_invoice_id=match.ledger_invoice_id))  # fmt: skip
    if match.invoice_date and inv.invoice_date and match.invoice_date != inv.invoice_date:
        issues.append(Issue("RECON_AMOUNT_MISMATCH", "error", "invoice_date",
                            f"The ledger dates this invoice {match.invoice_date}, the invoice "
                            f"says {inv.invoice_date}.", expected=match.invoice_date.isoformat(),
                            actual=inv.invoice_date.isoformat(),
                            related_invoice_id=match.ledger_invoice_id))  # fmt: skip
    if match.currency and inv.currency and match.currency != inv.currency:
        issues.append(Issue("RECON_AMOUNT_MISMATCH", "error", "currency",
                            f"The ledger currency is {match.currency}, the invoice's is "
                            f"{inv.currency}.", expected=match.currency, actual=inv.currency,
                            related_invoice_id=match.ledger_invoice_id))  # fmt: skip
    return issues


def recon_not_in_ledger(inv: InvoiceData, ctx: Context) -> list[Issue]:
    if not ctx.batch_has_ledger or ctx.ledger_match is not None:
        return []
    return [Issue("RECON_NOT_IN_LEDGER", "warning", "invoice_number",
                  f"Invoice {inv.invoice_number} isn't in the ledger uploaded with it.",
                  )]  # fmt: skip


def recon_conflicting_copies(inv: InvoiceData, ctx: Context) -> list[Issue]:
    return [
        Issue(
            "RECON_CONFLICTING_COPIES",
            "error",
            None,
            f"Another copy of invoice {inv.invoice_number} has a different {what}.",
            related_invoice_id=other,
        )  # fmt: skip
        for other, what in ctx.conflicting_copies[:3]
    ]


Rule = Callable[[InvoiceData, Context], list[Issue]]
RULES: tuple[Rule, ...] = (
    missing_required_field, invalid_amount, invalid_date, line_item_math, lines_ne_subtotal,
    total_mismatch, tax_rate_unusual, duplicate_invoice, possible_duplicate, duplicate_file,
    low_confidence_field, ungrounded_field, recon_amount_mismatch, recon_not_in_ledger,
    recon_conflicting_copies,
)  # fmt: skip


def run_rules(inv: InvoiceData, ctx: Context) -> list[Issue]:
    return [issue for rule in RULES for issue in rule(inv, ctx)]
