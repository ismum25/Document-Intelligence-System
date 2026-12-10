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
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ErrorCode
from app.core.security import utcnow
from app.db.models import Document, Invoice, Page, ProcessingEvent
from app.db.session import worker_session
from app.pipeline import filetype, images, pdf, preprocess, spreadsheets
from app.pipeline.layout import Line, Word, build_lines, clean_text, layout_json, page_text
from app.pipeline.ocr.base import OcrEngine, get_engine, ocr_with_retry
from app.pipeline.preprocess import normalize_geometry
from app.services import progress, stage
from app.services.progress import get_sync_redis
from app.services.retention import lock_object
from app.storage import get_storage
from app.validation.engine import document_status_for

log = structlog.get_logger(__name__)

Enqueue = Callable[..., None]
PAGE_CHUNK = 25
MAX_VIEWER_PNG_BYTES = 50 * 1024 * 1024
TESSERACT_MAX_SIDE = 32767
MAX_LEDGER_ROWS = 5000  # rows of one ledger sheet that become invoices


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


def publish_quietly(session: Session, redis: Any, document_id: UUID, **changes: Any) -> None:
    # After the stage compare-and-set and the fan-out, a progress event is cosmetic: a Redis
    # error here must not make the task retry and redo work.
    try:
        progress.publish(session, redis, document_id, **changes)
    except RedisError:
        session.rollback()
        log.warning("progress.publish_failed")


def ingest_document(
    document_id: UUID, enqueue: Enqueue, *, run_no: int, resume: bool = False
) -> None:
    """First task of a run: re-sniff, count pages, fan out page ranges (or parse sheets).

    Only the caller that wins `parsing -> ocr` fans out. `resume` (a Celery retry of this task)
    lets a run whose fan-out failed after that compare-and-set send the page tasks again.
    """
    settings = get_settings()
    storage = get_storage(settings.storage_root)
    redis = get_sync_redis()
    with worker_session() as session:
        doc = _load(session, document_id)
        if doc is None or doc.run_no != run_no or doc.storage_key is None:
            log.info("ingest.skipped", reason="missing or stale run")
            return
        if resume and doc.status == "processing" and doc.stage == "ocr" and doc.page_count:
            page_count, kind = doc.page_count, doc.detected_type
        elif doc.stage in (None, "parsing") and doc.status in ("queued", "processing"):
            path = storage.path(doc.storage_key)
            stage.advance(session, document_id, None, "parsing", run_no=run_no)
            progress.publish(
                session, redis, document_id, run_no=run_no, status="processing", stage="parsing"
            )
            kind = filetype.sniff(path, deep=True).kind  # re-check; prove zip sizes first
            if kind in ("xlsx", "xls", "csv"):
                _ingest_sheets(session, redis, doc, kind, enqueue)
                return
            if kind == "pdf":
                page_count = pdf.open_pdf(path, settings.max_pages).page_count
            else:
                page_count = images.count_pages(path, settings.max_pages)
            if not stage.advance(
                session, document_id, "parsing", "ocr", run_no=run_no, page_count=page_count
            ):
                log.info("ingest.lost_race")  # another delivery already fanned out
                return
        else:
            log.info("ingest.skipped", status=doc.status, stage=doc.stage)  # redelivery
            return
        for first in range(1, page_count + 1, PAGE_CHUNK):
            last = min(first + PAGE_CHUNK - 1, page_count)
            enqueue("process_page_range", str(document_id), first, last, run_no)
        log.info("ingest.fanned_out", kind=kind, page_count=page_count, chunk=PAGE_CHUNK)
        publish_quietly(session, redis, document_id, run_no=run_no, stage="ocr")


