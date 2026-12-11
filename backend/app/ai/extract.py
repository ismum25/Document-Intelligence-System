"""Extraction of one invoice segment: LLM -> normalize -> grounding -> (recheck) -> upsert.

No transaction is open during an LLM call: pages are read in one short session, the invoice is
written in another, under the document's run lock (FOR SHARE), so a reprocess waits for it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.ai.budget import BudgetExceeded
from app.ai.grounding import GroundingFinding, check_all
from app.ai.normalize import (
    normalize_currency,
    normalize_invoice_number,
    normalize_supplier,
    parse_date,
    to_decimal,
)
from app.ai.prompts import build_user_content, load_prompt
from app.ai.providers.base import LLMRequest, LLMResult, Purpose
from app.ai.router import CallContext, LLMRouter
from app.ai.schema import AMOUNT_FIELDS, FIELDS, InvoiceExtraction, TextField
from app.core.config import get_settings
from app.core.logging import context
from app.db.models import Document, Invoice, LineItem, Page, ProcessingEvent
from app.db.session import worker_session
from app.pipeline.layout import find_on_page, render_for_llm
from app.services import progress, stage
from app.services.progress import get_sync_redis
from app.storage import get_storage
from app.validation.rules import lines_reconcile

log = structlog.get_logger(__name__)

Enqueue = Callable[..., None]
EXTRACT_PROMPT = "extract_v2"
MAX_RECHECK_IMAGES = 4
MAX_ABS_AMOUNT = Decimal(10) ** 14  # numeric(18,4)
TOLERANCE = Decimal("0.01")


@dataclass
class PageData:
    page_no: int
    text: str
    lines: list[dict[str, Any]]
    ocr_confidence: float | None
    image_key: str | None


@dataclass
class SegmentInput:
    segments: int
    pages: list[PageData] = field(default_factory=list)

    def line_texts(self) -> list[tuple[int, list[str]]]:
        return [
            (p.page_no, [ln["text"] for ln in p.lines] if p.lines else p.text.splitlines())
            for p in self.pages
        ]


def llm_event_writer(document_id: UUID) -> Callable[[dict[str, Any]], None]:
    """Each LLM attempt becomes a processing_events row (provider, outcome, tokens; no content)."""
    job_id = context().get("job_id")

    def write(event: dict[str, Any]) -> None:
        detail = {k: v for k, v in event.items() if k != "latency_ms"}
        with worker_session() as session:
            session.add(ProcessingEvent(
                document_id=document_id, job_id=job_id, event="llm_call", detail=detail,
                duration_ms=event.get("latency_ms"),
            ))  # fmt: skip
            session.commit()

    return write


def load_segment(document_id: UUID, run_no: int, first: int, last: int) -> SegmentInput | None:
    """The segment's pages, or None if the document left this run or the extracting stage."""
    with worker_session() as session:
        doc = session.get(Document, document_id)
        if doc is None or doc.run_no != run_no or doc.stage != "extracting":
            return None
        rows = session.scalars(
            select(Page)
            .where(Page.document_id == document_id, Page.run_no == run_no)
            .where(Page.page_no.between(first, last))
            .order_by(Page.page_no)
        ).all()
        return SegmentInput(
            segments=doc.segment_count or 1,
            pages=[
                PageData(
                    page_no=p.page_no,
                    text=p.text,
                    lines=(p.layout or {}).get("lines") or [],
                    ocr_confidence=p.ocr_confidence,
                    image_key=p.image_key,
                )  # fmt: skip
                for p in rows
            ],
        )


def _amount(value: str | None) -> Decimal | None:
    parsed = to_decimal(value)
    return parsed if parsed is not None and parsed.copy_abs() < MAX_ABS_AMOUNT else None


def arithmetic_problems(ex: InvoiceExtraction) -> list[str]:
    """Plain sentences naming the sums that don't hold (used for the recheck note)."""
    subtotal, tax, total = (_amount(getattr(ex, f).value) for f in AMOUNT_FIELDS)
    problems = []
    if subtotal is not None and tax is not None and total is not None:
        if abs(subtotal + tax - total) > TOLERANCE:
            problems.append(f"subtotal {subtotal} + tax {tax} = {subtotal + tax}, total is {total}")
    amounts = [a for li in ex.line_items if (a := _amount(li.amount)) is not None]
    if amounts and subtotal is not None and not lines_reconcile(amounts, subtotal, tax, total):
        lines_total = sum(amounts, Decimal(0))
        problems.append(f"line items add up to {lines_total}, subtotal is {subtotal}")
    return problems


