"""Documents API: uploads, listing, detail, results, images, originals, history, reprocess."""

import io
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Document, Page, ProcessingEvent, ValidationIssue
from app.storage import LocalStorage
from tests.conftest import API, FIXTURES, LoggedIn
from tests.factories import create_document, create_invoice, create_line_item

DOCS = f"{API}/documents"
Sent = list[tuple[str, tuple[Any, ...]]]


def _files(*names: str) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("files", (n, (FIXTURES / n).read_bytes(), "application/octet-stream")) for n in names]


async def _upload(user: LoggedIn, files: Any, **headers: str) -> Any:
    return await user.client.post(DOCS, files=files, headers={"X-CSRF-Token": user.csrf, **headers})


async def test_upload_accepts_good_files_and_records_rejections(
    reviewer: LoggedIn, sent_tasks: Sent, db: AsyncSession
) -> None:
    names = [
        "digital_invoice.pdf",
        "invoice.png",
        "workbook.xlsx",
        "ledger_cp1252.csv",
        "renamed_exe.pdf",
        "script.svg",
        "macro.xlsm",
        "zipbomb.xlsx",
        "empty.csv",
    ]
    r = await _upload(reviewer, _files(*names))
    assert r.status_code == 202
    docs = r.json()["documents"]
    assert [d["original_filename"] for d in docs] == names
    by_name = {d["original_filename"]: d for d in docs}
    for good in names[:4]:
        assert (by_name[good]["status"], by_name[good]["error_code"]) == ("queued", None)
    expected = {
        "renamed_exe.pdf": "UNSUPPORTED_TYPE",
        "script.svg": "UNSUPPORTED_TYPE",
        "macro.xlsm": "UNSUPPORTED_TYPE",
        "zipbomb.xlsx": "ZIP_BOMB",
        "empty.csv": "EMPTY_DOCUMENT",
    }
    for bad, code in expected.items():
        assert (by_name[bad]["status"], by_name[bad]["error_code"]) == ("failed", code)
    queued_ids = {d["id"] for d in docs if d["status"] == "queued"}
    assert {a[0] for name, a in sent_tasks if name == "ingest_document"} == queued_ids
    batch_docs = await db.scalars(select(Document).where(Document.batch_id == r.json()["batch_id"]))
    stored = {d.original_filename: d for d in batch_docs}
    assert stored["digital_invoice.pdf"].detected_type == "pdf"
    assert stored["workbook.xlsx"].detected_type == "xlsx"
    assert stored["renamed_exe.pdf"].file_purged_at is not None  # rejected bytes aren't kept
    assert all("storage_key" not in d and "sha256" not in d for d in docs)


async def test_upload_needs_csrf_and_limits(reviewer: LoggedIn, app: FastAPI, redis: Redis) -> None:
    no_token = await reviewer.client.post(DOCS, files=_files("digital_invoice.pdf"))
    assert no_token.status_code == 403
    app.state.settings = app.state.settings.model_copy(update={"max_files_per_batch": 2})
    too_many = await _upload(reviewer, _files("invoice.png", "invoice.png", "invoice.png"))
    assert too_many.status_code == 400  # the multipart parser stops at max_files
    assert too_many.json()["code"] == "VALIDATION_FAILED"
    app.state.settings = app.state.settings.model_copy(update={"max_queue_depth": 1})
    await redis.rpush("cpu", "a", "b")
    busy = await _upload(reviewer, _files("invoice.png"))
    assert busy.status_code == 503 and busy.headers["retry-after"] == "30"
    assert busy.json()["code"] == "QUEUE_FULL"


