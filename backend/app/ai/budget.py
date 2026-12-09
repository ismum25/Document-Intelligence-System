"""Cost guard: a per-document call/token budget and a daily spend cap (dated prices).

Spend is counted in micro-dollars: USD per million tokens x tokens = micro-dollars, exactly.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

import structlog
from redis import Redis

from app.ai.providers.base import LLMResult
from app.core.config import PriceEntry, Settings
from app.core.errors import AppError, ErrorCode

log = structlog.get_logger(__name__)

DOC_KEY_TTL_S = 7 * 86_400
DAY_KEY_TTL_S = 3 * 86_400


class BudgetExceeded(AppError):
    def __init__(self, detail: str) -> None:
        super().__init__(ErrorCode.BUDGET_EXCEEDED, 429, detail)


def price_for(table: list[PriceEntry], model: str, day: date) -> PriceEntry | None:
    """The newest entry for `model` already in effect on `day`."""
    entries = [p for p in table if p.model == model and p.effective_from <= day]
    return max(entries, key=lambda p: p.effective_from) if entries else None


class BudgetGuard:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings

    @staticmethod
    def today() -> date:
        return datetime.now(UTC).date()

    def _doc_key(self, document_id: UUID, run_no: int) -> str:
        return f"llm_doc:{document_id}:{run_no}"

    def allow(self, document_id: UUID, run_no: int, segments: int) -> None:
        """BUDGET_EXCEEDED once a document used 3 x segments + 10 calls or its token ceiling."""
        used = cast(dict[str, str], self.redis.hgetall(self._doc_key(document_id, run_no)))
        calls = int(used.get("calls", 0))
        tokens = int(used.get("tokens", 0))
        max_calls = 3 * max(1, segments) + 10
        if calls >= max_calls or tokens >= self.settings.llm_max_tokens_per_document:
            log.warning("budget.document_exceeded", calls=calls, tokens=tokens, max_calls=max_calls)
            raise BudgetExceeded("This document used its LLM budget; review it by hand")

    def count_call(self, document_id: UUID, run_no: int) -> None:
        key = self._doc_key(document_id, run_no)
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.hincrby(key, "calls", 1)
            pipe.expire(key, DOC_KEY_TTL_S)
            pipe.execute()

    def record(self, document_id: UUID | None, run_no: int | None, result: LLMResult) -> int:
        """Add the result's tokens to the document and its cost to today's spend (micro-USD)."""
        tokens = result.input_tokens + result.output_tokens
        if document_id is not None and run_no is not None:
            key = self._doc_key(document_id, run_no)
            with self.redis.pipeline(transaction=True) as pipe:
                pipe.hincrby(key, "tokens", tokens)
                pipe.expire(key, DOC_KEY_TTL_S)
                pipe.execute()
        price = price_for(self.settings.llm_price_table, result.model, self.today())
        if price is None:
            log.debug("budget.no_price", model=result.model)
            return 0
        micro = int(
            result.input_tokens * price.input_per_m + result.output_tokens * price.output_per_m
        )
        day_key = f"llm_spend:{self.today().isoformat()}"
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.incrby(day_key, micro)
            pipe.expire(day_key, DAY_KEY_TTL_S)
            total, _ = pipe.execute()
        if int(total) >= self._daily_cap() and int(total) - micro < self._daily_cap():
            log.error("budget.daily_cap_reached", spent_usd=str(Decimal(int(total)) / 10**6))
        return micro

    def _daily_cap(self) -> int:
        return int(self.settings.llm_daily_budget_usd * 10**6)

    def daily_exhausted(self) -> bool:
        spent = cast(str | None, self.redis.get(f"llm_spend:{self.today().isoformat()}"))
        return int(spent or 0) >= self._daily_cap()

    @staticmethod
    def seconds_until_tomorrow() -> int:
        now = datetime.now(UTC)
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
        return max(60, int((tomorrow - now).total_seconds()))