def _call(
    router: LLMRouter, prompt_name: str, text: str, ctx: CallContext, *,
    note: str | None = None, images: tuple[bytes, ...] = (), purpose: Purpose = "extract",
) -> tuple[InvoiceExtraction, LLMResult]:  # fmt: skip
    prompt = load_prompt(prompt_name)
    result = router.call(
        LLMRequest(
            system=prompt.text,
            user_content=build_user_content(text, note=note),
            schema_model=InvoiceExtraction,
            purpose=purpose,
            images=images,
            timeout_s=float(get_settings().llm_timeout_s),
        ),
        ctx,
    )
    if not isinstance(result.parsed, InvoiceExtraction):  # the router validated this schema
        raise TypeError("unexpected answer type")
    return result.parsed, result


def _images(seg: SegmentInput) -> tuple[bytes, ...]:
    storage = get_storage(get_settings().storage_root)
    out = []
    for page in seg.pages[:MAX_RECHECK_IMAGES]:
        if page.image_key and (path := storage.path(page.image_key)).exists():
            out.append(path.read_bytes())
    return tuple(out)


@dataclass
class Extracted:
    extraction: InvoiceExtraction
    findings: list[GroundingFinding]
    results: list[LLMResult]
    rechecked: bool = False
    error: str | None = None


def extract(
    seg: SegmentInput, first: int, last: int, router: LLMRouter, ctx: CallContext
) -> Extracted:
    """LLM extraction plus the evidence check.

    Pages read by OCR (scans, photos) go to the model with their page images on the first call:
    OCR misreads digits and separators, the image doesn't. When the sums still fail, one recheck
    names the discrepancy. The better answer wins: for OCR'd pages the one that adds up (their
    OCR text is a poor yardstick for evidence), otherwise the better-grounded one.
    """
    text = render_for_llm(seg.line_texts())
    page_texts = {p.page_no: p.text for p in seg.pages}
    page_range = range(first, last + 1)
    scanned = any(p.ocr_confidence is not None for p in seg.pages)
    images = _images(seg) if scanned else ()
    try:
        ex, result = _call(router, EXTRACT_PROMPT, text, ctx, images=images)
    except BudgetExceeded:
        return Extracted(InvoiceExtraction.model_validate(_EMPTY), [], [], error="BUDGET_EXCEEDED")
    best = Extracted(ex, check_all(ex, page_texts, page_range), [result])
    problems = arithmetic_problems(ex)
    if not problems:
        return best
    images = images or _images(seg)
    if not images:
        return best
    note = "Re-read these from the page images: " + "; ".join(problems)
    try:
        ex2, result2 = _call(
            router, "recheck_v1", text, ctx, note=note, images=images, purpose="recheck"
        )
    except BudgetExceeded:
        return best
    findings2 = check_all(ex2, page_texts, page_range)
    adds_up = not arithmetic_problems(ex2)
    new_key = (not adds_up, len(findings2)) if scanned else (len(findings2), not adds_up)
    old_key = (True, len(best.findings)) if scanned else (len(best.findings), True)
    log.info("extract.rechecked", findings_before=len(best.findings),
             findings_after=len(findings2), adds_up=adds_up)  # fmt: skip
    if new_key < old_key:
        return Extracted(ex2, findings2, [result, result2], rechecked=True)
    best.results.append(result2)
    best.rechecked = True
    return best


_EMPTY: dict[str, Any] = {name: {"value": None, "evidence": None} for name in FIELDS} | {
    "line_items": [],
    "document_issues": [],
}


def _boxes(ex: InvoiceExtraction, seg: SegmentInput) -> dict[str, dict[str, Any]]:
    """Where each field's evidence sits on its page (line bbox in viewer pixels)."""
    by_page = {p.page_no: p.lines for p in seg.pages}
    boxes: dict[str, dict[str, Any]] = {}
    for name in FIELDS:
        f: Any = getattr(ex, name)
        if f.value is None or f.evidence is None or not f.evidence.text:
            continue
        lines = by_page.get(f.evidence.page or 0) or []
        match = find_on_page([ln["text"] for ln in lines], f.evidence.text, threshold=80)
        if match is not None and "bbox" in lines[match.line_index]:
            boxes[name] = {"page": f.evidence.page, "bbox": lines[match.line_index]["bbox"]}
    return boxes


def invoice_values(ex: InvoiceExtraction) -> dict[str, Any]:
    """Typed column values. Unparseable values stay null here; rules see the raw text."""
    currency_raw = ex.currency.value
    invoice_date = parse_date(ex.invoice_date.value)
    return {
        "invoice_number": ex.invoice_number.value,
        "invoice_number_norm": normalize_invoice_number(ex.invoice_number.value) or None,
        "invoice_date": invoice_date
        if invoice_date is None or invoice_date > date(1, 1, 1)
        else None,
        "supplier_name": ex.supplier_name.value,
        "supplier_norm": normalize_supplier(ex.supplier_name.value) or None,
        "customer_name": ex.customer_name.value,
        "subtotal": _amount(ex.subtotal.value),
        "tax": _amount(ex.tax.value),
        "total": _amount(ex.total.value),
        "currency": normalize_currency(currency_raw) if currency_raw else None,
    }


