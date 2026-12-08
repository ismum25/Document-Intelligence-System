import base64
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.api.deps import decode_cursor, encode_cursor
from app.core.config import Settings
from app.core.errors import AppError


def test_cursor_roundtrip(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings()
    created, row_id = datetime(2026, 12, 8, 10, 30, tzinfo=UTC), uuid4()
    cursor = encode_cursor(created, row_id, settings)
    assert decode_cursor(cursor, settings) == (created, row_id)


def test_cursor_tampering_rejected(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings()
    cursor = encode_cursor(datetime(2026, 12, 8, tzinfo=UTC), uuid4(), settings)
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    forged = raw.replace(b"2026-12-08", b"2020-01-01")
    forged_cursor = base64.urlsafe_b64encode(forged).decode().rstrip("=")
    other_key = make_settings(session_secret="another-secret-entirely-0123456789abcdefghij")
    for bad in [
        forged_cursor,
        "garbage",
        "",
        "!!!",
        encode_cursor(datetime.now(UTC), uuid4(), other_key),
    ]:
        with pytest.raises(AppError) as exc:
            decode_cursor(bad, settings)
        assert exc.value.http_status == 400
