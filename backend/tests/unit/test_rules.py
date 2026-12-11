"""One test per validation rule, pass and fail, plus the review-status decision."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.validation import rules
from app.validation.engine import document_status_for, review_status_for
from app.validation.rules import Context, InvoiceData, LedgerMatch, Line, run_rules

TODAY = date(2026, 12, 9)


def _ex(**overrides: Any) -> dict[str, Any]:
    fields = {"invoice_number": "INV-1", "invoice_date": "2026-03-14", "supplier_name": "Acme",
              "customer_name": None, "subtotal": "200.00", "tax": "40.00", "total": "240.00",
              "currency": "EUR"}  # fmt: skip
    fields.update(overrides)
    return {k: {"value": v, "confidence": "high"} for k, v in fields.items()}


CLEAN = InvoiceData(
    invoice_number="INV-1", invoice_date=date(2026, 3, 14), supplier_name="Acme",
    customer_name=None, subtotal=D("200.00"), tax=D("40.00"), total=D("240.00"), currency="EUR",
    extraction=_ex(),
    lines=(Line(0, "Widgets", D("10"), D("12.00"), D("120.00")),
           Line(1, "Gadgets", D("4"), D("20.00"), D("80.00"))),
)  # fmt: skip
CTX = Context(today=TODAY)


def codes(inv: InvoiceData, ctx: Context = CTX) -> list[str]:
    return [i.code for i in run_rules(inv, ctx)]


def test_clean_invoice_has_no_issues() -> None:
    assert codes(CLEAN) == []


def test_missing_required_field() -> None:
    inv = replace(
        CLEAN, supplier_name=None, currency=None, extraction=_ex(supplier_name=None, currency="$")
    )
    issues = [i for i in run_rules(inv, CTX) if i.code == "MISSING_REQUIRED_FIELD"]
    assert {i.field for i in issues} == {"supplier_name", "currency"}  # "$" is ambiguous
    assert all(i.severity == "error" for i in issues)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"total": None, "extraction": _ex(total="12O.00")}, "isn't a valid amount"),
        ({"total": D("-240.00"), "tax": D("-40"), "subtotal": D("-200")}, "negative"),
        (
            {"currency": "JPY", "total": D("240.50"), "subtotal": D("200.50"), "tax": D("40")},
            "more decimals",
        ),
    ],
)
def test_invalid_amount(changes: dict[str, Any], message: str) -> None:
    issues = [i for i in run_rules(replace(CLEAN, **changes), CTX) if i.code == "INVALID_AMOUNT"]
    assert issues and message in issues[0].message


def test_credit_notes_may_be_negative() -> None:
    inv = replace(CLEAN, total=D("-240"), subtotal=D("-200"), tax=D("-40"), lines=())
    assert "INVALID_AMOUNT" not in codes(inv, replace(CTX, is_credit_note=True))


@pytest.mark.parametrize(
    ("value", "raw", "fragment"),
    [(None, "31/31/2026", "couldn't be read"), (date(2027, 1, 1), "2027-01-01", "future"),
     (date(1999, 12, 31), "1999-12-31", "before 2000")],
)  # fmt: skip
def test_invalid_date(value: date | None, raw: str, fragment: str) -> None:
    inv = replace(CLEAN, invoice_date=value, extraction=_ex(invoice_date=raw))
    (issue,) = [i for i in run_rules(inv, CTX) if i.code == "INVALID_DATE"]
    assert fragment in issue.message


def test_line_item_math() -> None:
    inv = replace(CLEAN, lines=(Line(0, "Widgets", D("10"), D("12.00"), D("125.00")),
                                Line(1, "Gadgets", D("4"), D("20.00"), D("75.00"))))  # fmt: skip
    issues = [i for i in run_rules(inv, CTX) if i.code == "LINE_ITEM_MATH"]
    assert [i.field for i in issues] == ["line_items[0].amount", "line_items[1].amount"]
    assert issues[0].message == "Line 1: 10 × 12.00 = 120.00, but the line shows 125.00."
    tiny = replace(CLEAN, lines=(Line(0, "x", D("3"), D("0.333"), D("1.00")),))  # 0.999: tolerated
    assert "LINE_ITEM_MATH" not in codes(tiny)


def test_lines_ne_subtotal_uses_its_tolerance() -> None:
    off = replace(CLEAN, subtotal=D("210.00"), total=D("250.00"))
    (issue,) = [i for i in run_rules(off, CTX) if i.code == "LINES_NE_SUBTOTAL"]
    assert issue.message == "The line items add up to 200.00, but the subtotal is 210.00."
    within = replace(CLEAN, subtotal=D("200.90"), total=D("240.90"))  # 0.5% of 200.90 = 1.00
    assert "LINES_NE_SUBTOTAL" not in codes(within)


def test_total_mismatch() -> None:
    inv = replace(CLEAN, total=D("260.00"), extraction=_ex(total="260.00"))
    (issue,) = [i for i in run_rules(inv, CTX) if i.code == "TOTAL_MISMATCH"]
    assert issue.message == "Subtotal + tax = 240.00, but the printed total is 260.00."
    assert (issue.expected, issue.actual) == ("240.00", "260.00")
    assert "TOTAL_MISMATCH" not in codes(replace(CLEAN, total=D("240.01")))


def test_missing_tax_is_not_a_mismatch() -> None:
    assert "TOTAL_MISMATCH" not in codes(replace(CLEAN, tax=None, total=D("200.00")))


def test_tax_rate_unusual() -> None:
    assert "TAX_RATE_UNUSUAL" not in codes(CLEAN)  # 20%
    inv = replace(CLEAN, tax=D("66.00"), total=D("266.00"))  # 33%
    (issue,) = [i for i in run_rules(inv, CTX) if i.code == "TAX_RATE_UNUSUAL"]
    assert issue.severity == "warning" and "33.0%" in issue.message
    assert "TAX_RATE_UNUSUAL" not in codes(
        replace(CLEAN, tax=D("46.00"), total=D("246.00"))
    )  # 23% PT


def test_duplicates_and_files() -> None:
    first, similar, original = uuid4(), uuid4(), uuid4()
    ctx = replace(CTX, exact_duplicates=(first,), possible_duplicates=(similar,),
                  duplicate_file_of=original)  # fmt: skip
    issues = {i.code: i for i in run_rules(CLEAN, ctx)}
    assert issues["DUPLICATE_INVOICE"].severity == "error"
    assert issues["DUPLICATE_INVOICE"].related_invoice_id == first
    assert issues["POSSIBLE_DUPLICATE"].related_invoice_id == similar
    assert issues["DUPLICATE_FILE"].severity == "warning"


def test_low_confidence_and_ungrounded_fields() -> None:
    ex = _ex()
    ex["total"]["confidence"] = "low"
    ex["supplier_name"]["confidence"] = "low"
    ctx = replace(CTX, ungrounded=(("supplier_name", "evidence_not_found"),))
    issues = [(i.code, i.field) for i in run_rules(replace(CLEAN, extraction=ex), ctx)]
    assert ("LOW_CONFIDENCE_FIELD", "total") in issues
    assert ("UNGROUNDED_FIELD", "supplier_name") in issues
    assert ("LOW_CONFIDENCE_FIELD", "supplier_name") not in issues  # one issue per field


def test_reconciliation_rules() -> None:
    ledger = uuid4()
    match = LedgerMatch(ledger, D("250.00"), date(2026, 3, 15), "USD")
    issues = run_rules(CLEAN, replace(CTX, batch_has_ledger=True, ledger_match=match))
    recon = [(i.code, i.field) for i in issues]
    assert recon.count(("RECON_AMOUNT_MISMATCH", "total")) == 1
    assert ("RECON_AMOUNT_MISMATCH", "invoice_date") in recon
    assert ("RECON_AMOUNT_MISMATCH", "currency") in recon
    assert "RECON_NOT_IN_LEDGER" in codes(CLEAN, replace(CTX, batch_has_ledger=True))
    assert "RECON_NOT_IN_LEDGER" not in codes(CLEAN)  # no ledger in the batch
    other = uuid4()
    (issue,) = run_rules(CLEAN, replace(CTX, conflicting_copies=((other, "total"),)))
    assert issue.code == "RECON_CONFLICTING_COPIES" and issue.related_invoice_id == other


def test_review_status(make_settings: Any) -> None:
    settings: Settings = make_settings(llm_providers=["gemini", "openrouter"])
    assert review_status_for(CLEAN, [], CTX, "gemini", settings) == "auto_approved"
    assert review_status_for(CLEAN, [], CTX, "openrouter", settings) == "needs_review"
    lenient = make_settings(llm_providers=["gemini", "openrouter"], review_fallback_results=False)
    assert review_status_for(CLEAN, [], CTX, "openrouter", lenient) == "auto_approved"
    assert review_status_for(CLEAN, [], CTX, "rules", settings) == "auto_approved"
    bad = replace(CLEAN, total=D("260"))
    assert review_status_for(bad, run_rules(bad, CTX), CTX, "gemini", settings) == "needs_review"
    ungrounded = replace(CTX, ungrounded=(("total", "amount_mismatch"),))
    assert review_status_for(CLEAN, [], ungrounded, "gemini", settings) == "needs_review"
    assert document_status_for(["auto_approved", "approved", "rejected"]) == "completed"
    assert document_status_for(["auto_approved", "needs_review"]) == "needs_review"
    assert document_status_for([]) == "needs_review"


def test_every_rule_code_is_registered() -> None:
    assert len(rules.RULES) == 15


def test_receipt_lines_may_include_tax() -> None:
    """Till receipts print gross line prices: the lines add up to the total, not the subtotal."""
    receipt = replace(
        CLEAN, subtotal=D("9.92"), tax=D("2.28"), total=D("12.20"),
        lines=(Line(0, "Brushing", D("1"), D("10.00"), D("10.00")),
               Line(1, "Lavagem", D("1"), D("2.20"), D("2.20"))),
    )  # fmt: skip
    assert "LINES_NE_SUBTOTAL" not in codes(receipt)
    wrong = replace(receipt, lines=(Line(0, "Brushing", D("1"), D("10.00"), D("10.00")),))
    assert "LINES_NE_SUBTOTAL" in codes(wrong)  # 10.00 matches neither 9.92 nor 12.20


def test_tape_marks_lines_priced_with_tax() -> None:
    from app.db.models import Invoice, LineItem
    from app.schemas.invoices import tape_of

    receipt = Invoice(subtotal=D("103.25"), tax=D("23.75"), total=D("127.00"))
    gross = [LineItem(amount=D("52.00")), LineItem(amount=D("75.00"))]
    assert tape_of(receipt, gross).lines_include_tax
    net = Invoice(subtotal=D("127.00"), tax=D("29.21"), total=D("156.21"))
    assert not tape_of(net, gross).lines_include_tax  # lines match the subtotal
    off = [LineItem(amount=D("52.00"))]
    assert not tape_of(receipt, off).lines_include_tax  # matches nothing: a real mismatch