async def test_too_large_file_is_recorded_without_storage(
    reviewer: LoggedIn, app: FastAPI, sent_tasks: Sent, db: AsyncSession
) -> None:
    app.state.settings = app.state.settings.model_copy(update={"max_upload_mb": 1})
    big = [("files", ("big.csv", b"a,b\n" * 400_000, "text/csv"))]
    r = await _upload(reviewer, big)
    (doc,) = r.json()["documents"]
    assert (doc["status"], doc["error_code"]) == ("failed", "FILE_TOO_LARGE")
    row = await db.get(Document, doc["id"])
    assert row is not None and row.storage_key is None and row.sha256 is None
    assert sent_tasks == []


async def test_idempotency_key_returns_the_same_batch(reviewer: LoggedIn, sent_tasks: Sent) -> None:
    first = await _upload(
        reviewer, _files("invoice.png"), **{"Idempotency-Key": "batch-0001-abcdef"}
    )
    again = await _upload(
        reviewer, _files("invoice.png"), **{"Idempotency-Key": "batch-0001-abcdef"}
    )
    assert first.status_code == again.status_code == 202
    assert first.json() == again.json()
    assert len(sent_tasks) == 1
    bad = await _upload(reviewer, _files("invoice.png"), **{"Idempotency-Key": "no spaces!"})
    assert bad.status_code == 422


async def test_duplicate_upload_links_to_the_first(reviewer: LoggedIn, sent_tasks: Sent) -> None:
    first = (await _upload(reviewer, _files("digital_invoice.pdf"))).json()["documents"][0]
    second = (await _upload(reviewer, _files("digital_invoice.pdf"))).json()["documents"][0]
    assert second["duplicate_of"] == first["id"]
    assert second["status"] == "queued"  # still processed and visible


async def test_list_detail_and_cursor(reviewer: LoggedIn, db: AsyncSession) -> None:
    docs = [await create_document(db, status="failed", error_code="CORRUPT_FILE") for _ in range(3)]
    page1 = (await reviewer.client.get(DOCS, params={"status": "failed", "limit": 2})).json()
    assert len(page1["items"]) == 2 and page1["next_cursor"]
    page2 = (
        await reviewer.client.get(
            DOCS, params={"status": "failed", "limit": 2, "cursor": page1["next_cursor"]}
        )
    ).json()
    seen = {d["id"] for d in page1["items"] + page2["items"]}
    assert {str(d.id) for d in docs} <= seen
    detail = (await reviewer.client.get(f"{DOCS}/{docs[0].id}")).json()
    assert detail["error_code"] == "CORRUPT_FILE" and "storage_key" not in detail
    tampered = await reviewer.client.get(DOCS, params={"cursor": page1["next_cursor"][:-2] + "AA"})
    assert tampered.status_code == 400
    assert (
        await reviewer.client.get(f"{DOCS}/00000000-0000-7000-8000-000000000000")
    ).status_code == 404


async def test_results_tape_is_server_computed(reviewer: LoggedIn, db: AsyncSession) -> None:
    doc = await create_document(db)
    invoice = await create_invoice(
        db,
        document_id=doc.id,
        subtotal=Decimal("100.10"),
        tax=Decimal("19.02"),
        total=Decimal("119.12"),
    )
    await create_line_item(db, invoice_id=invoice.id, position=0, amount=Decimal("0.10"))
    await create_line_item(db, invoice_id=invoice.id, position=1, amount=Decimal("100.00"))
    db.add(
        ValidationIssue(
            invoice_id=invoice.id,
            rule_code="TOTAL_MISMATCH",
            severity="error",
            message="Subtotal + tax = 119.12",
        )
    )
    await db.flush()
    body = (await reviewer.client.get(f"{DOCS}/{doc.id}/results")).json()
    (inv,) = body["invoices"]
    assert inv["tape"] == {
        "lines_total": "100.1000",
        "subtotal": "100.1000",
        "tax": "19.0200",
        "computed_total": "119.1200",
        "total": "119.1200",
        "lines_vs_subtotal": "0.0000",
        "lines_include_tax": False,
        "total_difference": "0.0000",
    }
    assert inv["line_items"][0]["amount"] == "0.1000"  # strings, never floats
    assert [i["rule_code"] for i in inv["issues"]] == ["TOTAL_MISMATCH"]


