from fastapi import FastAPI
from httpx import AsyncClient
from redis.asyncio import Redis

from tests.conftest import API


async def test_health_and_ready(client: AsyncClient) -> None:
    health = await client.get(f"{API}/health")
    assert (health.status_code, health.json()) == (200, {"status": "ok"})
    ready = await client.get(f"{API}/ready")
    assert (ready.status_code, ready.json()) == (200, {"status": "ok"})


async def test_ready_fails_closed_without_details(app: FastAPI, client: AsyncClient) -> None:
    app.state.redis = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    try:
        r = await client.get(f"{API}/ready")
    finally:
        await app.state.redis.aclose()
    assert r.status_code == 503
    assert r.json() == {"status": "fail"}
