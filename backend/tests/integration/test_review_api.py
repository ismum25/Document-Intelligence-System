"""Review API: corrections (versioned, typed, allow-listed), approve/reject, search, jobs, stats."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Correction, Invoice, ProcessingEvent, SearchChunk, ValidationIssue
from tests.conftest import API, LoggedIn
from tests.factories import create_document, create_invoice, create_line_item

Sent = list[tuple[str, tuple[Any, ...]]]


async def _invoice(db: AsyncSession, **kw: Any) -> Invoice:
    doc = await create_document(db, status="needs_review", stage="indexing")
    extraction = {"total": {"value": "119.00", "confidence": "high"}, "_meta": {
        "grounding": [{"field": "total", "reason": "amount_mismatch"}]}}  # fmt: skip
    inv = await create_invoice(db, document_id=doc.id, extraction=extraction, provider="fake",
                               invoice_date=None, **kw)  # fmt: skip
    await create_line_item(db, invoice_id=inv.id)
    return inv


def _patch(user: LoggedIn, inv: Invoice, changes: list[dict[str, Any]], version: int = 1) -> Any:
    body = {"version": version, "changes": changes}
    return user.client.patch(
        f"{API}/invoices/{inv.id}", json=body, headers={"X-CSRF-Token": user.csrf}
    )


async def test_correction_is_audited_and_revalidated(reviewer: LoggedIn, db: AsyncSession) -> None:
    inv = await _invoice(db, total=Decimal("130.00"))
    r = await _patch(reviewer, inv, [
        {"field_path": "total", "value": "119.00"},
        {"field_path": "invoice_date", "value": "2026-03-14"},
        {"field_path": "line_items[0].description", "value": "Widget, blue"},
        {"field_path": "line_items[1].amount", "value": "0.00"},  # appends a line
    ])  # fmt: skip
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["version"] == 2 and body["total"] == "119.0000"
    assert body["tape"]["total_difference"] == "0.0000"  # 100 + 19 = 119
    assert [li["description"] for li in body["line_items"]] == ["Widget, blue", None]
    assert "TOTAL_MISMATCH" not in {i["rule_code"] for i in body["issues"]}
    assert "UNGROUNDED_FIELD" not in {i["rule_code"] for i in body["issues"]}  # human-verified
    rows = list(await db.scalars(select(Correction).where(Correction.invoice_id == inv.id)))
    assert {(c.field_path, c.old_value, c.new_value) for c in rows} >= {
        ("total", "130.0000", "119.0000"), ("invoice_date", None, "2026-03-14"),
    }  # fmt: skip
    assert all(c.corrected_by == reviewer.user.id for c in rows)
    event = await db.scalar(select(ProcessingEvent).where(ProcessingEvent.event == "corrected"))
    assert event is not None and event.user_id == reviewer.user.id


async def test_stale_version_is_a_conflict(reviewer: LoggedIn, db: AsyncSession) -> None:
    inv = await _invoice(db)
    assert (await _patch(reviewer, inv, [{"field_path": "tax", "value": "19"}])).status_code == 200
    r = await _patch(reviewer, inv, [{"field_path": "tax", "value": "20"}], version=1)
    assert r.status_code == 409 and r.json()["code"] == "VERSION_CONFLICT"
    assert "Reload" in r.json()["detail"]


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"field_path": "total", "value": "1,190.00"}, "plain decimal"),
        ({"field_path": "total", "value": "1e5"}, "plain decimal"),
        ({"field_path": "invoice_date", "value": "14/03/2026"}, "2026-03-14"),
        ({"field_path": "currency", "value": "EURO"}, "ISO 4217"),
        ({"field_path": "line_items[7].amount", "value": "1"}, "no such line item"),
        ({"field_path": "supplier_name", "value": "Acme\x00 GmbH"}, "control characters"),
    ],
)
async def test_values_are_validated_per_type(
    reviewer: LoggedIn, db: AsyncSession, change: dict[str, Any], fragment: str
) -> None:
    inv = await _invoice(db)
    r = await _patch(reviewer, inv, [change])
    assert r.status_code == 422 and fragment in r.json()["detail"]


async def test_approve_resolves_issues_and_finishes_the_document(
    reviewer: LoggedIn, db: AsyncSession
) -> None:
    inv = await _invoice(db)
    db.add(ValidationIssue(invoice_id=inv.id, rule_code="TOTAL_MISMATCH", severity="error",
                           message="x"))  # fmt: skip
    await db.flush()
    url = f"{API}/invoices/{inv.id}/approve"
    stale = await reviewer.client.post(
        url, json={"version": 9}, headers={"X-CSRF-Token": reviewer.csrf}
    )
    assert stale.status_code == 409
    r = await reviewer.client.post(
        url, json={"version": 1}, headers={"X-CSRF-Token": reviewer.csrf}
    )
    assert r.status_code == 200 and r.json()["review_status"] == "approved"
    assert r.json()["issues"] == []  # resolved, kept for the audit
    doc = await reviewer.client.get(f"{API}/documents/{inv.document_id}")
    assert doc.json()["status"] == "completed"
    r = await reviewer.client.post(f"{API}/invoices/{inv.id}/reject", json={"version": 2},
                                   headers={"X-CSRF-Token": reviewer.csrf})  # fmt: skip
    assert r.json()["review_status"] == "rejected"


async def _chunk(db: AsyncSession, inv: Invoice, content: str, axis: int) -> None:
    vector = [0.0] * 384
    vector[axis] = 1.0
    db.add(SearchChunk(document_id=inv.document_id, invoice_id=inv.id, page_no=1,
                       content=content, embedding=vector))  # fmt: skip
    await db.flush()


async def test_keyword_search_markers_filters_and_cursor(
    reviewer: LoggedIn, db: AsyncSession
) -> None:
    tag = uuid4().hex[:8]
    first = await _invoice(db, invoice_number=f"S-{tag}-1", total=Decimal("500.00"))
    second = await _invoice(db, invoice_number=f"S-{tag}-2", total=Decimal("90.00"))
    await _chunk(db, first, f"Invoice S-{tag}-1 from Zebra Tools, items: zebra{tag} clamps", 1)
    await _chunk(db, second, f"Invoice S-{tag}-2 from Zebra Tools, items: zebra{tag} bolts", 2)
    url = f"{API}/search"
    r = await reviewer.client.get(url, params={"q": f"zebra{tag}", "mode": "keyword", "limit": 1})
    assert r.status_code == 200, r.text
    page1 = r.json()
    assert len(page1["items"]) == 1 and page1["next_cursor"]
    assert f"\x02zebra{tag}\x03" in page1["items"][0]["snippet"]  # markers, never HTML
    r = await reviewer.client.get(url, params={"q": f"zebra{tag}", "mode": "keyword", "limit": 1,
                                               "cursor": page1["next_cursor"]})  # fmt: skip
    page2 = r.json()
    assert len(page2["items"]) == 1
    assert page2["items"][0]["invoice_id"] != page1["items"][0]["invoice_id"]
    r = await reviewer.client.get(url, params={"q": f"zebra{tag}", "mode": "keyword",
                                               "amount_min": "100"})  # fmt: skip
    assert [i["invoice_number"] for i in r.json()["items"]] == [f"S-{tag}-1"]
    r = await reviewer.client.get(url, params={"q": f"zebra{tag}", "cursor": "forged"})
    assert r.status_code == 400


@pytest.mark.parametrize(
    "junk",
    ["'); drop table invoices; --", "a & | ! :* <-> (((", "\\x00", "%_%", "\u0002\u0003", "😀" * 5],
)
async def test_search_handles_hostile_input(reviewer: LoggedIn, junk: str) -> None:
    for mode in ("keyword", "hybrid"):
        r = await reviewer.client.get(f"{API}/search", params={"q": junk, "mode": mode,
                                                               "supplier": junk})  # fmt: skip
        assert r.status_code == 200, r.text


async def test_filter_only_search_lists_invoices(reviewer: LoggedIn, db: AsyncSession) -> None:
    inv = await _invoice(db, currency="CHF", total=Decimal("77.77"))
    params = {"currency": "CHF", "amount_min": "77", "amount_max": "78"}
    r = await reviewer.client.get(f"{API}/search", params=params)
    assert r.status_code == 200, r.text
    assert str(inv.id) in {i["invoice_id"] for i in r.json()["items"]}


async def test_jobs_are_admin_only(
    reviewer: LoggedIn, admin: LoggedIn, db: AsyncSession, sent_tasks: Sent
) -> None:
    doc = await create_document(db, status="failed", error_code="CORRUPT_FILE")
    url = f"{API}/jobs/reprocess-failed"
    r = await reviewer.client.post(url, json={}, headers={"X-CSRF-Token": reviewer.csrf})
    assert r.status_code == 403
    r = await admin.client.post(url, json={"error_code": "CORRUPT_FILE"},
                                headers={"X-CSRF-Token": admin.csrf})  # fmt: skip
    assert r.status_code == 200 and r.json()["queued"] >= 1
    assert ("ingest_document", (str(doc.id), 2)) in sent_tasks


async def test_stats(reviewer: LoggedIn, db: AsyncSession) -> None:
    await _invoice(db)
    r = await reviewer.client.get(f"{API}/stats")
    assert r.status_code == 200
    body = r.json()
    assert body["review_backlog"] >= 1
    assert {c["key"] for c in body["documents_by_status"]} >= {"needs_review"}
