"""Shared API types: problem+json, cursor pages, money as decimal strings, ISO dates."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, StringConstraints

# Money crosses the API as a string so JavaScript never turns it into a float.
DecimalStr = Annotated[str, StringConstraints(pattern=r"^-?\d{1,14}(\.\d{1,4})?$")]

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _strict_iso_date(value: object) -> object:
    # pydantic's `date` alone also accepts Unix timestamps and datetimes; we want YYYY-MM-DD only.
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError("date must be YYYY-MM-DD")
    return date.fromisoformat(value)


IsoDate = Annotated[date, BeforeValidator(_strict_iso_date)]


class Problem(BaseModel):
    """RFC 9457 problem details, as every error response is shaped."""

    model_config = ConfigDict(extra="allow")

    type: str
    title: str
    status: int
    code: str
    detail: str
    request_id: str | None = None


class Page[T](BaseModel):
    """One page of a keyset-paginated list; pass `next_cursor` back to get the next page."""

    items: list[T]
    next_cursor: str | None = None