def _ingest_sheets(
    session: Session, redis: Any, doc: Document, kind: str, enqueue: Enqueue
) -> None:
    path = get_storage(get_settings().storage_root).path(doc.storage_key or "")
    sheets = [spreadsheets.read_csv(path)] if kind == "csv" else spreadsheets.read_workbook(path)
    run_no = doc.run_no
    for page_no, sheet in enumerate(sheets, start=1):
        classification = spreadsheets.classify_sheet(sheet)
        header_row = spreadsheets.detect_header_row(sheet)
        locked = lock_run(session, doc.id, run_no)
        if locked is None:
            return
        layout: dict[str, Any] = {
            "kind": "sheet",
            "classification": classification,
            "header_row": header_row,
            "row_count": len(sheet.rows),
            "cols": max((len(r) for r in sheet.rows), default=0),
            "merged": [list(map(list, m)) for m in sheet.merged],
            "truncated": sheet.truncated,
        }
        if classification == "ledger":  # rows for the ledger path, which never re-reads the file
            layout["header"] = sheet.rows[header_row]
            layout["rows"] = [
                [i + 1, *row]
                for i, row in enumerate(sheet.rows[header_row + 1 :], start=header_row + 1)
                if any(row)
            ][:MAX_LEDGER_ROWS]
        _upsert_page(
            session,
            locked,
            page_no,
            source="spreadsheet",
            text=clean_text(spreadsheets.sheet_to_text(sheet)),
            layout=layout,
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
    if stage.advance(
        session, doc.id, "parsing", "segmenting", run_no=run_no, page_count=len(sheets)
    ):
        enqueue("segment_document", str(doc.id), run_no)
        publish_quietly(
            session, redis, doc.id, run_no=run_no, stage="segmenting", recount_pages=True
        )


def process_pages(document_id: UUID, first: int, last: int, run_no: int) -> Iterator[int]:
    """Extract text for pages `first..last` of run `run_no`, yielding each page once stored.

    Upserts by (document_id, page_no), so a retry or redelivery never duplicates rows.
    """
    settings = get_settings()
    storage = get_storage(settings.storage_root)
    redis = get_sync_redis()
    with worker_session() as session:
        doc = _load(session, document_id)
        if doc is None or doc.run_no != run_no or doc.status != "processing" or doc.stage != "ocr":
            log.info("pages.skipped", status=doc.status if doc else None)
            return
        kind, key = doc.detected_type, doc.storage_key or ""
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
                    scan = pdf.render_page(
                        page, pdf.OCR_DPI, max_pixels=preprocess.MAX_OCR_PIXELS, gray=True
                    )
                    result = _ocr_image(scan, engine, pdf.viewer_size(page)[0])
                    del scan
            else:
                engine = engine or get_engine(settings.ocr_engine)
                result = _ocr_image(images.load_page(path, page_no - 1, "L"), engine, None)
            if not _store_page(document_id, run_no, page_no, result):
                log.info("pages.stale_run", page_no=page_no)
                return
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
                publish_quietly(session, redis, document_id, run_no=run_no, recount_pages=True)
            yield page_no
    finally:
        if pdf_doc is not None:
            pdf_doc.close()


def after_pages(document_id: UUID, run_no: int, enqueue: Enqueue) -> None:
    """When the last page of the run is in, move ocr -> segmenting exactly once."""
    redis = get_sync_redis()
    with worker_session() as session:
        if stage.all_pages_done(session, document_id) and stage.advance(
            session, document_id, "ocr", "segmenting", run_no=run_no
        ):
            enqueue("segment_document", str(document_id), run_no)
            publish_quietly(
                session, redis, document_id, run_no=run_no, stage="segmenting", recount_pages=True
            )


def lock_run(session: Session, document_id: UUID, run_no: int) -> Document | None:
    """The document locked FOR SHARE if it is still on `run_no` (reprocess takes FOR UPDATE)."""
    doc = session.get(Document, document_id, with_for_update={"read": True}, populate_existing=True)
    if doc is None or doc.run_no != run_no:
        session.rollback()
        return None
    return doc


def _digital_page(page: Any) -> PageResult:
    image = pdf.render_page(page, pdf.VIEW_DPI, max_pixels=images.VIEWER_MAX_PIXELS)
    lines = build_lines(pdf.extract_words(page, scale=image.width / page.rect.width))
    return PageResult(
        source="text_layer", lines=lines, width=image.width, height=image.height,
        png=images.save_viewer_png(image),
    )  # fmt: skip


def _ocr_image(image: Image.Image, engine: OcrEngine, viewer_width: int | None) -> PageResult:
    """Geometry-normalise, OCR (with retry), and derive the viewer image from the same geometry."""
    gray = normalize_geometry(np.asarray(image.convert("L")))
    image.close()  # the colour pixels aren't needed again
    if max(gray.shape) > TESSERACT_MAX_SIDE:  # e.g. 500 x 119000: no engine reads that shape
        raise filetype.rejected(ErrorCode.FILE_TOO_LARGE, "The page is too long or wide to read")
    result = ocr_with_retry(gray, engine)
    height, width = gray.shape
    # Never enlarge the OCR image for the viewer, and stay within the viewer pixel budget.
    target = min(viewer_width or images.VIEWER_MAX_WIDTH, width, images.VIEWER_MAX_WIDTH)
    target = min(target, max(1, int((images.VIEWER_MAX_PIXELS * width / height) ** 0.5)))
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


def _store_page(document_id: UUID, run_no: int, page_no: int, result: PageResult) -> bool:
    """Store the viewer PNG and upsert the page; False if the document moved to a newer run."""
    storage = get_storage(get_settings().storage_root)
    stored = storage.save_stream(io.BytesIO(result.png), MAX_VIEWER_PNG_BYTES)
    with worker_session() as session:
        doc = lock_run(session, document_id, run_no)  # a reprocess waits for this write
        if doc is None:
            return False
        lock_object(session, stored.key)
        if not storage.path(stored.key).exists():  # a purge removed the shared copy meanwhile
            storage.save_stream(io.BytesIO(result.png), MAX_VIEWER_PNG_BYTES)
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
    return True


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


def finalize_document(document_id: UUID, run_no: int) -> str | None:
    """Terminal status: completed when every invoice is approved/auto-approved, else needs_review.

    A document with no invoices needs a human look. Returns the status set, or None if skipped.
    """
    redis = get_sync_redis()
    with worker_session() as session:
        doc = _load(session, document_id)
        if doc is None or doc.status != "processing" or doc.run_no != run_no:
            return None
        statuses = list(
            session.scalars(
                select(Invoice.review_status).where(
                    Invoice.document_id == doc.id, Invoice.run_no == run_no
                )
            )
        )
        status = document_status_for(statuses)
        event = progress.publish(
            session, redis, document_id, run_no=run_no, status=status, completed_at=utcnow()
        )
        if event is None:
            return None
        session.add(
            ProcessingEvent(
                document_id=doc.id,
                event="finalized",
                detail={"status": status, "invoices": len(statuses), "run": run_no},
            )
        )
        session.commit()
    log.info("document.finalized", status=status, invoices=len(statuses))
    return status


def mark_failed(document_id: UUID, code: str, detail: str, run_no: int | None = None) -> None:
    """Record a terminal failure (of `run_no` only, if given) and notify subscribers."""
    with worker_session() as session:
        progress.publish(
            session,
            get_sync_redis(),
            document_id,
            run_no=run_no,
            status="failed",
            error_code=code,
            error_detail=detail[:500],
            completed_at=utcnow(),
        )
