"""Ingestion: route a stored file by type and turn every page or sheet into a `pages` row.

These functions know nothing about Celery: `app.workers.tasks` wraps them (jobs rows, logging,
retries, error codes) and passes `enqueue` for follow-up work.
"""

from __future__ import annotations

import io
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import numpy as np
import structlog
from PIL import Image
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ErrorCode
from app.core.security import utcnow
from app.db.models import Document, Invoice, Page, ProcessingEvent
from app.db.session import worker_session
from app.pipeline import filetype, images, pdf, spreadsheets
from app.pipeline.layout import Line, Word, build_lines, clean_text, layout_json, page_text
from app.pipeline.ocr.base import OcrEngine, get_engine, ocr_with_retry
from app.pipeline.preprocess import normalize_geometry
from app.services import progress, stage
from app.services.progress import get_sync_redis
from app.services.retention import lock_object
from app.storage import get_storage

log = structlog.get_logger(__name__)

Enqueue = Callable[..., None]
PAGE_CHUNK = 25
MAX_VIEWER_PNG_BYTES = 50 * 1024 * 1024


@dataclass
class PageResult:
    source: str
    lines: list[Line]
    width: int
    height: int
    png: bytes
    confidence: float | None = None
    engine: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _load(session: Session, document_id: UUID) -> Document | None:
    doc = session.get(Document, document_id)
    if doc is None:
        log.warning("document.missing")
    return doc


def ingest_document(document_id: UUID, enqueue: Enqueue) -> None:
    """First task for a document: re-sniff, count pages, fan out page ranges (or parse sheets)."""
    settings = get_settings()
    storage = get_storage(settings.storage_root)
    redis = get_sync_redis()
    with worker_session() as session:
        doc = _load(session, document_id)
        if (
            doc is None
            or doc.stage not in (None, "parsing")
            or doc.status
            not in (
                "queued",
                "processing",
            )
        ):
            log.info("ingest.skipped", status=doc.status if doc else None)  # redelivery
            return
        if doc.storage_key is None:
            raise filetype.rejected(ErrorCode.CORRUPT_FILE, "No stored file")
        path = storage.path(doc.storage_key)
        stage.advance(session, document_id, None, "parsing")
        progress.publish(session, redis, document_id, status="processing", stage="parsing")
        detected = filetype.sniff(path)  # don't trust the API's result alone
        if detected.kind in ("xlsx", "xls", "csv"):
            _ingest_sheets(session, redis, doc, detected.kind, enqueue)
            return
        if detected.kind == "pdf":
            page_count = pdf.open_pdf(path, settings.max_pages).page_count
        else:
            page_count = images.count_pages(path, settings.max_pages)
        stage.advance(session, document_id, "parsing", "ocr")
        progress.publish(session, redis, document_id, stage="ocr", page_count=page_count)
    for first in range(1, page_count + 1, PAGE_CHUNK):
        enqueue(
            "process_page_range", str(document_id), first, min(first + PAGE_CHUNK - 1, page_count)
        )
    log.info("ingest.fanned_out", kind=detected.kind, page_count=page_count, chunk=PAGE_CHUNK)


