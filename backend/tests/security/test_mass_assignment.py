"""PATCH /invoices only accepts allow-listed field paths and known keys (422 otherwise)."""

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import API, LoggedIn
from tests.factories import create_document, create_invoice


@pytest.mark.parametrize(
    "body",
    [
        {"version": 1, "changes": [{"field_path": "review_status", "value": "approved"}]},
        {"version": 1, "changes": [{"field_path": "document_id", "value": "x"}]},
        {"version": 1, "changes": [{"field_path": "version", "value": "99"}]},
        {"version": 1, "changes": [{"field_path": "extraction", "value": "{}"}]},
        {"version": 1, "changes": [{"field_path": "line_items[0].invoice_id", "value": "x"}]},
        {"version": 1, "changes": [{"field_path": "total ", "value": "1"}]},
        {"version": 1, "changes": [{"field_path": "total", "value": "1", "extra": 1}]},
        {"version": 1, "changes": [], "review_status": "approved"},
        {"version": 1, "changes": []},
        {"changes": [{"field_path": "total", "value": "1"}]},
    ],
)
async def test_unknown_paths_and_keys_are_rejected(
    reviewer: LoggedIn, db: AsyncSession, body: dict[str, Any]
) -> None:
    doc = await create_document(db, status="needs_review")
    inv = await create_invoice(db, document_id=doc.id)
    r = await reviewer.client.patch(
        f"{API}/invoices/{inv.id}", json=body, headers={"X-CSRF-Token": reviewer.csrf}
    )
    assert r.status_code == 422, r.text
    assert (await reviewer.client.get(f"{API}/documents/{doc.id}/results")).json()["invoices"][0][
        "review_status"
    ] == "needs_review"
