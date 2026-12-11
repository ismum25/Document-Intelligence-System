"""Gemini (google-genai SDK, generateContent with a JSON schema response)."""

from __future__ import annotations

import time
from typing import Any, cast

import httpx
import structlog
from google import genai
from google.genai import errors, types
from pydantic import SecretStr

from app.ai.providers.base import (
    LLMRequest,
    LLMResult,
    ProviderBadOutput,
    ProviderBlocked,
    ProviderConfigError,
    ProviderRateLimited,
    ProviderRetryable,
    parse_output,
)
from app.ai.schema import provider_schema

log = structlog.get_logger(__name__)

_BLOCKED = frozenset({
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT", "LANGUAGE", "OTHER",
})  # fmt: skip


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        api_key: SecretStr,
        model: str,
        small_model: str,
        thinking_level: str = "low",
        client: genai.Client | None = None,
        name: str = "gemini",
    ) -> None:
        self.name = name
        self.model = model
        self.small_model = small_model
        self.thinking_level = thinking_level
        self._client = client or genai.Client(api_key=api_key.get_secret_value())

    def model_for(self, req: LLMRequest) -> str:
        return self.small_model if req.small else self.model

    def call(self, req: LLMRequest) -> LLMResult:
        model = self.model_for(req)
        parts = [types.Part.from_text(text=req.full_user_content())]
        parts += [types.Part.from_bytes(data=img, mime_type="image/png") for img in req.images]
        config = types.GenerateContentConfig(
            system_instruction=req.system,
            response_mime_type="application/json",
            response_json_schema=provider_schema(req.schema_model),
            max_output_tokens=req.max_output_tokens,
            temperature=0,
            thinking_config=types.ThinkingConfig(thinking_level=cast(Any, self.thinking_level))
            if self.thinking_level
            else None,
            # One attempt: the router owns retries and fallback (the SDK would otherwise retry
            # 5xx and timeouts itself, multiplying the wait before a fallback).
            http_options=types.HttpOptions(
                timeout=int(req.timeout_s * 1000), retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )
        started = time.perf_counter()
        try:
            response = self._client.models.generate_content(
                model=model, contents=[types.Content(role="user", parts=parts)], config=config
            )
        except errors.APIError as exc:
            raise _map_status(exc.code) from None
        except httpx.TimeoutException:
            raise ProviderRetryable("timeout") from None
        except httpx.TransportError as exc:
            raise ProviderRetryable(f"transport: {type(exc).__name__}") from None
        latency_ms = round((time.perf_counter() - started) * 1000)
        feedback = response.prompt_feedback
        if feedback is not None and feedback.block_reason:
            raise ProviderBlocked(f"prompt blocked: {feedback.block_reason}")
        if not response.candidates:
            raise ProviderBlocked("no candidates")
        finish = response.candidates[0].finish_reason
        finish_name = finish.value if finish is not None else ""
        if finish_name in _BLOCKED:
            raise ProviderBlocked(f"finish reason {finish_name}")
        if finish_name == "MAX_TOKENS":
            raise ProviderBadOutput("the answer was cut off at the output token limit")
        parsed = parse_output(req.schema_model, response.text)
        usage = response.usage_metadata
        prompt_tokens = (usage.prompt_token_count or 0) if usage else 0
        output_tokens = (
            (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0) if usage else 0
        )  # thinking tokens are billed as output
        return LLMResult(
            parsed=parsed,
            provider=self.name,
            model=model,
            input_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cached_tokens=(usage.cached_content_token_count or 0) if usage else 0,
            latency_ms=latency_ms,
        )


def _map_status(code: int | None) -> Exception:
    if code == 429:
        return ProviderRateLimited("429")
    if code in (400, 401, 403, 404):
        return ProviderConfigError(f"http {code}")
    return ProviderRetryable(f"http {code}")
