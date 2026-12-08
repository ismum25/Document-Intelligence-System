"""Auth request and response models."""

from __future__ import annotations

import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.security import PASSWORD_MAX, Role

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    # No minimum beyond 1: login must not reveal the password policy. Max blocks hashing DoS.
    password: str = Field(min_length=1, max_length=PASSWORD_MAX)

    @field_validator("email")
    @classmethod
    def _normalise_email(cls, value: str) -> str:
        # Lower-casing can lengthen a string ("İ" -> "i̇"), so the length is checked again after.
        # Control characters (NUL above all) can't be stored in Postgres text.
        email = value.strip().lower()
        if _CONTROL.search(email):
            raise ValueError("email contains control characters")
        if not 3 <= len(email) <= 254:
            raise ValueError("email must be 3-254 characters")
        return email


class MeResponse(BaseModel):
    """The signed-in user. The frontend keeps `csrf_token` in memory only."""

    id: UUID
    email: str
    role: Role
    csrf_token: str
