"""Structured logging: one structlog pipeline for app, Uvicorn and Celery logs, with redaction."""

from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import traceback
from collections.abc import Mapping, MutableMapping
from typing import Any

import structlog
from structlog.typing import EventDict, Processor

from app.core.config import Settings

REDACTED = "[REDACTED]"
MAX_STRING = 500
MAX_MULTILINE = 8192  # tracebacks: long enough to debug, bounded so nothing big is dumped

# Keys whose values are secrets wherever the word appears (csrf_token, set_cookie, db_password ...).
_SECRET_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
)
# Keys that carry document text, prompts or model output: never logged.
_CONTENT_KEYS = frozenset(
    {"text", "content", "prompt", "document", "session", "body", "response", "messages", "raw"}
)
_CONTENT_SUFFIXES = ("_text", "_prompt", "_content", "_body")

# A DETAIL value runs until SQLAlchemy's next section, a new DETAIL/HINT line, or the end.
_DETAIL_VALUE = r"({prefix}).*?(?=\n\[SQL: |\n\(Background on this error|\nDETAIL: |\nHINT: |\Z)"

# Secrets that might slip into free text (exception messages, URLs).
_VALUE_PATTERNS = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), REDACTED),  # Google API keys
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), REDACTED),  # OpenAI/OpenRouter-style keys
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer " + REDACTED),
    (re.compile(r"(?i)(__host-session=)[^;\s]+"), r"\1" + REDACTED),
    (re.compile(r"(://[^:/@\s]+:)[^@\s]+@"), r"\1" + REDACTED + "@"),  # passwords in URLs
    # Fallback for DB error text that reaches a log as a plain string. Postgres DETAIL lines
    # quote row/key values, which can span lines (page text), so match up to the next section.
    (re.compile(_DETAIL_VALUE.format(prefix=r"Failing row contains "), re.S), r"\1" + REDACTED),
    (re.compile(_DETAIL_VALUE.format(prefix=r"Key \([^)]*\)="), re.S), r"\1" + REDACTED),
    (re.compile(r"(\[parameters: ).*", re.S), r"\1" + REDACTED + "]"),  # engines hide them too
)
_CRLF = re.compile(r"[\r\n]+")

# Keys rendered as multi-line blocks; scrubbed for secrets but not truncated or flattened.
_MULTILINE_KEYS = frozenset({"exception", "stack"})


def _is_sensitive_key(key: str) -> bool:
    k = key.lower().replace("-", "_")
    if k == "tokens" or k.endswith("_tokens"):  # LLM usage counts, not credentials
        return False
    return (
        k in _CONTENT_KEYS
        or k.endswith(_CONTENT_SUFFIXES)
        or any(part in k for part in _SECRET_PARTS)
    )


def _scrub_string(value: str, *, multiline: bool = False) -> str:
    for pattern, replacement in _VALUE_PATTERNS:
        value = pattern.sub(replacement, value)
    if multiline:
        if len(value) > MAX_MULTILINE:
            value = value[:MAX_MULTILINE] + f"...[truncated {len(value) - MAX_MULTILINE} chars]"
        return value
    value = _CRLF.sub(" ", value)  # log injection: one event is one line
    if len(value) > MAX_STRING:
        value = value[:MAX_STRING] + f"...[truncated {len(value) - MAX_STRING} chars]"
    return value


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_string(value)
    if isinstance(value, Mapping):
        return {
            k: REDACTED if isinstance(k, str) and _is_sensitive_key(k) else _scrub(v)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple | set):
        return [_scrub(v) for v in value]
    return value


