"""Responses: explicit allow-lists (no storage keys, paths, hashes, prompts or stack traces),
and every error is problem+json with a code and the request ID."""

import json
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import API, LoggedIn
from tests.factories import create_document, create_invoice, create_line_item

FORBIDDEN = ("storage_key", "image_key", "sha256", "objects/", "/data/files", "password",
             "Traceback", "system_instruction", "user_content")  # fmt: skip


def _clean(body: Any) -> None:
    text = json.dumps(body)
    for word in FORBIDDEN:
        assert word not in text, word


async def test_no_internals_in_any_read(reviewer: LoggedIn, db: AsyncSession) -> None:
    doc = await create_document(db, status="needs_review")
    inv = await create_invoice(db, document_id=doc.id)
    await create_line_item(db, invoice_id=inv.id)
    paths = ["/documents", f"/documents/{doc.id}", f"/documents/{doc.id}/results",
             f"/documents/{doc.id}/history", "/search?q=INV", "/stats", "/auth/me"]  # fmt: skip
    for path in paths:
        r = await reviewer.client.get(f"{API}{path}")
        assert r.status_code == 200, (path, r.text)
        _clean(r.json())


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/documents/00000000-0000-0000-0000-000000000000", 404),
        ("GET", "/documents/not-a-uuid", 422),
        ("GET", "/search?mode=everything", 422),
        ("GET", "/documents?cursor=forged", 400),
        ("POST", "/jobs/reprocess-failed", 403),
    ],
)
async def test_errors_are_problem_json(
    reviewer: LoggedIn, method: str, path: str, status: int
) -> None:
    r = await reviewer.client.request(
        method, f"{API}{path}", headers={"X-CSRF-Token": reviewer.csrf}
    )
    assert r.status_code == status
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["status"] == status and body["code"] and body["request_id"]
    _clean(body)
