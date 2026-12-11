"""Evidence check: every extracted value must be traceable to text on a page of its segment.

This is the main defence against invented values (and against prompt injection that makes the
model "fill in" a number): a failure becomes an UNGROUNDED_FIELD warning and `low` confidence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from rapidfuzz import fuzz

from app.ai.normalize import amount_candidates, normalize_currency, to_decimal
from app.ai.schema import AMOUNT_FIELDS, FIELDS, AmountField, InvoiceExtraction, TextField

MIN_SCORE = 90.0
Reason = Literal[
    "no_evidence", "page_outside_segment", "evidence_not_found", "amount_mismatch",
    "currency_not_shown",
]  # fmt: skip


@dataclass(frozen=True)
class GroundingFinding:
    field: str
    reason: Reason


def normalize_ws(text: str) -> str:
    return " ".join(text.split())


def check_field(
    name: str, field: TextField | AmountField, pages: Mapping[int, str], page_range: range
) -> GroundingFinding | None:
    """The finding for one non-null field, or None when its evidence holds up."""
    evidence = field.evidence
    if evidence is None or not evidence.text or not evidence.text.strip():
        return GroundingFinding(name, "no_evidence")
    if evidence.page is None or evidence.page not in page_range or evidence.page not in pages:
        return GroundingFinding(name, "page_outside_segment")
    needle = normalize_ws(evidence.text)
    if fuzz.partial_ratio(needle, normalize_ws(pages[evidence.page])) < MIN_SCORE:
        return GroundingFinding(name, "evidence_not_found")
    if name in AMOUNT_FIELDS:
        value = to_decimal(field.value)
        if value is None or value.copy_abs() not in {
            a.copy_abs() for a in amount_candidates(needle)
        }:
            return GroundingFinding(name, "amount_mismatch")
    # A currency inferred from the country (evidence "8,91") is not printed: say so.
    shown = normalize_currency(needle) is not None or bool({"$", "¥", "￥"} & set(needle))
    if name == "currency" and not shown:
        return GroundingFinding(name, "currency_not_shown")
    return None


def check_all(
    extraction: InvoiceExtraction, pages: Mapping[int, str], page_range: range
) -> list[GroundingFinding]:
    """Findings for every non-null field. `pages` maps page number -> page text."""
    findings = []
    for name in FIELDS:
        field: TextField | AmountField = getattr(extraction, name)
        if field.value is None:
            continue
        finding = check_field(name, field, pages, page_range)
        if finding is not None:
            findings.append(finding)
    return findings
