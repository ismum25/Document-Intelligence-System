"""Manual corrections, approvals and rejections: one transaction each, under a row lock.

`apply`: lock the invoice, compare `version` (409 VERSION_CONFLICT if someone else saved
first), write one `corrections` row per change (old and new value), update the fields, re-run
validation, write a `processing_events` row, then bump `version`.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from babel.numbers import list_currencies
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.ai.normalize import normalize_invoice_number, normalize_supplier
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.security import utcnow
from app.db.models import (
    Correction,
    Document,
    Invoice,
    LineItem,
    ProcessingEvent,
    ValidationIssue,
)
from app.schemas.invoices import Change, dec
from app.validation.engine import refresh_document_status, validate_invoice

log = structlog.get_logger(__name__)

_DECIMAL = re.compile(r"^-?\d{1,14}(\.\d{1,4})?$")  # schemas.common.DecimalStr
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # tabs and newlines are fine
_LINE = re.compile(r"^line_items\[(\d+)\]\.(\w+)$")
AMOUNT_FIELDS = frozenset({"subtotal", "tax", "total", "quantity", "unit_price", "amount"})


def _invalid(path: str, detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_FAILED, 422, f"{path}: {detail}")


def parse_value(path: str, field: str, raw: str | None) -> Any:
    """The typed value for `field`, or 422 naming what's wrong (null clears the field)."""
    if raw is None or not raw.strip():
        return None
    value = raw.strip()
    if field in AMOUNT_FIELDS:
        if not _DECIMAL.fullmatch(value):
            raise _invalid(path, "use a plain decimal such as 1234.56")
        return Decimal(value).quantize(Decimal("0.0001"))  # numeric(18,4), as stored
    if field == "invoice_date":
        try:
            if not _ISO_DATE.fullmatch(value):
                raise ValueError
            return date.fromisoformat(value)
        except ValueError:
            raise _invalid(path, "use a date such as 2026-03-14") from None
    if _CONTROL.search(value):
        raise _invalid(path, "remove the control characters")
    if field == "currency":
        if value.upper() not in list_currencies():
            raise _invalid(path, "use an ISO 4217 code such as EUR")
        return value.upper()
    return value


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return dec(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _locked(session: Session, invoice_id: UUID, version: int) -> tuple[Invoice, Document]:
    inv = session.get(Invoice, invoice_id, with_for_update=True, populate_existing=True)
    doc = session.get(Document, inv.document_id) if inv else None
    if inv is None or doc is None or inv.run_no != doc.run_no:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Invoice not found")
    if inv.version != version:
        raise AppError(
            ErrorCode.VERSION_CONFLICT, 409,
            "Someone else changed this invoice. Reload to see their changes.",
        )  # fmt: skip
    if doc.status in ("queued", "processing"):
        raise AppError(ErrorCode.VERSION_CONFLICT, 409, "The document is being processed again")
    return inv, doc


def _mark_corrected(extraction: dict[str, Any], field: str, value: Any) -> dict[str, Any]:
    """The reviewer's value replaces the model's: confident, and no longer ungrounded."""
    out = dict(extraction)
    out[field] = {**(out.get(field) or {}), "value": _json(value), "confidence": "high",
                  "corrected": True}  # fmt: skip
    meta = dict(out.get("_meta") or {})
    meta["grounding"] = [g for g in meta.get("grounding", []) if g.get("field") != field]
    out["_meta"] = meta
    return out


def apply(
    session: Session,
    invoice_id: UUID,
    version: int,
    changes: list[Change],
    user_id: UUID,
    settings: Settings,
) -> Invoice:
    """Apply the changes in one transaction (commits) and return the revalidated invoice."""
    inv, doc = _locked(session, invoice_id, version)
    lines = {li.position: li for li in session.scalars(
        select(LineItem).where(LineItem.invoice_id == inv.id))}  # fmt: skip
    extraction = dict(inv.extraction or {})
    for change in changes:
        path = change.field_path
        line = _LINE.match(path)
        field = line.group(2) if line else path
        value = parse_value(path, field, change.value)
        if line:
            position = int(line.group(1))
            if position not in lines:
                if position != len(lines):
                    raise _invalid(path, "no such line item")
                lines[position] = LineItem(invoice_id=inv.id, position=position)
                session.add(lines[position])
            old = getattr(lines[position], field)
            setattr(lines[position], field, value)
        else:
            old = getattr(inv, field)
            setattr(inv, field, value)
            if field == "supplier_name":
                inv.supplier_norm = normalize_supplier(value) or None
            elif field == "invoice_number":
                inv.invoice_number_norm = normalize_invoice_number(value) or None
            extraction = _mark_corrected(extraction, field, value)
        session.add(Correction(invoice_id=inv.id, field_path=path, old_value=_json(old),
                               new_value=_json(value), corrected_by=user_id))  # fmt: skip
    inv.extraction = extraction
    session.flush()
    issues = validate_invoice(session, inv, doc, settings)
    inv.version += 1
    session.add(ProcessingEvent(
        document_id=doc.id, user_id=user_id, event="corrected",
        detail={"invoice_id": str(inv.id), "fields": [c.field_path for c in changes],
                "version": inv.version, "open_issues": len(issues)},
    ))  # fmt: skip
    refresh_document_status(session, doc.id)
    session.commit()
    log.info("invoice.corrected", invoice_id=str(inv.id), fields=len(changes), issues=len(issues))
    return inv


def decide(
    session: Session, invoice_id: UUID, version: int, decision: str, user_id: UUID
) -> Invoice:
    """Approve or reject (commits). Approval resolves the open issues as reviewed."""
    inv, doc = _locked(session, invoice_id, version)
    inv.review_status = decision
    inv.version += 1
    resolved = len(
        session.execute(
            update(ValidationIssue)
            .where(ValidationIssue.invoice_id == inv.id, ValidationIssue.resolved_at.is_(None))
            .values(resolved_at=utcnow(), resolved_by=user_id)
            .returning(ValidationIssue.id)
        ).all()
    )
    session.add(ProcessingEvent(
        document_id=doc.id, user_id=user_id, event=decision,
        detail={"invoice_id": str(inv.id), "version": inv.version, "issues_resolved": resolved},
    ))  # fmt: skip
    refresh_document_status(session, doc.id)
    session.commit()
    log.info("invoice.decided", invoice_id=str(inv.id), decision=decision)
    return inv
