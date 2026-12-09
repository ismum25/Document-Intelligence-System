"""A deterministic, offline stand-in for an LLM (LLM_PROVIDERS=fake; refused in production).

It reads the same `<document>` text the real providers get and fills the same schemas with
regex heuristics, with evidence quoted from the text, so the whole pipeline, the UI and the eval
run without keys or network. It is deliberately simple; it is not a model.
"""

from __future__ import annotations

import re
from decimal import Decimal

from app.ai.normalize import normalize_currency, parse_amount, parse_date
from app.ai.providers.base import LLMRequest, LLMResult
from app.ai.schema import (
    AmountField,
    ColumnMapping,
    Evidence,
    InvoiceExtraction,
    LineItem,
    SegmentDecision,
    TextField,
)

_LINE = re.compile(r"^\[p(\d+)\.l\d+\] ?(.*)$")
_PAGE = re.compile(r"^=== page (\d+) ===$")
_NUMBER = re.compile(
    r"(?i)\b(?:invoice|inv|rechnung|facture|bill)\b\.?\s*(?:no\.?|nr\.?|number|num|#)?\s*[:#.]?\s*"
    r"([A-Z0-9][A-Z0-9\-/.]{1,30}[A-Z0-9])"
)
_DATE_VALUE = (
    r"\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}\.?\s+[^\W\d_]+\.?\s+\d{4}"
    r"|[^\W\d_]+\s+\d{1,2},\s*\d{4}"
)
_DATE = re.compile(
    rf"(?i)\b(?:invoice\s+date|date|datum|dated|date de facture)\b\s*[:.]?\s*({_DATE_VALUE})"
)
_ANY_DATE = re.compile(rf"\b({_DATE_VALUE})\b")
_CUSTOMER = re.compile(
    r"(?i)\b(?:bill(?:ed)?\s+to|customer|client|kunde|sold\s+to)\b\s*[:.]?\s*(.*)"
)
_AMOUNT = re.compile(r"\(?-?\d(?:[\d.,']*\d)?\)?")  # no spaces: "10 100.00" is two numbers
_TOTAL = re.compile(
    r"(?i)\b(grand total|total due|amount due|balance due|total|gesamtbetrag|gesamt|summe"
    r"|montant ttc)\b"
)
_SUBTOTAL = re.compile(r"(?i)\b(sub-?\s?total|net amount|netto|zwischensumme|total ht)\b")
_TAX = re.compile(r"(?i)\b(tax|vat|mwst|ust|gst|tva)\b(?!\s*(id|no|number|reg|nr))")
_ITEM_HEADER = re.compile(r"(?i)\b(description|item|qty|quantity|beschreibung|menge|désignation)\b")
_CODES = ("EUR", "USD", "GBP", "CHF", "JPY", "INR", "CAD", "AUD", "SEK", "NOK", "DKK", "PLN")


def _lines(user_content: str) -> list[tuple[int, str]]:
    inside = user_content.split("<document>", 1)[-1].split("</document>", 1)[0]
    out: list[tuple[int, str]] = []
    page = 1
    for raw in inside.splitlines():
        if m := _PAGE.match(raw.strip()):
            page = int(m.group(1))
        elif m := _LINE.match(raw):
            out.append((int(m.group(1)), m.group(2)))
        elif raw.strip():
            out.append((page, raw.strip()))
    return out


def _last_amount(text: str) -> tuple[str, Decimal] | None:
    for token in reversed(_AMOUNT.findall(text)):
        token = token.strip()
        value = parse_amount(token) or parse_amount(token, "en_US")
        if value is not None and ("." in token or "," in token or len(token) <= 7):
            return token, value
    return None


def _text(value: str | None, page: int | None = None, quote: str | None = None) -> TextField:
    if value is None:
        return TextField(value=None, evidence=None, confidence="high")
    return TextField(value=value, evidence=Evidence(page=page, text=quote), confidence="medium")


def _amount_field(
    lines: list[tuple[int, str]], pattern: re.Pattern[str], exclude: re.Pattern[str] | None
) -> AmountField:
    for page, text in reversed(lines):
        if pattern.search(text) and not (exclude and exclude.search(text)):
            found = _last_amount(pattern.split(text, maxsplit=1)[-1])
            if found:
                return AmountField(
                    value=format(abs(found[1]), "f"),
                    evidence=Evidence(page=page, text=text.strip()),
                    confidence="medium",
                )
    return AmountField(value=None, evidence=None, confidence="high")


