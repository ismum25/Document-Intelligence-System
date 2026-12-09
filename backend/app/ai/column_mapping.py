"""Ledger column mapping: header synonyms first; the small model only for what's left.

The model sees the headers and at most 5 rows (cells cut to 100 characters), never the sheet.
Results are cached by the sorted headers, so one ledger layout costs at most one call.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import cast

import structlog
from redis import Redis

from app.ai.budget import BudgetExceeded
from app.ai.prompts import build_user_content, load_prompt
from app.ai.providers.base import LLMRequest, ProviderError
from app.ai.router import CallContext, LLMRouter
from app.ai.schema import ColumnMapping

log = structlog.get_logger(__name__)

CACHE_TTL_S = 30 * 86_400
SAMPLE_ROWS = 5
SAMPLE_CELL_CHARS = 100
REQUIRED = ("invoice_number", "total")
SYNONYMS: dict[str, tuple[str, ...]] = {
    "invoice_number": (
        "invoice number", "invoice no", "invoice", "inv no", "inv", "invoice #", "invoice nr",
        "bill no", "bill number", "document no", "rechnungsnr", "rechnungsnummer", "rechnung",
        "numero de facture", "facture", "invoice id",
    ),
    "invoice_date": (
        "invoice date", "date", "inv date", "datum", "rechnungsdatum", "date de facture",
        "issue date", "document date",
    ),
    "supplier_name": (
        "supplier", "supplier name", "vendor", "vendor name", "seller", "lieferant",
        "fournisseur", "creditor",
    ),
    "customer_name": ("customer", "customer name", "client", "buyer", "kunde", "bill to"),
    "subtotal": ("subtotal", "sub total", "net", "net amount", "netto", "amount excl tax", "ht"),
    "tax": ("tax", "vat", "tax amount", "vat amount", "mwst", "ust", "tva", "gst", "steuer"),
    "total": (
        "total", "gross", "total amount", "amount", "invoice total", "brutto", "betrag",
        "gesamt", "gesamtbetrag", "amount due", "ttc",
    ),
    "currency": ("currency", "ccy", "curr", "wahrung", "währung", "devise"),
}  # fmt: skip


def _key(header: str) -> str:
    return " ".join(re.sub(r"[^\w#]+", " ", header.casefold()).split())


def by_synonyms(headers: Sequence[str]) -> ColumnMapping:
    """Exact (normalized) synonym matches; each header used once."""
    used: set[str] = set()
    found: dict[str, str | None] = {}
    for field, words in SYNONYMS.items():
        hit = next((h for h in headers if h not in used and _key(h) in words), None)
        found[field] = hit
        if hit is not None:
            used.add(hit)
    return ColumnMapping(**found)


def _cache_key(headers: Sequence[str]) -> str:
    return "colmap:" + hashlib.sha256(json.dumps(sorted(headers)).encode()).hexdigest()


def map_columns(
    headers: Sequence[str],
    sample_rows: Sequence[Sequence[str]],
    router: LLMRouter | None,
    redis: Redis | None,
    ctx: CallContext | None = None,
) -> ColumnMapping:
    """Header -> field mapping for a ledger; the LLM fills only fields synonyms can't place."""
    mapping = by_synonyms(headers)
    unmapped = [h for h in headers if h and h not in mapping.model_dump().values()]
    if router is None or not unmapped or all(getattr(mapping, f) for f in REQUIRED):
        return mapping
    if redis is not None and (cached := cast(str | None, redis.get(_cache_key(headers)))):
        log.info("columns.cache_hit")
        return ColumnMapping.model_validate_json(cached)
    rows = [" | ".join(c[:SAMPLE_CELL_CHARS] for c in r) for r in sample_rows[:SAMPLE_ROWS]]
    text = "\n".join(
        ["Headers: " + " | ".join(headers), *(f"Row {i}: {r}" for i, r in enumerate(rows, 1))]
    )
    prompt = load_prompt("columns_v1")
    try:
        answer = router.call(
            LLMRequest(
                system=prompt.text,
                user_content=build_user_content(text),
                schema_model=ColumnMapping,
                purpose="columns",
                small=True,
                max_output_tokens=1024,
            ),
            ctx,
        ).parsed
    except (ProviderError, BudgetExceeded) as exc:  # synonyms alone are still a usable mapping
        log.warning("columns.llm_failed", error_type=type(exc).__name__)
        return mapping
    if not isinstance(answer, ColumnMapping):  # the router validated against this schema
        raise TypeError("unexpected answer type")
    merged = mapping.model_dump()
    taken = {v for v in merged.values() if v}
    for field, header in answer.model_dump().items():
        if merged[field] is None and header in headers and header not in taken:
            merged[field] = header
            taken.add(header)
    result = ColumnMapping(**merged)
    if redis is not None:
        redis.set(_cache_key(headers), result.model_dump_json(), ex=CACHE_TTL_S)
    log.info("columns.mapped", fields=sorted(k for k, v in merged.items() if v))
    return result
