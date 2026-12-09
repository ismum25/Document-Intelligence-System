"""Corrections, approvals and rejections. Each runs in one transaction under a row lock."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

import structlog
from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import API_PREFIX
from app.api.deps import AppSettings, AuthUser, DbSession
from app.db.models import Invoice, LineItem, ValidationIssue
from app.schemas.invoices import CorrectionIn, DecisionIn, InvoiceOut, invoice_out
from app.services import corrections

log = structlog.get_logger(__name__)
router = APIRouter(prefix=f"{API_PREFIX}/invoices", tags=["invoices"])


async def _out(db: AsyncSession, inv: Invoice) -> InvoiceOut:
    lines = list(
        await db.scalars(
            select(LineItem).where(LineItem.invoice_id == inv.id).order_by(LineItem.position)
        )
    )
    issues = list(await db.scalars(
        select(ValidationIssue)
        .where(ValidationIssue.invoice_id == inv.id, ValidationIssue.resolved_at.is_(None))
        .order_by(ValidationIssue.id)))  # fmt: skip
    return invoice_out(inv, lines, issues)


@router.patch("/{invoice_id}", response_model=InvoiceOut)
async def correct(
    invoice_id: UUID, body: CorrectionIn, user: AuthUser, db: DbSession, settings: AppSettings
) -> InvoiceOut:
    """Correct fields (allow-listed paths, typed values); 409 if `version` is stale.

    The invoice is revalidated in the same transaction; the response has the new issues.
    """
    inv = await db.run_sync(
        corrections.apply, invoice_id, body.version, body.changes, user.id, settings
    )
    return await _out(db, inv)


async def _decide(
    invoice_id: UUID, body: DecisionIn, user: AuthUser, db: AsyncSession,
    decision: Literal["approved", "rejected"],
) -> InvoiceOut:  # fmt: skip
    inv = await db.run_sync(corrections.decide, invoice_id, body.version, decision, user.id)
    return await _out(db, inv)


@router.post("/{invoice_id}/approve", response_model=InvoiceOut)
async def approve(invoice_id: UUID, body: DecisionIn, user: AuthUser, db: DbSession) -> InvoiceOut:
    """Mark the invoice approved (its open issues count as reviewed)."""
    return await _decide(invoice_id, body, user, db, "approved")


@router.post("/{invoice_id}/reject", response_model=InvoiceOut)
async def reject(invoice_id: UUID, body: DecisionIn, user: AuthUser, db: DbSession) -> InvoiceOut:
    """Mark the invoice rejected."""
    return await _decide(invoice_id, body, user, db, "rejected")