def extract(user_content: str) -> InvoiceExtraction:
    """Heuristic extraction from the line-tagged document text."""
    lines = _lines(user_content)
    number = date = customer = None
    for page, text in lines:
        if number is None and (m := _NUMBER.search(text)) and any(c.isdigit() for c in m.group(1)):
            number = _text(m.group(1), page, m.group(0).strip())
        if date is None and (m := _DATE.search(text)):
            parsed = parse_date(m.group(1)) or parse_date(m.group(1), "en_GB")
            if parsed:
                date = _text(parsed.isoformat(), page, m.group(0).strip())
        if customer is None and (m := _CUSTOMER.search(text)) and m.group(1).strip():
            customer = _text(m.group(1).strip()[:120], page, text.strip())
    if date is None:
        for page, text in lines:
            if (m := _ANY_DATE.search(text)) and (
                parsed := parse_date(m.group(1)) or parse_date(m.group(1), "en_GB")
            ):
                date = _text(parsed.isoformat(), page, m.group(1))
                break
    supplier = next(
        (
            _text(text.strip()[:120], page, text.strip())
            for page, text in lines
            if text.strip()
            and not re.search(r"(?i)invoice|rechnung|facture|=== page", text)
            and sum(c.isalpha() for c in text) > 3
        ),
        _text(None),
    )
    total = _amount_field(lines, _TOTAL, _SUBTOTAL)
    currency = None
    candidates = [t for _, t in lines if _TOTAL.search(t)] + [t for _, t in lines]
    for text in candidates:
        code = next((c for c in _CODES if re.search(rf"\b{c}\b", text)), None)
        symbol = normalize_currency(text) if any(s in text for s in "€£₹") else None
        if code or symbol:
            page = next(p for p, t in lines if t == text)
            currency = _text(code or symbol, page, text.strip())
            break
    return InvoiceExtraction(
        invoice_number=number or _text(None),
        invoice_date=date or _text(None),
        supplier_name=supplier,
        customer_name=customer or _text(None),
        subtotal=_amount_field(lines, _SUBTOTAL, None),
        tax=_amount_field(lines, _TAX, _SUBTOTAL),
        total=total,
        currency=currency or _text(None),
        line_items=_line_items(lines),
        document_issues=[],
    )


def _line_items(lines: list[tuple[int, str]]) -> list[LineItem]:
    start = next((i for i, (_, t) in enumerate(lines) if _ITEM_HEADER.search(t)), None)
    if start is None:
        return []
    items = []
    for page, text in lines[start + 1 :]:
        if _TOTAL.search(text) or _SUBTOTAL.search(text) or _TAX.search(text):
            break
        description = re.split(r"\s{2,}|\s\d", text.strip(), maxsplit=1)[0]
        numbers = [
            v
            for t in _AMOUNT.findall(text)
            if (v := parse_amount(t.strip()) or parse_amount(t.strip(), "en_US")) is not None
        ]
        if not description or not any(c.isalpha() for c in description) or not numbers:
            continue
        if re.match(r"(?i)(page|seite)\b", description):
            continue
        qty, price = (numbers[-3], numbers[-2]) if len(numbers) >= 3 else (None, None)
        items.append(LineItem(
            description=description[:200],
            quantity=None if qty is None else format(qty, "f"),
            unit_price=None if price is None else format(price, "f"),
            amount=format(numbers[-1], "f"),
            page=page,
        ))  # fmt: skip
    return items[:200]


def segment(user_content: str) -> SegmentDecision:
    pages: dict[int, list[str]] = {}
    for page, text in _lines(user_content):
        pages.setdefault(page, []).append(text)
    last_page = max(pages) if pages else 1
    head = " ".join(pages.get(last_page, [])[:6])
    marker = re.search(r"(?i)page\s+(\d+)\s*(?:of|/)\s*(\d+)", " ".join(pages.get(last_page, [])))
    number = _NUMBER.search(head)
    starts = bool(re.search(r"(?i)\b(invoice|rechnung|facture)\b", head))
    if marker:
        starts = marker.group(1) == "1"
    return SegmentDecision(
        starts_new_invoice=starts,
        invoice_number_seen=number.group(1) if number else None,
        page_x_of_y=f"{marker.group(1)}/{marker.group(2)}" if marker else None,
    )


_COLUMN_WORDS = {
    "invoice_number": ("invoice", "inv", "number", "no", "ref", "document"),
    "invoice_date": ("date", "datum"),
    "supplier_name": ("supplier", "vendor", "seller", "lieferant", "party", "from"),
    "customer_name": ("customer", "client", "buyer", "kunde"),
    "subtotal": ("net", "subtotal", "netto"),
    "tax": ("tax", "vat", "mwst", "gst"),
    "total": ("total", "gross", "amount", "brutto", "betrag"),
    "currency": ("currency", "ccy", "curr"),
}


def columns(user_content: str) -> ColumnMapping:
    headers = next(
        (t.split(":", 1)[1] for _, t in _lines(user_content) if t.lower().startswith("headers:")),
        "",
    )
    names = [h.strip() for h in headers.split(" | ") if h.strip()]
    used: set[str] = set()
    mapping: dict[str, str | None] = {}
    for field, words in _COLUMN_WORDS.items():
        hit = next(
            (
                h
                for h in names
                if h not in used and any(w in re.split(r"[^a-z]+", h.lower()) for w in words)
            ),
            None,
        )
        mapping[field] = hit
        if hit:
            used.add(hit)
    return ColumnMapping(**mapping)


class FakeProvider:
    name = "fake"
    model = "fake-heuristic-v1"

    def model_for(self, req: LLMRequest) -> str:
        return self.model

    def call(self, req: LLMRequest) -> LLMResult:
        if req.schema_model is SegmentDecision:
            parsed: object = segment(req.user_content)
        elif req.schema_model is ColumnMapping:
            parsed = columns(req.user_content)
        else:
            parsed = extract(req.user_content)
        tokens_in = len(req.system + req.user_content) // 4
        return LLMResult(
            parsed=parsed,  # type: ignore[arg-type]
            provider=self.name,
            model=self.model,
            input_tokens=tokens_in,
            output_tokens=400,
        )
