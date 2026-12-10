"""Retention purge (R1-15): content-addressed objects shared by duplicates are never lost."""

import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from app import cli
from app.core.security import utcnow
from app.db.models import Document, Page, ProcessingEvent
from app.services.retention import purge_document_files, purge_older_than
from app.storage import LocalStorage
from tests.conftest import FIXTURES, StoredDoc


def _age(session: Session, doc_id: Any, days: int) -> None:
    session.execute(
        update(Document)
        .where(Document.id == doc_id)
        .values(created_at=utcnow() - timedelta(days=days), status="needs_review")
    )
    session.commit()


def _with_page_image(session: Session, doc_id: Any, key: str) -> None:
    session.add(Page(document_id=doc_id, page_no=1, source="ocr", text="x", image_key=key))
    session.commit()


def test_purge_keeps_objects_still_used_by_a_newer_duplicate(
    stored_doc: Callable[..., StoredDoc], wsession: Session, storage: LocalStorage, tmp_path: Path
) -> None:
    unique = tmp_path / "unique.pdf"  # bytes no other test stores
    unique.write_bytes((FIXTURES / "digital_invoice.pdf").read_bytes() + f"\n%{uuid4()}".encode())
    old = stored_doc(str(unique))
    new = stored_doc(str(unique))  # same bytes -> same content-addressed key
    assert old.storage_key == new.storage_key
    shared_image = storage.save_stream(io.BytesIO(f"png {uuid4()}".encode()), 10**7).key
    _with_page_image(wsession, old.id, shared_image)
    _with_page_image(wsession, new.id, shared_image)
    _age(wsession, old.id, 120)
    _age(wsession, new.id, 1)

    assert purge_older_than(wsession, storage, 90) >= 1
    wsession.expire_all()
    assert wsession.get(Document, old.id).file_purged_at is not None  # type: ignore[union-attr]
    assert storage.path(old.storage_key).exists()  # the newer duplicate still needs it
    assert wsession.scalar(select(Page.image_key).where(Page.document_id == old.id)) is None
    event = wsession.scalars(
        select(ProcessingEvent).where(
            ProcessingEvent.document_id == old.id, ProcessingEvent.event == "file_purged"
        )
    ).one()
    assert event.detail == {"objects_deleted": 0, "objects_shared": 2}
    assert storage.path(shared_image).exists()

    deleted, shared = purge_document_files(wsession, storage, new.id)
    assert (deleted, shared) == (2, 0)
    assert not storage.path(new.storage_key).exists() and not storage.path(shared_image).exists()
    assert purge_document_files(wsession, storage, new.id) == (0, 0)  # idempotent


def test_purge_skips_documents_in_flight(
    stored_doc: Callable[..., StoredDoc], wsession: Session, storage: LocalStorage
) -> None:
    doc = stored_doc("invoice.png", kind="image", mime="image/png")
    wsession.execute(
        update(Document)
        .where(Document.id == doc.id)
        .values(created_at=utcnow() - timedelta(days=400), status="processing")
    )
    wsession.commit()
    purge_older_than(wsession, storage, 90)
    wsession.expire_all()
    assert wsession.get(Document, doc.id).file_purged_at is None  # type: ignore[union-attr]
    assert storage.path(doc.storage_key).exists()


def test_cli_purge_and_reprocess(
    stored_doc: Callable[..., StoredDoc], wsession: Session, monkeypatch: Any
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(cli, "enqueue", lambda name, *args: sent.append((name, args)))
    doc = stored_doc("ledger.xls", kind="xls", mime="application/vnd.ms-excel")
    wsession.execute(
        update(Document)
        .where(Document.id == doc.id)
        .values(status="failed", error_code="CORRUPT_FILE")
    )
    wsession.commit()
    result = CliRunner().invoke(cli.cli, ["reprocess", "--status", "failed"])
    assert result.exit_code == 0, result.output
    assert ("ingest_document", (str(doc.id), 2)) in sent  # (id, new run_no)
    wsession.expire_all()
    assert wsession.get(Document, doc.id).status == "queued"  # type: ignore[union-attr]

    _age(wsession, doc.id, 30)
    result = CliRunner().invoke(cli.cli, ["purge-originals", "--older-than", "7d"])
    assert result.exit_code == 0 and "Purged files of" in result.output
    wsession.expire_all()
    assert wsession.get(Document, doc.id).file_purged_at is not None  # type: ignore[union-attr]
    bad = CliRunner().invoke(cli.cli, ["purge-originals", "--older-than", "soon"])
    assert bad.exit_code != 0


def test_cli_recovers_only_stale_stuck_documents(
    stored_doc: Callable[..., StoredDoc], wsession: Session, monkeypatch: Any
) -> None:
    """R2-7/R2-8: `reprocess --status queued|processing` leaves fresh backlog alone."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(cli, "enqueue", lambda name, *args: sent.append((name, args)))
    fresh = stored_doc("ledger.xls", kind="xls", mime="application/vnd.ms-excel")
    stuck = stored_doc("ledger.xls", kind="xls", mime="application/vnd.ms-excel")
    wsession.execute(
        update(Document)
        .where(Document.id.in_([fresh.id, stuck.id]))
        .values(status="processing", stage="ocr")
    )
    wsession.commit()
    wsession.execute(
        text("update documents set updated_at = now() - interval '2 hours' where id = :i"),
        {"i": stuck.id},
    )  # an explicit updated_at is kept by the trigger
    wsession.commit()
    result = CliRunner().invoke(
        cli.cli, ["reprocess", "--status", "processing", "--stale-minutes", "30"]
    )
    assert result.exit_code == 0, result.output
    assert [args for _, args in sent] == [(str(stuck.id), 2)]
    wsession.expire_all()
    assert wsession.get(Document, fresh.id).status == "processing"  # type: ignore[union-attr]
