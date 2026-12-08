"""Exactly-once stage moves, per-run page counting and throttled progress events."""

import json
from collections.abc import Callable

from redis import Redis
from sqlalchemy.orm import Session

from app.db.models import Document, Page
from app.services import progress, stage
from tests.conftest import StoredDoc


def test_advance_wins_once(stored_doc: Callable[..., StoredDoc], wsession: Session) -> None:
    doc = stored_doc("digital_invoice.pdf")
    assert stage.advance(wsession, doc.id, None, "parsing")
    assert not stage.advance(wsession, doc.id, None, "parsing")
    assert stage.advance(wsession, doc.id, "parsing", "ocr")
    assert not stage.advance(wsession, doc.id, "parsing", "ocr")


def test_pages_count_only_for_the_current_run(
    stored_doc: Callable[..., StoredDoc], wsession: Session
) -> None:
    doc = stored_doc("multi_invoice.pdf", page_count=2, run_no=2)
    wsession.add(Page(document_id=doc.id, page_no=1, source="text_layer", text="a", run_no=1))
    wsession.add(Page(document_id=doc.id, page_no=2, source="text_layer", text="b", run_no=2))
    wsession.commit()
    assert stage.pages_done(wsession, doc.id) == 1
    assert not stage.all_pages_done(wsession, doc.id)


def test_progress_updates_row_and_throttles_page_events(
    stored_doc: Callable[..., StoredDoc], wsession: Session
) -> None:
    doc = stored_doc("digital_invoice.pdf", page_count=3)
    redis = progress.get_sync_redis()
    url = progress.get_settings().redis_url.get_secret_value()
    sub = Redis.from_url(url, decode_responses=True).pubsub()
    sub.subscribe(progress.doc_channel(doc.id))
    sub.get_message(timeout=1)  # subscribe confirmation
    wsession.add(Page(document_id=doc.id, page_no=1, source="text_layer", text="a"))
    wsession.commit()
    progress.publish(wsession, redis, doc.id, recount_pages=True)
    progress.publish(wsession, redis, doc.id, recount_pages=True)  # within 500 ms: throttled
    progress.publish(wsession, redis, doc.id, status="processing", stage="ocr")  # always sent
    received = []
    while (msg := sub.get_message(ignore_subscribe_messages=True, timeout=0.5)) is not None:
        received.append(json.loads(msg["data"]))
    assert [(m["status"], m["stage"], m["pages_done"]) for m in received] == [
        ("queued", None, 1),
        ("processing", "ocr", 1),
    ]
    assert set(received[0]) == {
        "document_id",
        "batch_id",
        "status",
        "stage",
        "pages_done",
        "page_count",
        "error_code",
    }
    wsession.expire_all()
    assert wsession.get(Document, doc.id).pages_done == 1  # type: ignore[union-attr]
    sub.close()
