"""App wiring without databases: problem+json errors, request IDs, host and Origin guards."""

from collections.abc import AsyncIterator, Callable

import fakeredis
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.db.session import get_async_session
from app.main import create_app
from app.schemas.auth import LoginRequest

ORIGIN = "https://localhost"


@pytest.fixture
def bare_app(make_settings: Callable[..., Settings]) -> FastAPI:
    app = create_app(make_settings())
    # No Postgres here: requests in this file never reach a query.
    app.dependency_overrides[get_async_session] = lambda: None
    app.state.redis = fakeredis.FakeAsyncRedis()

    @app.get("/api/v1/_boom")
    async def boom() -> None:
        raise RuntimeError("db password=hunter2 at /srv/secret/path")

    @app.get("/api/v1/_gone")
    async def gone() -> None:
        raise AppError(ErrorCode.NOT_FOUND, 404, "Document not found")

    return app


@pytest.fixture
async def http(bare_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=bare_app), base_url=ORIGIN) as c:
        yield c


def _is_problem(response_headers: dict[str, str]) -> bool:
    return response_headers["content-type"].startswith("application/problem+json")


async def test_unhandled_error_is_generic_500_with_request_id(http: AsyncClient) -> None:
    r = await http.get("/api/v1/_boom")
    assert r.status_code == 500
    assert _is_problem(dict(r.headers))
    body = r.json()
    assert body["code"] == "INTERNAL_ERROR"
    assert body["request_id"] == r.headers["x-request-id"]
    assert "hunter2" not in r.text and "/srv/secret" not in r.text and "Traceback" not in r.text


async def test_app_error_problem_shape(http: AsyncClient) -> None:
    r = await http.get("/api/v1/_gone")
    assert r.status_code == 404
    body = r.json()
    assert set(body) >= {"type", "title", "status", "code", "detail", "request_id"}
    assert (body["code"], body["detail"], body["status"]) == (
        "NOT_FOUND",
        "Document not found",
        404,
    )


async def test_unknown_route_is_problem_json(http: AsyncClient) -> None:
    r = await http.get("/api/v1/nope")
    assert r.status_code == 404
    assert _is_problem(dict(r.headers))
    assert r.json()["code"] == "NOT_FOUND"


async def test_validation_error_never_echoes_input(http: AsyncClient) -> None:
    r = await http.post(
        "/api/v1/auth/login",
        json={"email": "a@b.c", "password": "hunter2-super-secret", "role": "admin"},
        headers={"Origin": ORIGIN},
    )
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert "hunter2-super-secret" not in r.text
    assert any(err["loc"][-1] == "role" for err in body["errors"])


async def test_oversized_password_rejected_before_hashing(http: AsyncClient) -> None:
    r = await http.post(
        "/api/v1/auth/login",
        json={"email": "a@b.c", "password": "p" * 257},
        headers={"Origin": ORIGIN},
    )
    assert r.status_code == 422


async def test_unknown_host_rejected(http: AsyncClient) -> None:
    r = await http.get("/api/v1/health", headers={"Host": "evil.example"})
    assert r.status_code == 400


async def test_unsafe_method_without_origin_blocked(http: AsyncClient) -> None:
    r = await http.post("/api/v1/auth/login", json={"email": "a@b.c", "password": "x"})
    assert r.status_code == 403
    assert r.json()["code"] == "FORBIDDEN"


async def test_health_and_request_id(http: AsyncClient) -> None:
    r = await http.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert len(r.headers["x-request-id"]) == 32


async def test_docs_only_outside_production(make_settings: Callable[..., Settings]) -> None:
    prod = create_app(
        make_settings(
            env="production",
            session_secret="Zx9kQm2Lr7Vt4Np8Hs1Jd6Wc3Fb5Gy0Ae2Ku7Ro9Ti4M",
            database_url="postgresql://docintel_app:Rk4vQ9sLm2Xp7Tn@postgres/docintel",
            redis_url="redis://docintel:Pq8wE3rT6yU1iO5@redis:6379/0",
        )
    )
    assert prod.openapi_url is None and prod.docs_url is None
    async with AsyncClient(transport=ASGITransport(app=prod), base_url=ORIGIN) as c:
        assert (await c.get("/api/v1/openapi.json")).status_code == 404
        assert (await c.get("/api/v1/docs")).status_code == 404
    dev = create_app(make_settings(env="development"))
    assert dev.openapi_url == "/api/v1/openapi.json"


@pytest.mark.parametrize(
    "email",
    [
        "admin\u0000@example.com",  # NUL: Postgres text can't hold it
        "admin\n@example.com",
        "\u0130" * 200 + "@example.io",  # 211 chars, 411 once lower-cased (İ -> i̇)
    ],
)
async def test_bad_login_email_is_422_not_500(http: AsyncClient, email: str) -> None:
    r = await http.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "irrelevant-pw"},
        headers={"Origin": ORIGIN},
    )
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_FAILED"


async def test_lone_surrogate_is_422(http: AsyncClient) -> None:
    r = await http.post(
        "/api/v1/auth/login",
        content=b'{"email": "a\\ud800@example.com", "password": "x"}',
        headers={"Origin": ORIGIN, "Content-Type": "application/json"},
    )
    assert r.status_code == 422


def test_login_email_normalised() -> None:
    assert LoginRequest(email="  Mixed.Case@EXAMPLE.com ", password="x").email == (
        "mixed.case@example.com"
    )


async def test_api_responses_are_not_cached(http: AsyncClient) -> None:
    r = await http.get("/api/v1/health")
    assert r.headers["cache-control"] == "no-store"
