"""No API keys, passwords, cookies, tokens or document text may reach the logs."""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import structlog
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes import auth as auth_routes
from app.core.config import Settings
from app.core.logging import REDACTED, configure_logging
from app.db.session import make_sync_engine
from tests.conftest import API, ORIGIN
from tests.factories import DEFAULT_PASSWORD, create_document, create_user

FAKE_GEMINI_KEY = "AIzaSyD-fake-key-0123456789abcdefghijklmno"
FAKE_OPENROUTER_KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"
DOCUMENT_SNIPPET = "ACME GmbH Invoice 2026-118 Total due 1.234,56 EUR IBAN DE89370400440532013000"


def _configure(make_settings: Callable[..., Settings], tmp_path: Path, fmt: str) -> Path:
    log_file = tmp_path / "docintel.log"
    configure_logging(make_settings(log_format=fmt, log_file=log_file))
    return log_file


def _read(log_file: Path) -> str:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return log_file.read_text()


@pytest.mark.parametrize("fmt", ["json", "console"])
def test_secrets_and_document_text_never_logged(
    make_settings: Callable[..., Settings], tmp_path: Path, fmt: str
) -> None:
    log_file = _configure(make_settings, tmp_path, fmt)
    log = structlog.get_logger("app.ai.providers.gemini")
    log.info(
        "provider.call",
        api_key=FAKE_GEMINI_KEY,
        gemini_api_key=FAKE_GEMINI_KEY,
        authorization=f"Bearer {FAKE_OPENROUTER_KEY}",
        cookie="__Host-session=abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
        password="hunter2-hunter2",
        prompt=f"Extract the invoice: {DOCUMENT_SNIPPET}",
        text=DOCUMENT_SNIPPET,
        document_text=DOCUMENT_SNIPPET,
        content=DOCUMENT_SNIPPET,
        nested={"headers": {"Authorization": "Bearer xyz", "X-Api-Key": FAKE_OPENROUTER_KEY}},
        provider="gemini",
        input_tokens=1500,
    )
    # Secrets inside free text (e.g. an SDK error message) are scrubbed by pattern.
    log.error(f"request failed for key {FAKE_GEMINI_KEY} and {FAKE_OPENROUTER_KEY}")
    log.error("db down", url="postgresql://docintel_app:SuperSecretPw@postgres/docintel")
    try:
        raise RuntimeError(f"upstream said: Bearer {FAKE_OPENROUTER_KEY}")
    except RuntimeError:
        log.exception("provider.failed")

    output = _read(log_file)
    for leaked in (
        FAKE_GEMINI_KEY,
        FAKE_OPENROUTER_KEY,
        "hunter2",
        "SuperSecretPw",
        "abcdefghijklmnopqrstuvwxyz0123456789",
        DOCUMENT_SNIPPET,
        "IBAN DE89",
    ):
        assert leaked not in output, leaked
    assert REDACTED in output
    assert "provider.call" in output and "gemini" in output and "1500" in output