def stored_extraction(
    out: Extracted, seg: SegmentInput | None, *, extra: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The `invoices.extraction` JSON: the model's answer (ungrounded fields lowered to `low`)
    plus `_meta` (grounding findings, evidence boxes, OCR confidence, recheck, errors)."""
    ex = out.extraction.model_copy(deep=True)
    for finding in out.findings:
        f: TextField = getattr(ex, finding.field)
        f.confidence = "low"
    confidences = [
        p.ocr_confidence for p in (seg.pages if seg else []) if p.ocr_confidence is not None
    ]
    meta: dict[str, Any] = {
        "grounding": [{"field": f.field, "reason": f.reason} for f in out.findings],
        "boxes": _boxes(out.extraction, seg) if seg else {},
        "ocr_confidence_min": round(min(confidences), 3) if confidences else None,
        "rechecked": out.rechecked,
        **({"error": out.error} if out.error else {}),
        **(extra or {}),
    }
    return ex.model_dump(mode="json") | {"_meta": meta}


def upsert_invoice(
    session: Session,
    doc: Document,
    segment_no: int,
    values: Mapping[str, Any],
    line_items: list[dict[str, Any]],
) -> UUID:
    """Insert or replace the run's invoice for `segment_no` (and its line items); the caller
    holds the run lock and commits. Replacing bumps `version`, so stale edits get a 409."""
    row = {"document_id": doc.id, "segment_no": segment_no, "run_no": doc.run_no,
           "review_status": "needs_review", **values}  # fmt: skip
    stmt = insert(Invoice).values(**row)
    invoice_id: UUID = session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Invoice.document_id, Invoice.segment_no],
            set_={k: stmt.excluded[k] for k in row if k not in ("document_id", "segment_no")}
            | {"version": Invoice.version + 1},
        ).returning(Invoice.id)
    ).scalar_one()
    session.execute(delete(LineItem).where(LineItem.invoice_id == invoice_id))
    if line_items:
        session.execute(
            insert(LineItem),
            [{"invoice_id": invoice_id, "position": i, **li} for i, li in enumerate(line_items)],
        )
    return invoice_id


def line_item_rows(ex: InvoiceExtraction) -> list[dict[str, Any]]:
    return [
        {
            "description": li.description,
            "quantity": _amount(li.quantity),
            "unit_price": _amount(li.unit_price),
            "amount": _amount(li.amount),
            "page_no": li.page,
        }
        for li in ex.line_items
    ]


def extract_segment(
    document_id: UUID, segment_no: int, first: int, last: int, run_no: int, router: LLMRouter
) -> bool:
    """Extract and store one segment; False when the document left this run (stale task)."""
    seg = load_segment(document_id, run_no, first, last)
    if seg is None:
        log.info("extract.skipped", reason="stale run or stage")
        return False
    ctx = CallContext(document_id, run_no, seg.segments, llm_event_writer(document_id))
    out = extract(seg, first, last, router, ctx)
    from app.pipeline.ingest import lock_run

    prompt = load_prompt(EXTRACT_PROMPT)
    last_result = out.results[-1] if out.results else None
    values = invoice_values(out.extraction) | {
        "page_start": first,
        "page_end": last,
        "extraction": stored_extraction(out, seg),
        "provider": last_result.provider if last_result else None,
        "model": last_result.model if last_result else None,
        "prompt_version": prompt.version if last_result else None,
        "prompt_hash": prompt.sha256 if last_result else None,
        "input_tokens": sum(r.input_tokens for r in out.results),
        "output_tokens": sum(r.output_tokens for r in out.results),
    }
    with worker_session() as session:
        doc = lock_run(session, document_id, run_no)
        if doc is None:
            return False
        upsert_invoice(session, doc, segment_no, values, line_item_rows(out.extraction))
        session.commit()
    log.info(
        "extract.stored",
        segment_no=segment_no,
        provider=values["provider"],
        ungrounded=len(out.findings),
        rechecked=out.rechecked,
        error=out.error,
    )
    return True


def after_extract(document_id: UUID, run_no: int, enqueue: Enqueue) -> None:
    """Once every segment of the run has its invoice, move extracting -> validating (once)."""
    with worker_session() as session:
        doc = session.get(Document, document_id)
        if doc is None or doc.run_no != run_no or doc.segment_count is None:
            return
        done = session.scalar(
            select(func.count()).where(Invoice.document_id == document_id, Invoice.run_no == run_no)
        )
        if int(done or 0) >= doc.segment_count and stage.advance(
            session, document_id, "extracting", "validating", run_no=run_no
        ):
            enqueue("validate_document", str(document_id), run_no)
            try:
                progress.publish(
                    session, get_sync_redis(), document_id, run_no=run_no, stage="validating"
                )
            except Exception:  # cosmetic; the stage change is committed
                session.rollback()
                log.warning("progress.publish_failed")
