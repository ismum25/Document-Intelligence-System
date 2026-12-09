"""Provider interface and the failure classes the router's fallback table is written in."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, Protocol

from pydantic import BaseModel, ValidationError

Purpose = Literal["extract", "segment", "columns", "recheck"]


@dataclass(frozen=True)
class LLMRequest:
    system: str
    user_content: str
    schema_model: type[BaseModel]
    purpose: Purpose
    images: tuple[bytes, ...] = ()  # PNG page images (recheck only)
    max_output_tokens: int = 8192
    timeout_s: float = 45.0
    small: bool = False  # the cheaper model (segment tie-breaks, column mapping)
    repair_hint: str | None = None  # validation errors of the previous answer (no content)

    def with_repair(self, hint: str) -> LLMRequest:
        return replace(self, repair_hint=hint)

    def full_user_content(self) -> str:
        if not self.repair_hint:
            return self.user_content
        return (
            f"{self.user_content}\n\nYour previous answer did not match the schema: "
            f"{self.repair_hint}. Answer again with JSON that matches the schema exactly."
        )


@dataclass(frozen=True)
class LLMResult:
    parsed: BaseModel
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: int = 0


class ProviderError(Exception):
    """Base class. Messages are safe to log: status codes and types, never content."""

    outcome = "error"


class ProviderRetryable(ProviderError):
    """Timeout, connection error, 5xx: retry once, then fall back."""

    outcome = "retryable"


class ProviderRateLimited(ProviderError):
    """429 / quota: fall back at once."""

    outcome = "rate_limited"


class ProviderBlocked(ProviderError):
    """Safety block or empty answer: fall back."""

    outcome = "blocked"


class ProviderBadOutput(ProviderError):
    """The answer didn't validate; `hint` (locations and messages only) drives the repair try."""

    outcome = "bad_output"

    def __init__(self, hint: str) -> None:
        super().__init__(hint)
        self.hint = hint


class ProviderConfigError(ProviderError):
    """400/401/403: our bug or our configuration. Never hidden by a fallback."""

    outcome = "config_error"


class LLMProvider(Protocol):
    name: str

    def model_for(self, req: LLMRequest) -> str: ...

    def call(self, req: LLMRequest) -> LLMResult: ...


def parse_output(schema_model: type[BaseModel], text: str | None) -> BaseModel:
    """Validate the provider's JSON against the full Pydantic model.

    The error hint lists field locations and messages only; pydantic's `input` would echo
    document content into logs and back into the repair prompt.
    """
    if not text or not text.strip():
        raise ProviderBlocked("empty answer")
    try:
        return schema_model.model_validate_json(text)
    except ValidationError as exc:
        hint = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'root'}: {err['msg']}"
            for err in exc.errors()[:10]
        )
        raise ProviderBadOutput(hint) from None
