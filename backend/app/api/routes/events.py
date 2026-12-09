"""Server-Sent Events for document and batch progress.

Each stream subscribes to Redis first, then sends the current snapshot from the DB (so it also
works as the resume after a reconnect), then relays progress events until the target reaches a
terminal state. Comment heartbeats every 15 s. At most 5 open streams per user.

Open streams are members of a per-user sorted set scored by an expiry time that each heartbeat
pushes forward. Release on close is shielded from cancellation (a client disconnect cancels the
response), and a stream that dies without releasing simply stops being refreshed and expires.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import anyio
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
SLOT_LEASE_S = 60  # a stream that stops heartbeating frees its slot after this long


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def slots_key(user_id: UUID) -> str:
    return f"sse:{user_id}"


async def _take_slot(redis: Redis, user_id: UUID) -> str:
    """Reserve one of the user's stream slots; returns the stream id (429 when all are taken)."""
    key, stream_id, now = slots_key(user_id), uuid.uuid4().hex, time.time()
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(key, "-inf", now)  # drop leases nobody refreshed
        pipe.zadd(key, {stream_id: now + SLOT_LEASE_S})
        pipe.zcard(key)
        pipe.expire(key, SLOT_LEASE_S * 2)
        _, _, count, _ = await pipe.execute()
    if int(count) > ratelimit.MAX_SSE_STREAMS_PER_USER:
        await redis.zrem(key, stream_id)
        raise AppError(ErrorCode.RATE_LIMITED, 429, "Too many open progress streams",
                       headers={"Retry-After": "5"})  # fmt: skip
    return stream_id


async def refresh_slot(redis: Redis, key: str, stream_id: str) -> None:
    """Heartbeat: extend this stream's lease and the set's TTL (re-adding it if the key expired)."""
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zadd(key, {stream_id: time.time() + SLOT_LEASE_S})
        pipe.expire(key, SLOT_LEASE_S * 2)
        await pipe.execute()


async def _release(redis: Redis, pubsub: PubSub | None, key: str, stream_id: str) -> None:
    # Shielded: on client disconnect the surrounding scope is already cancelled.
    with anyio.CancelScope(shield=True):
        try:
            if pubsub is not None:
                await pubsub.aclose()  # type: ignore[no-untyped-call]
        finally:
            await redis.zrem(key, stream_id)
    log.debug("sse.closed")


async def _stream(
    redis: Redis,
    pubsub: PubSub,
    slot: tuple[str, str],
    snapshot: dict[str, Any],
    statuses: dict[str, str],
) -> AsyncIterator[bytes]:
    key, stream_id = slot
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
                await refresh_slot(redis, key, stream_id)
                yield b": ping\n\n"
                last_beat = time.monotonic()
        yield _sse("end", {"terminal": True})
    finally:
        await _release(redis, pubsub, key, stream_id)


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
    key, stream_id = slots_key(user.id), await _take_slot(redis, user.id)
    pubsub = redis.pubsub()
    try:
        await pubsub.subscribe(doc_channel(document_id))  # before the snapshot: nothing missed
        doc = await db.get(Document, document_id, populate_existing=True)
        await db.commit()  # end the read transaction: no pooled connection held while streaming
        if doc is None:
            raise AppError(ErrorCode.NOT_FOUND, 404, "Document not found")
    except BaseException:
        await _release(redis, pubsub, key, stream_id)
        raise
    body = _stream(redis, pubsub, (key, stream_id), event_of(doc), {str(doc.id): doc.status})
    return _response(body)


@router.get("/batches/{batch_id}/events")
async def batch_events(
    batch_id: UUID, user: AuthUser, db: DbSession, redis: RedisClient
) -> StreamingResponse:
    """Progress of every document in a batch, until all are terminal."""
    if await db.get(Batch, batch_id) is None:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Batch not found")
    key, stream_id = slots_key(user.id), await _take_slot(redis, user.id)
    pubsub = redis.pubsub()
    try:
        await pubsub.subscribe(batch_channel(batch_id))
        docs = list(await db.scalars(select(Document).where(Document.batch_id == batch_id)))
        await db.commit()
    except BaseException:
        await _release(redis, pubsub, key, stream_id)
        raise
    snapshot = {"batch_id": str(batch_id), "documents": [event_of(d) for d in docs]}
    statuses = {str(d.id): d.status for d in docs}
    return _response(_stream(redis, pubsub, (key, stream_id), snapshot, statuses))
