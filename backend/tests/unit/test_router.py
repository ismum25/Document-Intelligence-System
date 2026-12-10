"""The fallback table (plan.md §5.3), the circuit breaker and the budget guard, with fakes."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import fakeredis
import pytest

from app.ai.budget import BudgetExceeded, BudgetGuard, price_for
from app.ai.circuit import CircuitBreaker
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
from app.ai.router import CallContext, LLMRouter
from app.ai.schema import SegmentDecision
from app.core.config import PriceEntry, Settings

OK = SegmentDecision(starts_new_invoice=True)
REQ = LLMRequest(system="s", user_content="<document>x</document>", schema_model=SegmentDecision,
                 purpose="segment")  # fmt: skip


@dataclass
class Scripted:
    """A provider that plays back outcomes: an exception to raise or OK to succeed."""

    name: str
    script: list[Any]
    calls: list[LLMRequest] = field(default_factory=list)

    def model_for(self, req: LLMRequest) -> str:
        return f"{self.name}-model"

    def call(self, req: LLMRequest) -> LLMResult:
        self.calls.append(req)
        outcome = self.script.pop(0) if self.script else OK
        if isinstance(outcome, Exception):
            raise outcome
        return LLMResult(parsed=outcome, provider=self.name, model=self.model_for(req),
                         input_tokens=1000, output_tokens=100)  # fmt: skip


def _router(gemini: Scripted, openrouter: Scripted, **kw: Any) -> LLMRouter:
    return LLMRouter([gemini, openrouter], sleep=lambda _: None, **kw)


@pytest.mark.parametrize(
    ("gemini_script", "gemini_calls", "used"),
    [
        ([OK], 1, "gemini"),
        ([ProviderRetryable("5xx"), OK], 2, "gemini"),  # one quick retry
        ([ProviderRetryable("5xx"), ProviderRetryable("5xx")], 2, "openrouter"),
        ([ProviderRateLimited("429")], 1, "openrouter"),  # no retry on 429
        ([ProviderBlocked("safety")], 1, "openrouter"),
        ([ProviderBadOutput("total: bad"), OK], 2, "gemini"),  # repair retry
        ([ProviderBadOutput("x"), ProviderBadOutput("x")], 2, "openrouter"),
    ],
)
def test_fallback_table(gemini_script: list[Any], gemini_calls: int, used: str) -> None:
    gemini, openrouter = Scripted("gemini", gemini_script), Scripted("openrouter", [])
    result = _router(gemini, openrouter).call(REQ)
    assert result.provider == used
    assert len(gemini.calls) == gemini_calls
    assert len(openrouter.calls) == (1 if used == "openrouter" else 0)


def test_repair_retry_sends_the_validation_errors_back() -> None:
    gemini = Scripted("gemini", [ProviderBadOutput("total.value: Input should be a string"), OK])
    _router(gemini, Scripted("openrouter", [])).call(REQ)
    assert gemini.calls[0].repair_hint is None
    assert "Input should be a string" in gemini.calls[1].full_user_content()


def test_config_errors_are_never_hidden_by_a_fallback() -> None:
    gemini, openrouter = (
        Scripted("gemini", [ProviderConfigError("401")]),
        Scripted("openrouter", []),
    )
    with pytest.raises(ProviderConfigError):
        _router(gemini, openrouter).call(REQ)
    assert openrouter.calls == []


def test_both_down_raises_retryable_for_celery() -> None:
    down = [ProviderRetryable("timeout")] * 2
    with pytest.raises(ProviderRetryable):
        _router(Scripted("gemini", list(down)), Scripted("openrouter", list(down))).call(REQ)


def test_every_attempt_is_reported_without_content() -> None:
    events: list[dict[str, Any]] = []
    gemini = Scripted("gemini", [ProviderRateLimited("429")])
    _router(gemini, Scripted("openrouter", [])).call(REQ, CallContext(on_attempt=events.append))
    assert [(e["provider"], e["outcome"]) for e in events] == [
        ("gemini", "rate_limited"), ("openrouter", "ok"),
    ]  # fmt: skip
    assert all("<document>" not in str(e) for e in events)


def test_parse_output_hint_never_echoes_content() -> None:
    with pytest.raises(ProviderBadOutput) as exc:
        parse_output(SegmentDecision, '{"starts_new_invoice": "SECRET-INVOICE-TEXT"}')
    assert "SECRET" not in exc.value.hint and "starts_new_invoice" in exc.value.hint
    with pytest.raises(ProviderBlocked):
        parse_output(SegmentDecision, "  ")


# --- circuit breaker ----------------------------------------------------------------------


def test_circuit_opens_after_5_failures_then_probes() -> None:
    redis = fakeredis.FakeRedis(decode_responses=True)
    circuit = CircuitBreaker(redis, "gemini")
    for _ in range(4):
        circuit.record_failure()
    assert circuit.allow()
    circuit.record_failure()
    assert not circuit.allow()  # open: skip Gemini
    redis.delete(circuit.open_key)  # the 180 s cooldown passes
    assert circuit.allow()  # half-open: this caller is the probe
    assert not circuit.allow()  # ...and the only one
    circuit.record_failure()  # the probe failed
    assert not circuit.allow()
    redis.delete(circuit.open_key)
    assert circuit.allow()
    circuit.record_success()  # the probe worked
    assert circuit.allow() and circuit.allow()


def test_open_circuit_sends_traffic_straight_to_the_fallback() -> None:
    redis = fakeredis.FakeRedis(decode_responses=True)
    gemini, openrouter = (
        Scripted("gemini", [ProviderRetryable("x")] * 10),
        Scripted("openrouter", []),
    )
    circuits = {"gemini": CircuitBreaker(redis, "gemini", threshold=2)}
    router = _router(gemini, openrouter, circuits=circuits)
    router.call(REQ)  # 2 failed attempts (retry included) count once
    router.call(REQ)
    calls_when_opened = len(gemini.calls)
    assert router.call(REQ).provider == "openrouter"
    assert len(gemini.calls) == calls_when_opened  # skipped, no timeout wasted


# --- budget -------------------------------------------------------------------------------

PRICES = [
    PriceEntry(model="gemini-model", effective_from=date(2026, 1, 1),
               input_per_m=Decimal("0.75"), output_per_m=Decimal("3.75")),
    PriceEntry(model="gemini-model", effective_from=date(2027, 1, 1),
               input_per_m=Decimal("1.50"), output_per_m=Decimal("7.50")),
]  # fmt: skip


def test_dated_prices() -> None:
    assert price_for(PRICES, "gemini-model", date(2026, 12, 31)).input_per_m == Decimal("0.75")  # type: ignore[union-attr]
    assert price_for(PRICES, "gemini-model", date(2027, 1, 1)).input_per_m == Decimal("1.50")  # type: ignore[union-attr]
    assert price_for(PRICES, "other", date(2027, 1, 1)) is None


def test_budget_counts_micro_dollars_and_caps_the_day(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = fakeredis.FakeRedis(decode_responses=True)
    settings = make_settings(llm_price_table=PRICES, llm_daily_budget_usd=Decimal("0.001"))
    guard = BudgetGuard(redis, settings)
    monkeypatch.setattr(BudgetGuard, "today", staticmethod(lambda: date(2026, 12, 9)))
    result = LLMResult(parsed=OK, provider="gemini", model="gemini-model",
                       input_tokens=1000, output_tokens=100)  # fmt: skip
    assert guard.record(None, None, result) == 1000 * 0.75 + 100 * 3.75  # 1125 micro-USD
    assert guard.daily_exhausted()  # 1125 >= 1000
    monkeypatch.setattr(BudgetGuard, "today", staticmethod(lambda: date(2027, 1, 1)))
    assert not guard.daily_exhausted()  # a new day, and the 2027 price applies
    assert guard.record(None, None, result) == 1000 * 1.5 + 100 * 7.5


def test_per_document_call_budget(make_settings: Callable[..., Settings]) -> None:
    redis = fakeredis.FakeRedis(decode_responses=True)
    guard = BudgetGuard(redis, make_settings())
    doc = uuid4()
    gemini = Scripted("gemini", [])
    router = LLMRouter([gemini], budget=guard)
    ctx = CallContext(document_id=doc, run_no=1, segments=1)  # 3 x 1 + 10 = 13 calls
    for _ in range(13):
        router.call(REQ, ctx)
    with pytest.raises(BudgetExceeded):
        router.call(REQ, ctx)
    router.call(REQ, CallContext(document_id=doc, run_no=2, segments=1))  # a new run, new budget
