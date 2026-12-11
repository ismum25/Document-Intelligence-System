"""Segmentation: split a document into invoices, then queue one extraction per segment.

PDFs/images: per-page features (an invoice title near the top, invoice-number hits, `Page x of
y`, a totals block) decide most boundaries; uncertain ones go to the small model (segment_v1).
Spreadsheets: invoice-like sheets become one segment each; ledger sheets become one invoice per
row through column mapping, with no per-row LLM call.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from redis.exceptions import RedisError
from sqlalchemy import select

from app.ai.budget import BudgetExceeded
from app.ai.column_mapping import map_columns
from app.ai.extract import after_extract, upsert_invoice
from app.ai.normalize import (
    normalize_currency,
    normalize_invoice_number,
    parse_amount,
    parse_date,
)
from app.ai.prompts import build_user_content, load_prompt
from app.ai.providers.base import LLMRequest, ProviderError
from app.ai.router import CallContext, LLMRouter
from app.ai.schema import FIELDS, ColumnMapping, InvoiceExtraction, SegmentDecision
from app.db.models import Document, Page, ProcessingEvent
from app.db.session import worker_session
from app.pipeline.layout import render_for_llm
from app.pipeline.spreadsheets import column_letter
from app.services import progress, stage
from app.services.progress import get_sync_redis

log = structlog.get_logger(__name__)

Enqueue = Callable[..., None]
MAX_TIEBREAKS = 30
TITLE_LINES = 12  # till receipts print a long shop header before the title
_TITLE = re.compile(
    r"(?i)\b(invoice|tax invoice|rechnung|facture|factura|fatura|fattura|recibo|receipt)\b"
)
# Same-line whitespace only ([ \t], never \s): a label must not pair with a word on the next
# line. The number may carry a short series prefix ("FS 102/00049191") and contains a digit.
_NUMBER = re.compile(
    r"(?i)\b(?:invoice|inv|rechnung|facture|factura|fatura|bill)\b\.?[ \t]*"
    r"(?:simplificada[ \t]*)?(?:no\.?|nr\.?|n[º°o]\.?|number|num|#)?[ \t]*[:#.]?[ \t]*"
    r"((?:[A-Z]{1,4}[ \t])?[A-Z0-9][A-Z0-9\-/.]*\d[A-Z0-9\-/.]*)"
)
_MARKER = re.compile(r"(?i)\b(?:page|seite|page)\s+(\d{1,4})\s*(?:of|/|von|sur)\s*(\d{1,4})\b")
_TOTALS = re.compile(
    r"(?i)\b(?<!sub)(?<!sub-)(total|amount due|balance due|gesamtbetrag|summe)\b.*\d"
)


@dataclass(frozen=True)
class PageFeatures:
    title: bool
    numbers: frozenset[str]
    marker: tuple[int, int] | None
    totals: bool


def features(text: str) -> PageFeatures:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    marker = _MARKER.search(text)
    return PageFeatures(
        title=any(_TITLE.search(ln) for ln in lines[:TITLE_LINES]),
        numbers=frozenset(
            normalize_invoice_number(m.group(1))
            for m in _NUMBER.finditer(text)
            if any(c.isdigit() for c in m.group(1))
        ),
        marker=(int(marker.group(1)), int(marker.group(2))) if marker else None,
        totals=any(_TOTALS.search(ln) for ln in lines),
    )


def boundary(prev: PageFeatures, cur: PageFeatures) -> bool | None:
    """Does `cur` start a new invoice? True / False when the features agree, None if unsure."""
    if cur.marker is not None:
        return cur.marker[0] == 1
    if cur.numbers and prev.numbers:
        return cur.numbers.isdisjoint(prev.numbers)
    if cur.title and prev.totals:
        return True
    if cur.title or prev.totals:
        return None
    return False


def split(pages: Sequence[tuple[int, str]], decide: Callable[[int], bool]) -> list[tuple[int, int]]:
    """Page ranges, one per invoice. `decide(i)` settles an unsure boundary before pages[i]."""
    if not pages:
        return []
    feats = [features(text) for _, text in pages]
    ranges: list[tuple[int, int]] = []
    start = pages[0][0]
    for i in range(1, len(pages)):
        new = boundary(feats[i - 1], feats[i])
        if new is None:
            new = decide(i)
        if new:
            ranges.append((start, pages[i - 1][0]))
            start = pages[i][0]
    ranges.append((start, pages[-1][0]))
    return ranges


def _tiebreaker(
    pages: Sequence[tuple[int, str]], router: LLMRouter | None, ctx: CallContext
) -> Callable[[int], bool]:
    used = 0

    def decide(i: int) -> bool:
        nonlocal used
        fallback = features(pages[i][1]).title
        if router is None or used >= MAX_TIEBREAKS:
            return fallback
        used += 1
        prev_no, prev_text = pages[i - 1]
        cur_no, cur_text = pages[i]
        text = render_for_llm(
            [(prev_no, prev_text.splitlines()[-15:]), (cur_no, cur_text.splitlines()[:40])]
        )
        try:
            answer = router.call(
                LLMRequest(
                    system=load_prompt("segment_v1").text,
                    user_content=build_user_content(text),
                    schema_model=SegmentDecision,
                    purpose="segment",
                    small=True,
                    max_output_tokens=512,
                ),
                ctx,
            ).parsed
        except (ProviderError, BudgetExceeded) as exc:
            log.warning("segment.tiebreak_failed", error_type=type(exc).__name__)
            return fallback
        return bool(getattr(answer, "starts_new_invoice", fallback))

    return decide


@dataclass
class LedgerRow:
    sheet_row: int
    page_no: int
    extraction: InvoiceExtraction


def ledger_rows(
    page_no: int, sheet: str, layout: dict[str, Any], mapping: ColumnMapping
) -> list[LedgerRow]:
    """One invoice per data row, with the cell reference (`Sheet!C7: value`) as evidence."""
    header: list[str] = layout.get("header") or []
    columns = {
        f: header.index(h) for f, h in mapping.model_dump().items() if h is not None and h in header
    }
    out = []
    for raw in layout.get("rows") or []:
        row_no, cells = int(raw[0]), [str(c) for c in raw[1:]]
        fields: dict[str, Any] = {}
        for name in FIELDS:
            col = columns.get(name)
            value = cells[col].strip() if col is not None and col < len(cells) else ""
            fields[name] = _ledger_field(
                name, value, f"{sheet}!{column_letter(col or 0)}{row_no}", page_no
            )
        if fields["invoice_number"]["value"] is None and fields["total"]["value"] is None:
            continue  # a blank, heading or totals row
        out.append(LedgerRow(row_no, page_no, InvoiceExtraction.model_validate(fields)))
    return out


def _ledger_field(name: str, value: str, ref: str, page_no: int) -> dict[str, Any]:
    if not value:
        return {"value": None, "evidence": None, "confidence": "high"}
    typed: str | None = value[:500]
    if name in ("subtotal", "tax", "total"):
        amount = parse_amount(value) or parse_amount(value, "en_US")
        typed = format(amount, "f") if amount is not None else value[:40]
    elif name == "invoice_date":
        parsed = parse_date(value) or parse_date(value, "en_GB")
        typed = parsed.isoformat() if parsed else value[:500]
    elif name == "currency":
        typed = normalize_currency(value) or value[:500]
    return {"value": typed, "evidence": {"page": page_no, "text": f"{ref}: {value}"[:500]},
            "confidence": "high"}  # fmt: skip


def _load(document_id: UUID, run_no: int) -> tuple[Document, list[Page]] | None:
    with worker_session() as session:
        doc = session.get(Document, document_id)
        if doc is None or doc.run_no != run_no or doc.stage != "segmenting":
            return None
        pages = list(
            session.scalars(
                select(Page)
                .where(Page.document_id == document_id, Page.run_no == run_no)
                .order_by(Page.page_no)
            )
        )
        session.expunge_all()
        return doc, pages


def segment_document(
    document_id: UUID, run_no: int, router: LLMRouter | None, enqueue: Enqueue
) -> None:
    """Find the segments, store ledger rows as invoices, then queue extraction per segment."""
    loaded = _load(document_id, run_no)
    if loaded is None:
        log.info("segment.skipped", reason="stale run or stage")
        return
    doc, pages = loaded
    ctx = CallContext(document_id, run_no, max(1, len(pages)), _event_writer(document_id))
    redis = get_sync_redis()
    segments: list[tuple[int, int]] = []
    ledger: list[LedgerRow] = []
    if doc.detected_type in ("xlsx", "xls", "csv"):
        for page in pages:
            layout = page.layout or {}
            kind = layout.get("classification")
            if kind == "invoice":
                segments.append((page.page_no, page.page_no))
            elif kind == "ledger" and layout.get("rows"):
                mapping = map_columns(
                    layout.get("header") or [],
                    [r[1:] for r in layout["rows"][:5]],
                    router,
                    redis,
                    ctx,
                )
                ledger += ledger_rows(page.page_no, page.sheet_name or "Sheet", layout, mapping)
    else:
        texts = [(p.page_no, p.text) for p in pages]
        segments = split(texts, _tiebreaker(texts, router, ctx))
    _store(doc, run_no, segments, ledger, enqueue)


def _event_writer(document_id: UUID) -> Callable[[dict[str, Any]], None]:
    from app.ai.extract import llm_event_writer

    return llm_event_writer(document_id)


def _store(
    doc: Document, run_no: int, segments: list[tuple[int, int]], ledger: list[LedgerRow],
    enqueue: Enqueue,
) -> None:  # fmt: skip
    from app.ai.extract import Extracted, invoice_values, line_item_rows, stored_extraction
    from app.pipeline.ingest import lock_run

    total = len(segments) + len(ledger)
    with worker_session() as session:
        locked = lock_run(session, doc.id, run_no)
        if locked is None:
            return
        for i, row in enumerate(ledger, start=len(segments)):
            values = invoice_values(row.extraction) | {
                "page_start": row.page_no, "page_end": row.page_no, "sheet_row": row.sheet_row,
                "extraction": stored_extraction(Extracted(row.extraction, [], []), None,
                                                extra={"source": "ledger"}),
                "provider": "rules", "model": None, "prompt_version": None, "prompt_hash": None,
                "input_tokens": 0, "output_tokens": 0,
            }  # fmt: skip
            upsert_invoice(session, locked, i, values, line_item_rows(row.extraction))
        session.add(ProcessingEvent(
            document_id=doc.id, event="segmented",
            detail={"segments": [list(s) for s in segments], "ledger_rows": len(ledger),
                    "run": run_no},
        ))  # fmt: skip
        won = stage.advance(
            session, doc.id, "segmenting", "extracting", run_no=run_no, segment_count=total
        )
    if not won:
        log.info("segment.lost_race")
        return
    for i, (first, last) in enumerate(segments):
        enqueue("extract_segment", str(doc.id), i, first, last, run_no)
    log.info("segment.done", segments=len(segments), ledger_rows=len(ledger))
    with worker_session() as session:
        try:
            progress.publish(session, get_sync_redis(), doc.id, run_no=run_no, stage="extracting")
        except RedisError:
            session.rollback()
            log.warning("progress.publish_failed")
    after_extract(doc.id, run_no, enqueue)  # no LLM segments (pure ledger, or nothing found)