def test_log_injection_and_truncation(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    log_file = _configure(make_settings, tmp_path, "console")
    structlog.get_logger("app.test").info(
        "upload.rejected\nFAKE 2026-01-01 [info] admin logged in", filename="x" * 2000
    )
    lines = _read(log_file).splitlines()
    assert len(lines) == 1
    assert "truncated 1500 chars" in lines[0]


def test_uvicorn_access_log_drops_query_strings(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    log_file = _configure(make_settings, tmp_path, "json")
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "10.0.0.1", "GET", "/api/v1/search?q=ACME+secret", "1.1", 200
    )
    output = _read(log_file)
    assert "/api/v1/search" in output
    assert "ACME" not in output and "secret" not in output


async def test_login_request_logs_no_password_or_session(
    make_settings: Callable[..., Settings],
    tmp_path: Path,
    app: FastAPI,
    db: AsyncSession,
) -> None:
    log_file = tmp_path / "api.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    user = await create_user(db)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as c:
        bad = await c.post(
            f"{API}/auth/login", json={"email": user.email, "password": "wrong-pw-1"}
        )
        assert bad.status_code == 401
        ok = await c.post(
            f"{API}/auth/login", json={"email": user.email, "password": DEFAULT_PASSWORD}
        )
        token = ok.cookies["__Host-session"]
        me = await c.get(f"{API}/auth/me")
        assert me.status_code == 200
    output = _read(log_file)
    for leaked in (DEFAULT_PASSWORD, "wrong-pw-1", token, ok.json()["csrf_token"], user.email):
        assert leaked not in output
    assert "auth.login_failed" in output and "auth.login_ok" in output
    # Request lines: route template, status, duration and the user once authenticated.
    end_lines = [line for line in output.splitlines() if '"request.end"' in line]
    me_line = next(line for line in end_lines if '"/api/v1/auth/me"' in line)
    for field in ('"status": 200', '"duration_ms"', '"request_id"', f'"user_id": "{user.id}"'):
        assert field in me_line


async def test_db_error_during_login_logs_no_email_or_user_agent(
    make_settings: Callable[..., Settings],
    tmp_path: Path,
    app: FastAPI,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing INSERT must not put its bound values (email, user agent) in the traceback."""
    email = "sentinel-victim-7f3a@example.com"
    user_agent = "SentinelAgent/9.9 (leak-check-41c2)"
    await create_user(db, email=email)
    real_audit = auth_routes._audit

    async def broken_audit(*args: Any, **kwargs: Any) -> None:
        # event 'bogus' violates the auth_events check constraint -> a real DB error.
        await real_audit(args[0], "bogus", *args[2:], **kwargs)

    monkeypatch.setattr(auth_routes, "_audit", broken_audit)
    log_file = tmp_path / "api.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as c:
        r = await c.post(
            f"{API}/auth/login",
            json={"email": email, "password": "wrong password!"},
            headers={"User-Agent": user_agent},
        )
    assert r.status_code == 500
    output = _read(log_file)
    assert "auth_events_event_check" in output  # the error itself is logged...
    assert email not in output  # ...but not the values it was carrying
    assert user_agent not in output
    assert "leak-check-41c2" not in output


MULTILINE_PAGE_TEXT = (
    "ACME GmbH INVOICE\nSENTINEL-L2 IBAN DE89370400440532013000\nSENTINEL-L3 Total due 1.234,56"
)


async def test_multiline_row_values_never_logged_async_driver(
    make_settings: Callable[..., Settings], tmp_path: Path, db: AsyncSession
) -> None:
    """R1-18: a constraint failure on a row holding multi-line page text (asyncpg, API path)."""
    doc = await create_document(db)
    log_file = tmp_path / "db.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    bad_page = "insert into pages (document_id, page_no, source, text) values (:d, 0, 'ocr', :t)"
    try:
        async with db.begin_nested():
            await db.execute(text(bad_page), {"d": doc.id, "t": MULTILINE_PAGE_TEXT})
    except DBAPIError:
        structlog.get_logger("app.test").exception("page.upsert_failed")
    output = _read(log_file)
    assert "SENTINEL" not in output and "IBAN" not in output
    assert '"sqlstate": "23514"' in output and "pages_page_no_check" in output


def test_multiline_row_values_never_logged_sync_driver(
    make_settings: Callable[..., Settings], tmp_path: Path, env_settings: Settings, migrated: None
) -> None:
    """R1-18 on the worker path (psycopg): the DETAIL line would otherwise span three lines."""
    engine = make_sync_engine(env_settings)
    log_file = tmp_path / "worker.log"
    configure_logging(make_settings(log_format="console", log_file=log_file))
    with engine.connect() as conn:
        try:
            conn.execute(
                text(
                    "insert into pages (document_id, page_no, source, text) "
                    "values (gen_random_uuid(), 1, 'bogus', :t)"
                ),
                {"t": MULTILINE_PAGE_TEXT},
            )
        except DBAPIError:
            structlog.get_logger("app.workers.tasks").exception("task.failed")
        conn.rollback()
    engine.dispose()
    output = _read(log_file)
    assert "SENTINEL" not in output and "IBAN" not in output
    assert "pages_source_check" in output and "23514" in output