def redact(_logger: Any, _method: str, event_dict: EventDict) -> EventDict:
    """Mask secret/content keys, scrub secret-looking values, truncate and flatten strings."""
    for key in list(event_dict):
        value = event_dict[key]
        if key in _MULTILINE_KEYS and isinstance(value, str):
            event_dict[key] = _scrub_string(value, multiline=True)
        elif key != "event" and _is_sensitive_key(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _scrub(value)
    return event_dict


class _DropQueryString(logging.Filter):
    """Removes query strings from Uvicorn access-log records (they can carry search terms)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def _exception_of(exc_info: object) -> BaseException | None:
    if isinstance(exc_info, BaseException):
        return exc_info
    if exc_info is True:
        return sys.exc_info()[1]
    if isinstance(exc_info, tuple) and len(exc_info) == 3:
        value = exc_info[1]
        return value if isinstance(value, BaseException) else None
    return None


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 8 and current not in chain:
        chain.append(current)
        orig = getattr(current, "orig", None)  # SQLAlchemy wraps the driver error
        nxt = orig if isinstance(orig, BaseException) else current.__cause__ or current.__context__
        current = nxt
    return chain


def db_error_summary(exc: BaseException) -> dict[str, str] | None:
    """Type, SQLSTATE, constraint and table of a database error, or None for other errors.

    Driver messages are deliberately left out: Postgres echoes row and key values in them
    (`DETAIL: Failing row contains (...)`), and rows here hold document text.
    """
    chain = _exception_chain(exc)
    if not any(
        hasattr(e, "sqlstate") or hasattr(e, "pgcode") or type(e).__module__.startswith(_DB_MODULES)
        for e in chain
    ):
        return None
    summary = {"type": f"{type(exc).__module__}.{type(exc).__qualname__}"}
    for e in chain:
        diag = getattr(e, "diag", None)
        for key, value in (
            ("sqlstate", getattr(e, "sqlstate", None) or getattr(e, "pgcode", None)),
            (
                "constraint",
                getattr(e, "constraint_name", None) or getattr(diag, "constraint_name", None),
            ),
            ("table", getattr(e, "table_name", None) or getattr(diag, "table_name", None)),
        ):
            if value and key not in summary:
                summary[key] = str(value)
    return summary


_DB_MODULES = ("sqlalchemy.exc", "asyncpg", "psycopg")


def hide_db_error_messages(_logger: Any, _method: str, event_dict: EventDict) -> EventDict:
    """Replace a database exception with a summary plus its stack frames (no message text)."""
    exc = _exception_of(event_dict.get("exc_info"))
    summary = db_error_summary(exc) if exc is not None else None
    if exc is None or summary is None:
        return event_dict
    del event_dict["exc_info"]
    event_dict["db_error"] = summary
    frames = "".join(traceback.format_tb(exc.__traceback__))
    event_dict["exception"] = (
        f"Traceback (most recent call last):\n{frames}{summary['type']}: "
        "[database error message hidden; see db_error]"
    )
    return event_dict


def _shared_processors() -> list[Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        hide_db_error_messages,  # before format_exc_info renders the message
        structlog.processors.format_exc_info,
        redact,
    ]


def _renderer(fmt: str, *, colors: bool) -> Processor:
    if fmt == "json":
        return structlog.processors.JSONRenderer()
    # plain_traceback: never rich tracebacks, which would print local variables (secrets, text).
    return structlog.dev.ConsoleRenderer(
        colors=colors, exception_formatter=structlog.dev.plain_traceback
    )


def configure_logging(settings: Settings) -> None:
    """Route structlog and stdlib (Uvicorn, Celery, SQLAlchemy) logs through one redacting pipeline.

    LOG_FORMAT picks console (human) or JSON output on stdout; LOG_FILE adds a rotating file.
    """
    fmt = settings.log_format or "console"
    shared = _shared_processors()

    def formatter(colors: bool) -> structlog.stdlib.ProcessorFormatter:
        return structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                _renderer(fmt, colors=colors),
            ],
        )

    handlers: list[logging.Handler] = []
    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(formatter(colors=fmt == "console" and sys.stdout.isatty()))
    handlers.append(stdout)
    if settings.log_file is not None:
        settings.log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            settings.log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(formatter(colors=False))
        handlers.append(file_handler)

    root = logging.getLogger()
    root.handlers = handlers
    root.setLevel(settings.log_level)

    access = logging.getLogger("uvicorn.access")
    # `uvicorn --no-access-log` leaves this logger handler-less and non-propagating; keep it off
    # then (the request middleware already logs every request), otherwise route it through us.
    access_disabled = not access.handlers and not access.propagate
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "celery", "celery.task"):
        lib_logger = logging.getLogger(name)
        lib_logger.handlers = []
        lib_logger.propagate = True
    access.propagate = not access_disabled
    if not any(isinstance(f, _DropQueryString) for f in access.filters):
        access.addFilter(_DropQueryString())
    # SQL statements can contain document text; keep the engine quiet unless debugging the DB.
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def bind_context(**values: object) -> None:
    """Bind IDs (request_id, user_id, document_id, job_id) to every later line in this context."""
    structlog.contextvars.bind_contextvars(**values)


def context() -> MutableMapping[str, Any]:
    """The values currently bound to the log context."""
    return structlog.contextvars.get_contextvars()