def _ingest_sheets(
    session: Session, redis: Any, doc: Document, kind: str, enqueue: Enqueue
) -> None:
    path = get_storage(get_settings().storage_root).path(doc.storage_key or "")
    sheets = [spreadsheets.read_csv(path)] if kind == "csv" else spreadsheets.read_workbook(path)
    for page_no, sheet in enumerate(sheets, start=1):
        classification = spreadsheets.classify_sheet(sheet)
        header_row = spreadsheets.detect_header_row(sheet)
        _upsert_page(
            session,
            doc,
            page_no,
            source="spreadsheet",
            text=clean_text(spreadsheets.sheet_to_text(sheet)),
            layout={
                "kind": "sheet",
                "classification": classification,
                "header_row": header_row,
                "rows": len(sheet.rows),
                "cols": max((len(r) for r in sheet.rows), default=0),
                "merged": [list(map(list, m)) for m in sheet.merged],
                "truncated": sheet.truncated,
            },
            sheet_name=sheet.name,
        )
        session.commit()
        log.info(
            "sheet.parsed",
            page_no=page_no,
            classification=classification,
            rows=len(sheet.rows),
            truncated=sheet.truncated,
        )
    progress.publish(session, redis, doc.id, page_count=len(sheets), recount_pages=True)
    # Phase 3 routes sheets to segmentation (invoice sheets) or the ledger path from here.
    if stage.advance(session, doc.id, "parsing", "segmenting"):
        progress.publish(session, redis, doc.id, stage="segmenting")
        enqueue("finalize_document", str(doc.id))


def process_pages(document_id: UUID, first: int, last: int) -> Iterator[int]:
    """Extract text for pages `first..last`, yielding each page number once it's stored.

    Upserts by (document_id, page_no), so a retry or redelivery never duplicates rows.
    """
    settings = get_settings()
    storage = get_storage(settings.storage_root)
    redis = get_sync_redis()
    with worker_session() as session:
        doc = _load(session, document_id)
        if doc is None or doc.status != "processing" or doc.stage != "ocr":
            log.info("pages.skipped", status=doc.status if doc else None)
            return
        kind, run_no, key = doc.detected_type, doc.run_no, doc.storage_key or ""
    path = storage.path(key)
    engine: OcrEngine | None = None
    pdf_doc = pdf.open_document(path) if kind == "pdf" else None
    try:
        for page_no in range(first, last + 1):
            started = time.perf_counter()
            if pdf_doc is not None:
                page = pdf_doc[page_no - 1]
                if pdf.classify_page(page) == "digital":
                    result = _digital_page(page)
                else:
                    engine = engine or get_engine(settings.ocr_engine)
                    result = _ocr_image(
                        pdf.render_page(page, pdf.OCR_DPI), engine, pdf.viewer_size(page)[0]
                    )
            else:
                engine = engine or get_engine(settings.ocr_engine)
                result = _ocr_image(images.load_page(path, page_no - 1), engine, None)
            _store_page(document_id, run_no, page_no, result)
            duration_ms = round((time.perf_counter() - started) * 1000)
            if result.source == "ocr":
                log.info(
                    "ocr.page_done",
                    page_no=page_no,
                    engine=result.engine,
                    mean_confidence=round(result.confidence or 0.0, 3),
                    profile=result.extra.get("profile"),
                    lines=len(result.lines),
                    duration_ms=duration_ms,
                )
            else:
                log.info(
                    "page.text_layer_done",
                    page_no=page_no,
                    lines=len(result.lines),
                    duration_ms=duration_ms,
                )
            with worker_session() as session:
                progress.publish(session, redis, document_id, recount_pages=True)
            yield page_no
    finally:
        if pdf_doc is not None:
            pdf_doc.close()


def after_pages(document_id: UUID, enqueue: Enqueue) -> None:
    """When the last page of the run is in, move ocr -> segmenting exactly once."""
    redis = get_sync_redis()
    with worker_session() as session:
        if stage.all_pages_done(session, document_id) and stage.advance(
            session, document_id, "ocr", "segmenting"
        ):
            progress.publish(session, redis, document_id, stage="segmenting", recount_pages=True)
            # Phase 3 enqueues segment_document here; until then the document is finalised.
            enqueue("finalize_document", str(document_id))


def _digital_page(page: Any) -> PageResult:
    lines = build_lines(pdf.extract_words(page))
    image = pdf.render_page(page, pdf.VIEW_DPI)
    return PageResult(
        source="text_layer", lines=lines, width=image.width, height=image.height,
        png=images.save_viewer_png(image),
    )  # fmt: skip


