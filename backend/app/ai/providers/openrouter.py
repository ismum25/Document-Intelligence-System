"""OpenRouter fallback through the official `openai` SDK (OpenAI-compatible endpoint).

Structured output with `strict` JSON schema; `require_parameters` routes only to endpoints that
support it, and `data_collection: deny` excludes providers that store or train on prompts.
"""

from __future__ import annotations

import base64
import time
from typing import Any, cast

import openai
import structlog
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

BASE_URL = "https://openrouter.ai/api/v1"


class OpenRouterProvider:
    name = "openrouter"

    def __init__(self, api_key: SecretStr, model: str, client: openai.OpenAI | None = None) -> None:
        self.model = model
        self._client = client or openai.OpenAI(
            api_key=api_key.get_secret_value(), base_url=BASE_URL, max_retries=0
        )

    def model_for(self, req: LLMRequest) -> str:
        return self.model

    def call(self, req: LLMRequest) -> LLMResult:
        content: list[dict[str, Any]] = [{"type": "text", "text": req.full_user_content()}]
        content += [
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64," + base64.b64encode(img).decode()},
            }
            for img in req.images
        ]
        started = time.perf_counter()
        try:
            response = self._client.chat.completions.create(
                model=self.model,
                messages=cast(
                    Any,
                    [
                        {"role": "system", "content": req.system},
                        {"role": "user", "content": content},
                    ],
                ),
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": req.schema_model.__name__.lower(),
                        "strict": True,
                        "schema": provider_schema(req.schema_model),
                    },
                },
                max_tokens=req.max_output_tokens,
                temperature=0,
                timeout=req.timeout_s,
                extra_body={"provider": {"require_parameters": True, "data_collection": "deny"}},
            )
        except openai.RateLimitError:
            raise ProviderRateLimited("429") from None
        except (openai.APITimeoutError, openai.APIConnectionError) as exc:
            raise ProviderRetryable(type(exc).__name__) from None
        except openai.APIStatusError as exc:
            if exc.status_code in (400, 401, 402, 403, 404):  # 402: the key's credit limit
                raise ProviderConfigError(f"http {exc.status_code}") from None
            raise ProviderRetryable(f"http {exc.status_code}") from None
        latency_ms = round((time.perf_counter() - started) * 1000)
        if not response.choices:  # OpenRouter reports upstream errors in a 200 body
            raise ProviderRetryable("no choices")
        choice = response.choices[0]
        if choice.finish_reason == "content_filter":
            raise ProviderBlocked("content filter")
        if choice.finish_reason == "length":
            raise ProviderBadOutput("the answer was cut off at the output token limit")
        parsed = parse_output(req.schema_model, choice.message.content)
        usage = response.usage
        details = usage.prompt_tokens_details if usage else None
        return LLMResult(
            parsed=parsed,
            provider=self.name,
            model=self.model,  # the configured id: the price table is keyed on it
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
            cached_tokens=(details.cached_tokens or 0) if details else 0,
            latency_ms=latency_ms,
        )
