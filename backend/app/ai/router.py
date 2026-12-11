"""LLMRouter: the fallback chain (plan.md §5.3). The pipeline never calls a vendor SDK directly.

Per provider, in order (primary first), when its circuit allows:
  ProviderRetryable    -> one retry after 2 s, then fall back
  ProviderRateLimited  -> fall back at once
  ProviderBlocked      -> fall back
  ProviderBadOutput    -> one repair retry with the validation errors, then fall back
  ProviderConfigError  -> raise (LLM_CONFIG_ERROR): our bug or config, never hidden
All providers failed -> ProviderRetryable; the Celery task retries, then LLM_UNAVAILABLE.
Every attempt is reported to `on_attempt` (a processing_events row) and logged, never content.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Any
from uuid import UUID

import structlog
from redis import Redis

from app.ai.budget import BudgetGuard
from app.ai.circuit import CircuitBreaker
from app.ai.providers.base import (
    LLMProvider,
    LLMRequest,
    LLMResult,
    ProviderBadOutput,
    ProviderBlocked,
    ProviderConfigError,
    ProviderError,
    ProviderRateLimited,
    ProviderRetryable,
)
from app.core.config import Settings

log = structlog.get_logger(__name__)

RETRY_DELAY_S = 2.0
OnAttempt = Callable[[dict[str, Any]], None]


@dataclass
class CallContext:
    """Who the call is for: the per-document budget and the event rows need it."""

    document_id: UUID | None = None
    run_no: int | None = None
    segments: int = 1
    on_attempt: OnAttempt | None = None


class Pacer:
    """Requests-per-minute limits per provider, shared by every worker (a Redis counter per
    minute). A caller over the limit sleeps until the next minute instead of earning a 429."""

    def __init__(
        self,
        redis: Redis,
        limits: dict[str, int],
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.redis = redis
        self.limits = {k: v for k, v in limits.items() if v > 0}
        self.sleep = sleep
        self.clock = clock

    def wait(self, provider: str) -> None:
        limit = self.limits.get(provider)
        while limit:
            now = self.clock()
            key = f"pace:{provider}:{int(now // 60)}"
            count = int(self.redis.incr(key))  # type: ignore[arg-type]
            self.redis.expire(key, 61)
            if count <= limit:
                return
            pause = 60 - now % 60 + 0.1
            log.info("llm.paced", provider=provider, wait_s=round(pause, 1))
            self.sleep(pause)


class LLMRouter:
    def __init__(
        self,
        providers: Sequence[LLMProvider],
        circuits: dict[str, CircuitBreaker] | None = None,
        budget: BudgetGuard | None = None,
        sleep: Callable[[float], None] = time.sleep,
        pacer: Pacer | None = None,
    ) -> None:
        if not providers:
            raise ProviderConfigError("no LLM provider is configured")
        self.providers = list(providers)
        self.circuits = circuits or {}
        self.budget = budget
        self.sleep = sleep
        self.pacer = pacer

    @property
    def primary(self) -> str:
        return self.providers[0].name

    def call(self, req: LLMRequest, ctx: CallContext | None = None) -> LLMResult:
        ctx = ctx or CallContext()
        if self.budget and ctx.document_id is not None and ctx.run_no is not None:
            self.budget.allow(ctx.document_id, ctx.run_no, ctx.segments)
        last: ProviderError | None = None
        for provider in self.providers:
            circuit = self.circuits.get(provider.name)
            if circuit is not None and not circuit.allow():
                log.info("llm.circuit_skip", provider=provider.name, purpose=req.purpose)
                last = last or ProviderRetryable(f"{provider.name} circuit open")  # down for now
                continue
            try:
                result = self._with_retries(provider, req, ctx)
            except ProviderConfigError:
                if provider.name == self.primary or not isinstance(
                    last, ProviderRetryable | ProviderRateLimited
                ):
                    raise
                # The fallback's key or billing is broken (logged loudly by _attempt), but the
                # primary only failed for now: retry the task later instead of failing the file.
                log.error("llm.fallback_unusable", provider=provider.name, purpose=req.purpose)
                raise ProviderRetryable("primary unavailable, fallback misconfigured") from last
            except (ProviderRetryable, ProviderRateLimited) as exc:
                if circuit is not None:
                    circuit.record_failure()
                last = exc
                continue
            except (ProviderBlocked, ProviderBadOutput) as exc:
                last = exc
                continue
            if circuit is not None:
                circuit.record_success()
            if provider.name != self.primary:
                log.warning("llm.fallback_used", provider=provider.name, purpose=req.purpose)
            return result
        log.error("llm.all_providers_failed", purpose=req.purpose, last=type(last).__name__)
        raise ProviderRetryable("every LLM provider failed") from last

    def _with_retries(self, provider: LLMProvider, req: LLMRequest, ctx: CallContext) -> LLMResult:
        try:
            return self._attempt(provider, req, ctx)
        except ProviderRetryable:
            self.sleep(RETRY_DELAY_S)
            return self._attempt(provider, req, ctx)
        except ProviderBadOutput as exc:
            return self._attempt(provider, req.with_repair(exc.hint), ctx)

    def _attempt(self, provider: LLMProvider, req: LLMRequest, ctx: CallContext) -> LLMResult:
        if self.pacer is not None:
            self.pacer.wait(provider.name)
        if self.budget and ctx.document_id is not None and ctx.run_no is not None:
            self.budget.count_call(ctx.document_id, ctx.run_no)
        started = time.perf_counter()
        event: dict[str, Any] = {
            "provider": provider.name,
            "model": provider.model_for(req),
            "purpose": req.purpose,
            "repair": req.repair_hint is not None,
        }
        try:
            result = provider.call(req)
        except ProviderError as exc:
            event |= {"outcome": exc.outcome, "error": str(exc)[:200]}
            self._report(event, started, ctx)
            if isinstance(exc, ProviderConfigError):
                log.error("llm.config_error", provider=provider.name, error=str(exc)[:200])
            raise
        event |= {
            "outcome": "ok",
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "cached_tokens": result.cached_tokens,
        }
        if self.budget:
            event["cost_micro_usd"] = self.budget.record(ctx.document_id, ctx.run_no, result)
        self._report(event, started, ctx)
        return result

    @staticmethod
    def _report(event: dict[str, Any], started: float, ctx: CallContext) -> None:
        event["latency_ms"] = round((time.perf_counter() - started) * 1000)
        log.info("llm.call", **event)
        if ctx.on_attempt is not None:
            ctx.on_attempt(event)


def build_providers(settings: Settings) -> list[LLMProvider]:
    """Providers in LLM_PROVIDERS order; one without a key is skipped (with a warning)."""
    providers: list[LLMProvider] = []
    for name in settings.llm_providers:
        if name == "fake":
            from app.ai.providers.fake import FakeProvider

            providers.append(FakeProvider())
        elif name == "gemini" and settings.gemini_api_key is not None:
            from app.ai.providers.gemini import GeminiProvider

            providers.append(GeminiProvider(
                settings.gemini_api_key, settings.gemini_model, settings.gemini_small_model,
                settings.gemini_thinking_level,
            ))  # fmt: skip
            if settings.gemini_fallback_model:
                providers.append(GeminiProvider(
                    settings.gemini_api_key, settings.gemini_fallback_model,
                    settings.gemini_small_model, settings.gemini_thinking_level,
                    name="gemini-fallback",
                ))  # fmt: skip
        elif name == "openrouter" and settings.openrouter_api_key is not None:
            from app.ai.providers.openrouter import OpenRouterProvider

            providers.append(
                OpenRouterProvider(settings.openrouter_api_key, settings.openrouter_model)
            )
        else:
            log.warning("llm.provider_skipped", provider=name, reason="no API key")
    return providers


@cache
def get_router() -> LLMRouter:
    """One router (and SDK clients) per worker process, from the process settings."""
    from app.core.config import get_settings
    from app.services.progress import get_sync_redis

    settings, redis = get_settings(), get_sync_redis()
    providers = build_providers(settings)
    circuits = {p.name: CircuitBreaker(redis, p.name) for p in providers if p.name != "fake"}
    pacer = Pacer(redis, settings.llm_rpm) if settings.llm_rpm else None
    return LLMRouter(providers, circuits, BudgetGuard(redis, settings), pacer=pacer)
