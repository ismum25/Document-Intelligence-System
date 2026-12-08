"""Hostile uploads: disguised types, script carriers, zip bombs, macro workbooks, pixel bombs,
oversized PDFs and hostile filenames are rejected or contained."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.db.models import Document
from tests.conftest import API, FIXTURES, LoggedIn, StoredDoc

Sent = list[tuple[str, tuple[Any, ...]]]


async def _upload_one(user: LoggedIn, name: str, data: bytes) -> dict[str, Any]:
    r = await user.client.post(
        f"{API}/documents",
        files=[("files", (name, data, "application/pdf"))],
        headers={"X-CSRF-Token": user.csrf},
    )
    assert r.status_code == 202, r.text
    doc: dict[str, Any] = r.json()["documents"][0]
    return doc


@pytest.mark.parametrize(
    ("fixture", "upload_as", "code"),
    [
        ("renamed_exe.pdf", "invoice.pdf", "UNSUPPORTED_TYPE"),  # an EXE with a .pdf name
        ("script.svg", "invoice.png", "UNSUPPORTED_TYPE"),  # SVG with <script>
        ("polyglot.html", "invoice.pdf", "UNSUPPORTED_TYPE"),  # HTML polyglot
        ("zipbomb.xlsx", "ledger.xlsx", "ZIP_BOMB"),
        ("nested_zip.xlsx", "ledger.xlsx", "ZIP_BOMB"),
        ("macro.xlsm", "ledger.xlsx", "UNSUPPORTED_TYPE"),  # macro-enabled, renamed
    ],
)
async def test_disguised_or_dangerous_files_rejected_at_upload(
    reviewer: LoggedIn, sent_tasks: Sent, fixture: str, upload_as: str, code: str
) -> None:
    doc = await _upload_one(reviewer, upload_as, (FIXTURES / fixture).read_bytes())
    assert (doc["status"], doc["error_code"]) == ("failed", code)
    assert sent_tasks == []  # never reaches a parser


def test_pixel_bomb_and_oversized_pdf_fail_in_the_worker(
    stored_doc: Callable[..., StoredDoc], inline_tasks: Sent, wsession: Session, tmp_path: Path
) -> None:
    from app.workers import tasks

    bomb = stored_doc("bomb.png", kind="image", mime="image/png")
    doc = pymupdf.open()
    for _ in range(2001):
        doc.new_page(width=200, height=200)
    doc.save(tmp_path / "2001_pages.pdf")
    big = stored_doc(str(tmp_path / "2001_pages.pdf"))
    for item in (bomb, big):
        tasks.enqueue("ingest_document", str(item.id))
    wsession.expire_all()
    assert wsession.get(Document, bomb.id).error_code == "FILE_TOO_LARGE"  # type: ignore[union-attr]
    assert wsession.get(Document, big.id).error_code == "TOO_MANY_PAGES"  # type: ignore[union-attr]


async def test_hostile_filename_stored_safely(
    reviewer: LoggedIn, sent_tasks: Sent, db: AsyncSession
) -> None:
    name = '../../etc/passwd\r\nX-Evil: 1";.pdf'
    doc = await _upload_one(reviewer, name, (FIXTURES / "digital_invoice.pdf").read_bytes())
    row = (await db.scalars(select(Document).where(Document.id == doc["id"]))).one()
    assert "/" not in row.original_filename and "\r" not in row.original_filename
    assert row.storage_key is not None and row.storage_key.startswith(
        "objects/"
    )  # never from the name
    dl = await reviewer.client.get(f"{API}/documents/{doc['id']}/file")
    header = dl.headers["content-disposition"]
    assert header.startswith("attachment;")
    assert "\r" not in header and "\n" not in header and 'X-Evil: 1"' not in header
    assert "x-evil" not in {k.lower() for k in dl.headers}
