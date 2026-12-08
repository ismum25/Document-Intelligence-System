"""One error format: `application/problem+json` with a stable `code` and the request ID."""

from __future__ import annotations

from enum import StrEnum
from http import HTTPStatus
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import context

log = structlog.get_logger(__name__)

PROBLEM_JSON = "application/problem+json"


class ErrorCode(StrEnum):
    # file problems
    CORRUPT_FILE = "CORRUPT_FILE"
    ENCRYPTED_PDF = "ENCRYPTED_PDF"
    UNSUPPORTED_TYPE = "UNSUPPORTED_TYPE"
    EMPTY_DOCUMENT = "EMPTY_DOCUMENT"
    TOO_MANY_PAGES = "TOO_MANY_PAGES"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    ZIP_BOMB = "ZIP_BOMB"
    MALWARE_DETECTED = "MALWARE_DETECTED"
    PROCESSING_TIMEOUT = "PROCESSING_TIMEOUT"
    # LLM problems
    LLM_UNAVAILABLE = "LLM_UNAVAILABLE"
    LLM_CONFIG_ERROR = "LLM_CONFIG_ERROR"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    # request problems
    VERSION_CONFLICT = "VERSION_CONFLICT"
    RATE_LIMITED = "RATE_LIMITED"
    QUEUE_FULL = "QUEUE_FULL"
    NOT_FOUND = "NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


_STATUS_CODES = {
    400: ErrorCode.VALIDATION_FAILED,
    401: ErrorCode.UNAUTHENTICATED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.NOT_FOUND,
    409: ErrorCode.VERSION_CONFLICT,
    413: ErrorCode.FILE_TOO_LARGE,
    422: ErrorCode.VALIDATION_FAILED,
    429: ErrorCode.RATE_LIMITED,
}


class AppError(Exception):
    """An expected failure. `detail` must be safe to show to the client."""

    def __init__(
        self,
        code: ErrorCode,
        http_status: int,
        detail: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.http_status = http_status
        self.detail = detail
        self.headers = headers or {}


def problem_body(
    status: int, code: ErrorCode, detail: str, *, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The problem+json payload; `request_id` lets users quote a failure safely."""
    body: dict[str, Any] = {
        "type": f"https://docintel.local/problems/{code.lower().replace('_', '-')}",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code.value,
        "detail": detail,
        "request_id": context().get("request_id"),
    }
    if extra:
        body.update(extra)
    return body


def problem_response(
    status: int,
    code: ErrorCode,
    detail: str,
    *,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    """A JSONResponse with the problem+json media type."""
    return JSONResponse(
        problem_body(status, code, detail, extra=extra),
        status_code=status,
        headers=headers,
        media_type=PROBLEM_JSON,
    )


async def _app_error(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AppError):
        raise exc
    level = log.error if exc.http_status >= 500 else log.info
    level("request.app_error", error_code=exc.code.value, status=exc.http_status)
    return problem_response(exc.http_status, exc.code, exc.detail, headers=exc.headers)


async def _http_error(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    code = _STATUS_CODES.get(exc.status_code, ErrorCode.INTERNAL_ERROR)
    detail = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
    return problem_response(exc.status_code, code, detail, headers=dict(exc.headers or {}))


async def _validation_error(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    # Only location and message: pydantic's `input`/`ctx` would echo submitted values (passwords).
    errors = [
        {"loc": [str(p) for p in err.get("loc", ())], "msg": str(err.get("msg", ""))}
        for err in exc.errors()
    ]
    return problem_response(
        422, ErrorCode.VALIDATION_FAILED, "Request validation failed", extra={"errors": errors}
    )


def register_error_handlers(app: FastAPI) -> None:
    """Install problem+json handlers; unhandled exceptions are caught by the request middleware."""
    app.add_exception_handler(AppError, _app_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
