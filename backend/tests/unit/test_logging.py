import json
import logging
from collections.abc import Callable
from pathlib import Path

import structlog

from app.core.config import Settings
from app.core.logging import REDACTED, configure_logging, redact
from app.db.session import make_async_engine, make_sync_engine

Make = Callable[..., Settings]


def _flush() -> None:
    for handler in logging.getLogger().handlers:
        handler.flush()


def test_json_lines_with_context_ids(make_settings: Make, tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "docintel.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    structlog.contextvars.bind_contextvars(request_id="r-1", document_id="d-1", job_id=7)
    try:
        structlog.get_logger("app.test").info("ocr.page_done", page_no=3, mean_confidence=0.91)
    finally:
        structlog.contextvars.clear_contextvars()
    _flush()
    line = json.loads(log_file.read_text().strip().splitlines()[-1])
    assert line["event"] == "ocr.page_done"
    assert (line["request_id"], line["document_id"], line["job_id"]) == ("r-1", "d-1", 7)
    assert line["level"] == "info" and line["logger"] == "app.test" and "timestamp" in line


def test_console_format_is_readable(make_settings: Make, tmp_path: Path) -> None:
    log_file = tmp_path / "docintel.log"
    configure_logging(make_settings(log_format="console", log_file=log_file))
    structlog.get_logger("app.test").warning("upload.rejected", reason="UNSUPPORTED_TYPE")
    _flush()
    text = log_file.read_text()
    assert "upload.rejected" in text and "reason=UNSUPPORTED_TYPE" in text
    assert "\x1b[" not in text  # no colour codes in the file


def test_level_filter(make_settings: Make, tmp_path: Path) -> None:
    log_file = tmp_path / "docintel.log"
    configure_logging(make_settings(log_format="json", log_file=log_file, log_level="WARNING"))
    log = structlog.get_logger("app.test")
    log.info("too.quiet")
    log.error("task.failed", error_code="CORRUPT_FILE")
    _flush()
    text = log_file.read_text()
    assert "too.quiet" not in text and "CORRUPT_FILE" in text


def test_stdlib_loggers_share_the_pipeline(make_settings: Make, tmp_path: Path) -> None:
    log_file = tmp_path / "docintel.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    logging.getLogger("uvicorn.error").info("Started server process [%d]", 1)
    _flush()
    line = json.loads(log_file.read_text().strip().splitlines()[-1])
    assert line["logger"] == "uvicorn.error" and line["event"] == "Started server process [1]"


def test_redact_keeps_ids_and_counts() -> None:
    out = redact(
        None,
        "info",
        {"event": "provider.call", "document_id": "d", "input_tokens": 1200, "token": "t"},
    )
    assert out["document_id"] == "d" and out["input_tokens"] == 1200 and out["token"] == REDACTED


def test_uvicorn_no_access_log_is_respected(make_settings: Make, tmp_path: Path) -> None:
    access = logging.getLogger("uvicorn.access")
    access.handlers, access.propagate = [], False  # what `uvicorn --no-access-log` does
    try:
        log_file = tmp_path / "docintel.log"
        configure_logging(make_settings(log_format="json", log_file=log_file))
        access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1", "GET", "/x", "1.1", 200)
        _flush()
        assert '"GET /x' not in log_file.read_text()
    finally:
        access.propagate = True


def test_engines_hide_bound_parameters(make_settings: Make) -> None:
    settings = make_settings()
    assert make_async_engine(settings).sync_engine.hide_parameters
    assert make_sync_engine(settings).hide_parameters


def test_db_error_details_and_long_tracebacks_scrubbed() -> None:
    exception = (
        'CheckViolationError: new row violates check constraint "auth_events_email_check"\n'
        "DETAIL:  Failing row contains (7, null, victim@example.com, login_failed).\n"
        "DETAIL:  Key (email)=(victim@example.com) already exists.\n"
        "[parameters: (None, 'victim@example.com', 'login_failed')]\n" + "x" * 20_000
    )
    out = redact(None, "error", {"event": "request.unhandled_error", "exception": exception})
    assert "victim@example.com" not in out["exception"]
    assert "auth_events_email_check" in out["exception"]  # the useful part survives
    assert len(out["exception"]) < 8_300


MULTILINE_SECRET = "INVOICE 42\nSENTINEL-line-two IBAN DE89 3704\nTotal 1.234,56 EUR SENTINEL-three"


def test_multiline_detail_values_scrubbed_from_plain_text() -> None:
    text = (
        'new row for relation "pages" violates check constraint "pages_page_no_check"\n'
        f"DETAIL:  Failing row contains (1, abc, 0, null, ocr, {MULTILINE_SECRET}, null).\n"
        "[SQL: INSERT INTO pages ...]\n(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )
    out = redact(None, "error", {"event": "x", "exception": text})
    assert "SENTINEL" not in out["exception"]
    assert "pages_page_no_check" in out["exception"]
    assert "[SQL: INSERT INTO pages" in out["exception"]


class _FakeDiag:
    constraint_name = "pages_page_no_check"
    table_name = "pages"


class _FakeDriverError(Exception):
    sqlstate = "23514"
    diag = _FakeDiag()


def test_db_exceptions_logged_as_summary_only(make_settings: Make, tmp_path: Path) -> None:
    log_file = tmp_path / "docintel.log"
    configure_logging(make_settings(log_format="json", log_file=log_file))
    try:
        try:
            raise _FakeDriverError(f"Failing row contains ({MULTILINE_SECRET})")
        except _FakeDriverError as inner:
            raise RuntimeError(f"wrapped: {inner}") from inner
    except RuntimeError:
        structlog.get_logger("app.test").exception("task.failed")
    _flush()
    line = json.loads(log_file.read_text().strip().splitlines()[-1])
    assert "SENTINEL" not in json.dumps(line)
    assert line["db_error"]["sqlstate"] == "23514"
    assert line["db_error"]["constraint"] == "pages_page_no_check"
    assert line["db_error"]["table"] == "pages"
    assert "test_db_exceptions_logged_as_summary_only" in line["exception"]  # frames kept
