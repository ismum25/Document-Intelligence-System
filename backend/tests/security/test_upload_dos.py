"""R2-1 / R2-11: nothing of an upload body is read until auth, CSRF, limits and quotas pass."""

from typing import Any

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import SESSION_COOKIE
from tests.conftest import API, ORIGIN, LoggedIn
from tests.factories import create_batch, create_document

CHUNK = 64 * 1024
CHUNKS = 64  # a 4 MB body; the app should not pull a single chunk of it


async def _post_counting_reads(
    app: FastAPI, path: str, extra_headers: list[tuple[bytes, bytes]]
) -> tuple[int, int, bytes]:
    """POST a large multipart body straight to the ASGI app; returns (status, chunks read, body)."""
    reads = 0
    status = 0
    body = b""

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads > CHUNKS:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"x" * CHUNK, "more_body": reads < CHUNKS}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, body
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    headers = [
        (b"host", b"localhost"),
        (b"origin", ORIGIN.encode()),
        (b"content-type", b"multipart/form-data; boundary=xyz"),
        (b"content-length", str(CHUNK * CHUNKS).encode()),
        *extra_headers,
    ]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "headers": headers, "client": ("127.0.0.1", 5000),
        "server": ("localhost", 443),
    }  # fmt: skip
    await app(scope, receive, send)
    return status, reads, body


def _auth(user: LoggedIn, *, csrf: bool = True) -> list[tuple[bytes, bytes]]:
    headers = [(b"cookie", f"{SESSION_COOKIE}={user.client.cookies[SESSION_COOKIE]}".encode())]
    if csrf:
        headers.append((b"x-csrf-token", user.csrf.encode()))
    return headers


async def test_anonymous_upload_is_refused_without_reading_the_body(app: FastAPI) -> None:
    status, reads, _ = await _post_counting_reads(app, f"{API}/documents", [])
    assert status == 401
    assert reads == 0


async def test_missing_csrf_token_refused_without_reading_the_body(
    app: FastAPI, reviewer: LoggedIn
) -> None:
    status, reads, _ = await _post_counting_reads(
        app, f"{API}/documents", _auth(reviewer, csrf=False)
    )
    assert status == 403
    assert reads == 0


async def test_daily_volume_quota_checked_before_the_body(app: FastAPI, reviewer: LoggedIn) -> None:
    app.state.settings = app.state.settings.model_copy(update={"max_upload_mb_per_user_per_day": 1})
    status, reads, body = await _post_counting_reads(app, f"{API}/documents", _auth(reviewer))
    assert status == 429 and b"Daily upload volume" in body
    assert reads == 0


async def test_active_documents_quota(app: FastAPI, reviewer: LoggedIn, db: AsyncSession) -> None:
    app.state.settings = app.state.settings.model_copy(update={"max_active_documents_per_user": 2})
    batch = await create_batch(db, created_by=reviewer.user.id)
    for _ in range(2):
        await create_document(db, batch_id=batch.id, status="processing")
    status, reads, body = await _post_counting_reads(app, f"{API}/documents", _auth(reviewer))
    assert status == 429 and b"too many documents in progress" in body
    assert reads == 0


async def test_queue_full_checked_before_the_body(
    app: FastAPI, reviewer: LoggedIn, redis: Redis
) -> None:
    app.state.settings = app.state.settings.model_copy(update={"max_queue_depth": 1})
    await redis.rpush("cpu", "a", "b")
    status, reads, _ = await _post_counting_reads(app, f"{API}/documents", _auth(reviewer))
    assert status == 503
    assert reads == 0


async def test_reprocess_has_back_pressure_and_limits(
    app: FastAPI, reviewer: LoggedIn, db: AsyncSession, redis: Redis
) -> None:
    doc = await create_document(db, status="failed", error_code="CORRUPT_FILE")
    app.state.settings = app.state.settings.model_copy(update={"max_queue_depth": 1})
    await redis.rpush("cpu", "a", "b")
    r = await reviewer.client.post(
        f"{API}/documents/{doc.id}/reprocess", headers={"X-CSRF-Token": reviewer.csrf}
    )
    assert r.status_code == 503 and r.json()["code"] == "QUEUE_FULL"
    await redis.delete("cpu")
    for key in await redis.keys("rl:uploads:*"):
        await redis.set(key, 10_000)  # this minute's upload budget is spent
    r = await reviewer.client.post(
        f"{API}/documents/{doc.id}/reprocess", headers={"X-CSRF-Token": reviewer.csrf}
    )
    assert r.status_code == 429


async def test_daily_volume_quota_counts_chunked_bodies(
    app: FastAPI, reviewer: LoggedIn, sent_tasks: list[Any]
) -> None:
    """R2-18: without Content-Length the pre-check sees 0 bytes; the real size must still count."""
    app.state.settings = app.state.settings.model_copy(update={"max_upload_mb_per_user_per_day": 1})
    boundary = "quota-boundary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="big.csv"'
        "\r\nContent-Type: text/csv\r\n\r\n"
    ).encode()
    body = head + b"a,b\n" + b"1,2\n" * 300_000 + f"\r\n--{boundary}--\r\n".encode()

    async def chunked() -> Any:
        for i in range(0, len(body), CHUNK):
            yield body[i : i + CHUNK]

    r = await reviewer.client.post(
        f"{API}/documents",
        content=chunked(),
        headers={
            "X-CSRF-Token": reviewer.csrf,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    assert r.status_code == 429 and r.json()["detail"] == "Daily upload volume reached"
    assert sent_tasks == []