async def test_page_image_original_and_history(
    reviewer: LoggedIn, db: AsyncSession, storage: LocalStorage
) -> None:
    png = (FIXTURES / "invoice.png").read_bytes()
    image = storage.save_stream(io.BytesIO(png), 10**7)
    original = storage.save_stream(io.BytesIO(b"%PDF-1.7 original"), 10**7)
    doc = await create_document(
        db,
        original_filename='in"voice\r\n../x.pdf',
        storage_key=original.key,
        sha256=original.sha256,
    )
    db.add(Page(document_id=doc.id, page_no=1, source="ocr", text="x", image_key=image.key))
    db.add(ProcessingEvent(document_id=doc.id, event="stage_started"))
    await db.flush()

    img = await reviewer.client.get(f"{DOCS}/{doc.id}/pages/1/image")
    assert img.status_code == 200 and img.content == png
    assert img.headers["content-type"] == "image/png"
    assert img.headers["cache-control"] == "private, max-age=3600"
    assert (await reviewer.client.get(f"{DOCS}/{doc.id}/pages/2/image")).status_code == 404

    dl = await reviewer.client.get(f"{DOCS}/{doc.id}/file")
    assert dl.content == b"%PDF-1.7 original"
    disposition = dl.headers["content-disposition"]
    assert (
        disposition.startswith("attachment;") and "\r" not in disposition and "/" not in disposition
    )
    assert dl.headers["x-content-type-options"] == "nosniff"

    history = (await reviewer.client.get(f"{DOCS}/{doc.id}/history")).json()
    assert [e["event"] for e in history["events"]] == ["stage_started"]

    doc.file_purged_at = doc.created_at
    await db.flush()
    assert (await reviewer.client.get(f"{DOCS}/{doc.id}/file")).status_code == 404
    assert (await reviewer.client.get(f"{DOCS}/{doc.id}/pages/1/image")).status_code == 404


async def test_reprocess_rules(
    reviewer: LoggedIn, admin: LoggedIn, db: AsyncSession, sent_tasks: Sent
) -> None:
    async def post(user: LoggedIn, doc_id: Any, force: bool = False) -> Any:
        return await user.client.post(
            f"{DOCS}/{doc_id}/reprocess",
            params={"force": force},
            headers={"X-CSRF-Token": user.csrf},
        )

    failed = await create_document(db, status="failed", error_code="CORRUPT_FILE")
    r = await post(reviewer, failed.id)
    assert (
        r.status_code == 202 and r.json()["status"] == "queued" and r.json()["error_code"] is None
    )
    assert sent_tasks == [("ingest_document", (str(failed.id), 2))]  # (id, new run_no)
    assert (await post(reviewer, failed.id)).status_code == 409  # already queued

    reviewed = await create_document(db, status="needs_review")
    await create_invoice(db, document_id=reviewed.id, review_status="approved")
    assert (await post(reviewer, reviewed.id, force=True)).status_code == 403
    assert (await post(admin, reviewed.id)).status_code == 403
    forced = await post(admin, reviewed.id, force=True)
    assert forced.status_code == 202
    event = (
        await db.scalars(
            select(ProcessingEvent).where(
                ProcessingEvent.document_id == reviewed.id,
                ProcessingEvent.event == "reprocess_requested",
            )
        )
    ).one()
    assert event.user_id == admin.user.id and event.detail is not None
    assert event.detail["invoices"][0]["review_status"] == "approved"


@pytest.mark.parametrize("path", ["/file", "/pages/1/image", "/history", "/results", ""])
async def test_unknown_document_is_404(reviewer: LoggedIn, path: str) -> None:
    r = await reviewer.client.get(f"{DOCS}/00000000-0000-7000-8000-00000000abcd{path}")
    assert r.status_code == 404


