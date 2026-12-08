"""Server-Sent Events for document and batch progress.

Each stream subscribes to Redis first, then sends the current snapshot from the DB (so it also
works as the resume after a reconnect), then relays progress events until the target reaches a
terminal state. Comment heartbeats every 15 s. At most 5 open streams per user.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from sqlalchemy import select

from app.api import API_PREFIX
from app.api.deps import AuthUser, DbSession, RedisClient
from app.core import ratelimit
from app.core.errors import AppError, ErrorCode
from app.db.models import Batch, Document
from app.services.progress import TERMINAL, batch_channel, doc_channel, event_of

log = structlog.get_logger(__name__)
router = APIRouter(prefix=API_PREFIX, tags=["events"])

HEARTBEAT_S = 15.0
POLL_S = 1.0
STREAM_SLOT_TTL_S = 3600


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


async def _take_slot(redis: Redis, user_id: UUID) -> str:
    key = f"sse:{user_id}"
    if int(await redis.incr(key)) > ratelimit.MAX_SSE_STREAMS_PER_USER:
        await redis.decr(key)
        raise AppError(ErrorCode.RATE_LIMITED, 429, "Too many open progress streams",
                       headers={"Retry-After": "5"})  # fmt: skip
    await redis.expire(key, STREAM_SLOT_TTL_S)
    return key


async def _stream(
    redis: Redis,
    pubsub: PubSub,
    slot: str,
    snapshot: dict[str, Any],
    statuses: dict[str, str],
) -> AsyncIterator[bytes]:
    try:
        yield b"retry: 3000\n\n"
        yield _sse("snapshot", snapshot)
        last_beat = time.monotonic()
        while not all(s in TERMINAL for s in statuses.values()):
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=POLL_S)
            if message and message.get("type") == "message":
                event = json.loads(message["data"])
                if event.get("document_id") in statuses:
                    statuses[event["document_id"]] = event.get("status") or ""
                    yield _sse("progress", event)
            if time.monotonic() - last_beat >= HEARTBEAT_S:
                yield b": ping\n\n"
                last_beat = time.monotonic()
        yield _sse("end", {"terminal": True})
    finally:
        await pubsub.aclose()  # type: ignore[no-untyped-call]
        await redis.decr(slot)
        log.debug("sse.closed")


def _response(body: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(
        body,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/documents/{document_id}/events")
async def document_events(
    document_id: UUID, user: AuthUser, db: DbSession, redis: RedisClient
) -> StreamingResponse:
    """Progress of one document: snapshot, then events until it completes or fails."""
    if await db.get(Document, document_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Document not found")
    slot = await _take_slot(redis, user.id)
    pubsub = redis.pubsub()
    await pubsub.subscribe(doc_channel(document_id))  # before the snapshot: nothing is missed
    doc = await db.get(Document, document_id, populate_existing=True)
    await db.commit()  # end the read transaction: no pooled connection held while streaming
    assert doc is not None  # noqa: S101 (checked above; rows are never deleted by the app)
    snapshot = event_of(doc)
    return _response(_stream(redis, pubsub, slot, snapshot, {str(doc.id): doc.status}))


@router.get("/batches/{batch_id}/events")
async def batch_events(
    batch_id: UUID, user: AuthUser, db: DbSession, redis: RedisClient
) -> StreamingResponse:
    """Progress of every document in a batch, until all are terminal."""
    if await db.get(Batch, batch_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Batch not found")
    slot = await _take_slot(redis, user.id)
    pubsub = redis.pubsub()
    await pubsub.subscribe(batch_channel(batch_id))
    docs = list(await db.scalars(select(Document).where(Document.batch_id == batch_id)))
    await db.commit()
    snapshot = {"batch_id": str(batch_id), "documents": [event_of(d) for d in docs]}
    statuses = {str(d.id): d.status for d in docs}
    return _response(_stream(redis, pubsub, slot, snapshot, statuses))
