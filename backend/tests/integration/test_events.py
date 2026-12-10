"""SSE progress streams: snapshot first, relayed events, terminal close, per-user stream cap."""

import asyncio
import json
import time
from typing import Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.progress import batch_channel, doc_channel
from tests.conftest import API, LoggedIn
from tests.factories import create_batch, create_document


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for block in body.split("\n\n"):
        lines = dict(
            line.split(": ", 1)
            for line in block.splitlines()
            if ": " in line and not line.startswith(":")
        )
        if "event" in lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


async def _wait_for_subscriber(redis: Redis, channel: str) -> None:
    for _ in range(200):
        counts = dict(await redis.pubsub_numsub(channel))
        if counts.get(channel, 0) > 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("stream never subscribed")


async def test_terminal_document_gets_snapshot_and_end(
    reviewer: LoggedIn, db: AsyncSession
) -> None:
    doc = await create_document(db, status="failed", error_code="CORRUPT_FILE")
    r = await reviewer.client.get(f"{API}/documents/{doc.id}/events")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    assert events[0] == (
        "snapshot",
        {
            "document_id": str(doc.id),
            "batch_id": str(doc.batch_id),
            "status": "failed",
            "stage": None,
            "pages_done": 0,
            "page_count": None,
            "error_code": "CORRUPT_FILE",
        },
    )
    assert events[-1][0] == "end"


async def test_progress_is_relayed_until_terminal(
    reviewer: LoggedIn, db: AsyncSession, redis: Redis
) -> None:
    doc = await create_document(db, status="processing", stage="ocr", page_count=2)
    request = asyncio.create_task(reviewer.client.get(f"{API}/documents/{doc.id}/events"))
    await _wait_for_subscriber(redis, doc_channel(doc.id))
    base = {
        "document_id": str(doc.id),
        "batch_id": str(doc.batch_id),
        "page_count": 2,
        "error_code": None,
    }
    for update in (
        {"status": "processing", "stage": "ocr", "pages_done": 1},
        {"status": "processing", "stage": "segmenting", "pages_done": 2},
        {"status": "needs_review", "stage": "segmenting", "pages_done": 2},
    ):
        await redis.publish(doc_channel(doc.id), json.dumps({**base, **update}))
    r = await asyncio.wait_for(request, timeout=10)
    kinds = [(name, data.get("status"), data.get("pages_done")) for name, data in _events(r.text)]
    assert kinds == [
        ("snapshot", "processing", 0),
        ("progress", "processing", 1),
        ("progress", "processing", 2),
        ("progress", "needs_review", 2),
        ("end", None, None),
    ]
    assert "INVOICE" not in r.text  # ids, counts and stage names only
    assert await redis.zcard(f"sse:{reviewer.user.id}") == 0  # slot released


async def test_batch_stream_ends_when_every_document_is_terminal(
    reviewer: LoggedIn, db: AsyncSession, redis: Redis
) -> None:
    batch = await create_batch(db)
    done = await create_document(db, batch_id=batch.id, status="completed")
    running = await create_document(db, batch_id=batch.id, status="processing")
    request = asyncio.create_task(reviewer.client.get(f"{API}/batches/{batch.id}/events"))
    await _wait_for_subscriber(redis, batch_channel(batch.id))
    await redis.publish(
        batch_channel(batch.id), json.dumps({"document_id": str(running.id), "status": "failed"})
    )
    r = await asyncio.wait_for(request, timeout=10)
    events = _events(r.text)
    assert {d["document_id"] for d in events[0][1]["documents"]} == {str(done.id), str(running.id)}
    assert events[1] == ("progress", {"document_id": str(running.id), "status": "failed"})
    assert events[-1][0] == "end"


async def test_stream_cap_and_auth(reviewer: LoggedIn, db: AsyncSession, redis: Redis) -> None:
    doc = await create_document(db, status="completed")
    key = f"sse:{reviewer.user.id}"
    await redis.zadd(key, {f"live-{i}": time.time() + 60 for i in range(5)})  # 5 open streams
    capped = await reviewer.client.get(f"{API}/documents/{doc.id}/events")
    assert capped.status_code == 429 and capped.json()["code"] == "RATE_LIMITED"
    assert await redis.zcard(key) == 5  # the refused stream took nothing
    missing = await reviewer.client.get(
        f"{API}/documents/00000000-0000-7000-8000-000000000001/events"
    )
    assert missing.status_code == 404


async def _open_then_disconnect(app: Any, path: str, cookie: str) -> int:
    """Open an SSE stream, wait for its first bytes, then disconnect like a closed browser tab."""
    gone = asyncio.Event()
    first_bytes = asyncio.Event()
    status = 0

    async def receive() -> dict[str, Any]:
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        if message["type"] == "http.response.body" and message.get("body"):
            first_bytes.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "headers": [(b"host", b"localhost"), (b"cookie", cookie.encode())],
        "client": ("127.0.0.1", 5001), "server": ("localhost", 443),
    }  # fmt: skip
    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(first_bytes.wait(), timeout=5)
    gone.set()
    await asyncio.wait_for(task, timeout=5)
    return status


async def test_disconnected_streams_release_their_slots(
    app: Any, reviewer: LoggedIn, db: AsyncSession, redis: Redis
) -> None:
    doc = await create_document(db, status="processing", stage="ocr")
    cookie = f"__Host-session={reviewer.client.cookies['__Host-session']}"
    for _ in range(6):  # one more than the cap: a leak would turn the 6th into a 429
        assert await _open_then_disconnect(app, f"{API}/documents/{doc.id}/events", cookie) == 200
    assert await redis.zcard(f"sse:{reviewer.user.id}") == 0


async def test_unreleased_slots_expire(reviewer: LoggedIn, db: AsyncSession, redis: Redis) -> None:
    doc = await create_document(db, status="completed")
    key = f"sse:{reviewer.user.id}"
    await redis.zadd(key, {f"dead-{i}": 1 for i in range(5)})  # leases that expired long ago
    r = await reviewer.client.get(f"{API}/documents/{doc.id}/events")
    assert r.status_code == 200
    assert await redis.zcard(key) == 0


async def test_long_streams_keep_counting_after_the_key_ttl(
    reviewer: LoggedIn, db: AsyncSession, redis: Redis
) -> None:
    """R2-17: heartbeats refresh the set's TTL, so five long-lived streams still block a sixth."""
    from app.api.routes.events import refresh_slot, slots_key

    doc = await create_document(db, status="processing", stage="ocr")
    key = slots_key(reviewer.user.id)
    await redis.zadd(key, {f"live-{i}": 9e12 for i in range(5)})
    await redis.delete(key)  # what the 120 s TTL did while the five streams were still open
    for i in range(5):
        await refresh_slot(redis, key, f"live-{i}")  # their next heartbeat
    assert await redis.zcard(key) == 5 and await redis.ttl(key) > 0
    r = await reviewer.client.get(f"{API}/documents/{doc.id}/events")
    assert r.status_code == 429