async def test_bad_zip_in_a_batch_fails_alone_without_orphans(
    reviewer: LoggedIn, sent_tasks: Sent, db: AsyncSession, storage: LocalStorage
) -> None:
    """R2-5: an encrypted XLSX entry used to 500 the whole batch and orphan earlier objects."""
    from tests.unit.test_resource_limits import _set_encrypted_flag

    enc = storage.root / "tmp" / "enc-src.xlsx"
    enc.write_bytes((FIXTURES / "workbook.xlsx").read_bytes() + b"")
    _set_encrypted_flag(enc, "xl/workbook.xml")
    good_csv = f"Invoice;Total\nINV-{id(enc)};1,00\n".encode()
    r = await _upload(
        reviewer,
        [
            ("files", ("good.csv", good_csv, "text/csv")),
            ("files", ("enc.xlsx", enc.read_bytes(), "x")),
        ],
    )
    enc.unlink()
    assert r.status_code == 202
    good, bad = r.json()["documents"]
    assert (good["status"], bad["status"], bad["error_code"]) == (
        "queued",
        "failed",
        "CORRUPT_FILE",
    )
    good_row = await db.get(Document, good["id"])
    bad_row = await db.get(Document, bad["id"])
    assert (
        good_row is not None
        and good_row.storage_key
        and storage.path(good_row.storage_key).exists()
    )
    assert bad_row is not None and bad_row.file_purged_at is not None
    assert bad_row.storage_key and not storage.path(bad_row.storage_key).exists()


async def test_missing_stored_object_is_404_not_500(
    reviewer: LoggedIn, db: AsyncSession, storage: LocalStorage
) -> None:
    """R2-14."""
    obj = storage.save_stream(io.BytesIO(b"%PDF-1.7 soon gone"), 10**6)
    doc = await create_document(db, storage_key=obj.key, sha256=obj.sha256)
    db.add(Page(document_id=doc.id, page_no=1, source="ocr", text="x", image_key=obj.key))
    await db.flush()
    storage.delete(obj.key)
    assert (await reviewer.client.get(f"{DOCS}/{doc.id}/file")).status_code == 404
    assert (await reviewer.client.get(f"{DOCS}/{doc.id}/pages/1/image")).status_code == 404


async def test_scanner_outage_fails_files_not_the_batch(
    app: FastAPI, reviewer: LoggedIn, sent_tasks: Sent
) -> None:
    """R2-20: clamd down -> each file is recorded failed with a retry hint; the batch is 202."""
    app.state.settings = app.state.settings.model_copy(update={"clamav_address": "127.0.0.1:1"})
    r = await _upload(
        reviewer, _files("digital_invoice.pdf", "invoice.png"), **{"Idempotency-Key": "scan-out-1"}
    )
    assert r.status_code == 202
    docs = r.json()["documents"]
    assert [(d["status"], d["error_code"]) for d in docs] == [("failed", "QUEUE_FULL")] * 2
    assert "again" in docs[0]["error_detail"]
    assert sent_tasks == []


async def test_partial_batch_is_replayed_not_duplicated(
    reviewer: LoggedIn, sent_tasks: Sent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-20: file 1 commits, file 2 crashes; a retry with the same key must not redo file 1."""
    from app.services import uploads

    real = uploads._check_file
    calls = 0

    async def flaky(*args: Any) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("database went away")
        return await real(*args)

    monkeypatch.setattr(uploads, "_check_file", flaky)
    files = _files("digital_invoice.pdf", "invoice.png")
    first = await _upload(reviewer, files, **{"Idempotency-Key": "partial-batch-1"})
    assert first.status_code == 500
    retry = await _upload(reviewer, files, **{"Idempotency-Key": "partial-batch-1"})
    assert retry.status_code == 202
    assert [d["original_filename"] for d in retry.json()["documents"]] == ["digital_invoice.pdf"]
    assert len(sent_tasks) == 1