def _ocr_image(image: Image.Image, engine: OcrEngine, viewer_width: int | None) -> PageResult:
    """Geometry-normalise, OCR (with retry), and derive the viewer image from the same geometry."""
    gray = normalize_geometry(np.asarray(image))
    result = ocr_with_retry(gray, engine)
    height, width = gray.shape
    target = viewer_width or min(width, images.VIEWER_MAX_WIDTH)
    scale = target / width
    viewer = Image.fromarray(gray)
    if scale != 1.0:
        viewer = viewer.resize((target, max(1, round(height * scale))), Image.Resampling.LANCZOS)
    words = [
        Word(
            text=line.text,
            x0=line.bbox[0] * scale,
            y0=line.bbox[1] * scale,
            x1=line.bbox[2] * scale,
            y1=line.bbox[3] * scale,
            conf=line.confidence,
        )
        for line in result.lines
    ]
    return PageResult(
        source="ocr",
        lines=build_lines(words),
        width=viewer.width,
        height=viewer.height,
        png=images.save_viewer_png(viewer),
        confidence=result.mean_confidence,
        engine=engine.name,
        extra={"profile": result.profile},
    )


def _store_page(document_id: UUID, run_no: int, page_no: int, result: PageResult) -> None:
    storage = get_storage(get_settings().storage_root)
    stored = storage.save_stream(io.BytesIO(result.png), MAX_VIEWER_PNG_BYTES)
    with worker_session() as session:
        lock_object(session, stored.key)
        if not storage.path(stored.key).exists():  # a purge removed the shared copy meanwhile
            storage.save_stream(io.BytesIO(result.png), MAX_VIEWER_PNG_BYTES)
        doc = session.get(Document, document_id)
        if doc is None or doc.run_no != run_no:  # reprocessed meanwhile: this run is stale
            return
        _upsert_page(
            session,
            doc,
            page_no,
            source=result.source,
            text=page_text(result.lines),
            layout=layout_json(
                result.lines,
                page_no,
                result.width,
                result.height,
                engine=result.engine,
                **result.extra,
            ),
            ocr_confidence=result.confidence,
            image_key=stored.key,
        )
        session.commit()


def _upsert_page(session: Session, doc: Document, page_no: int, **values: Any) -> None:
    values["text"] = clean_text(values["text"])
    row = {"document_id": doc.id, "page_no": page_no, "run_no": doc.run_no, **values}
    stmt = insert(Page).values(**row)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Page.document_id, Page.page_no],
            set_={k: stmt.excluded[k] for k in row if k not in ("document_id", "page_no")},
        )
    )


def finalize_document(document_id: UUID) -> str | None:
    """Terminal status: completed when every invoice is approved/auto-approved, else needs_review.

    A document with no invoices needs a human look. Returns the status set, or None if skipped.
    """
    redis = get_sync_redis()
    with worker_session() as session:
        doc = _load(session, document_id)
        if doc is None or doc.status != "processing":
            return None
        statuses = list(
            session.scalars(select(Invoice.review_status).where(Invoice.document_id == doc.id))
        )
        status = (
            "completed"
            if statuses and all(s in ("auto_approved", "approved") for s in statuses)
            else "needs_review"
        )
        session.add(
            ProcessingEvent(
                document_id=doc.id,
                event="finalized",
                detail={"status": status, "invoices": len(statuses)},
            )
        )
        session.commit()
        progress.publish(session, redis, document_id, status=status, completed_at=utcnow())
    log.info("document.finalized", status=status, invoices=len(statuses))
    return status


def mark_failed(document_id: UUID, code: str, detail: str) -> None:
    """Record a terminal failure with a safe, user-facing detail and notify subscribers."""
    with worker_session() as session:
        progress.publish(
            session,
            get_sync_redis(),
            document_id,
            status="failed",
            error_code=code,
            error_detail=detail[:500],
            completed_at=utcnow(),
        )
