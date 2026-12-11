"""Segmentation heuristics, ledger column mapping and provider error mapping (no network)."""

from typing import Any

import fakeredis
import httpx
import openai
import pytest
from google.genai import errors as genai_errors
from pydantic import SecretStr

from app.ai.column_mapping import by_synonyms, map_columns
from app.ai.providers.base import (
    LLMRequest,
    LLMResult,
    ProviderBadOutput,
    ProviderBlocked,
    ProviderConfigError,
    ProviderRateLimited,
    ProviderRetryable,
)
from app.ai.providers.gemini import GeminiProvider
from app.ai.providers.openrouter import OpenRouterProvider
from app.ai.router import LLMRouter
from app.ai.schema import ColumnMapping, SegmentDecision
from app.pipeline.segment import boundary, features, ledger_rows, split

INV = "ACME GmbH\nINVOICE\nInvoice No: {n}\nDate: 2026-03-14\n"
TOTALS = "Subtotal 100.00\nVAT 19.00\nTotal 119.00 EUR\n"


def _never(i: int) -> bool:
    raise AssertionError(f"no tie-break expected (page index {i})")


def test_page_markers_and_numbers_decide() -> None:
    pages = [
        (1, INV.format(n="INV-1") + "Page 1 of 2"),
        (2, "Widgets 100.00\n" + TOTALS + "Page 2 of 2"),
        (3, INV.format(n="INV-2") + TOTALS),
        (4, INV.format(n="INV-3") + TOTALS),  # different number on consecutive pages
    ]
    assert split(pages, _never) == [(1, 2), (3, 3), (4, 4)]


def test_unsure_boundaries_go_to_the_tiebreaker() -> None:
    asked: list[int] = []

    def decide(i: int) -> bool:
        asked.append(i)
        return False

    pages = [(1, "Letterhead\nWidgets 10.00\n"), (2, "INVOICE\nmore widgets\n" + TOTALS)]
    assert split(pages, decide) == [(1, 2)]
    assert asked == [1]
    assert boundary(features("x"), features("y")) is False  # nothing suggests a new invoice
    assert split([], _never) == []


def test_ledger_rows_and_synonym_mapping() -> None:
    header = ["Rechnungsnr", "Datum", "Lieferant", "Betrag", "Währung", "Notiz"]
    mapping = by_synonyms(header)
    found = (mapping.invoice_number, mapping.invoice_date, mapping.supplier_name, mapping.total)
    assert found == ("Rechnungsnr", "Datum", "Lieferant", "Betrag")
    assert mapping.currency == "Währung"
    layout = {"header": header, "rows": [
        [2, "RE-1001", "14.03.2026", "Müller & Söhne GmbH", "1.190,00", "EUR", ""],
        [3, "", "", "", "", "", "a note row"],
        [4, "RE-1002", "15.03.2026", "Bäckerei Größe", "59,50 €", "EUR", ""],
    ]}  # fmt: skip
    rows = ledger_rows(1, "CSV", layout, mapping)
    assert [r.sheet_row for r in rows] == [2, 4]
    first = rows[0].extraction
    assert (first.total.value, first.invoice_date.value, first.currency.value) == (
        "1190.00", "2026-03-14", "EUR",
    )  # fmt: skip
    assert first.total.evidence is not None and first.total.evidence.text == "CSV!D2: 1.190,00"


class _Columns:
    name = "fake"

    def __init__(self) -> None:
        self.calls = 0

    def model_for(self, req: LLMRequest) -> str:
        return "m"

    def call(self, req: LLMRequest) -> LLMResult:
        self.calls += 1
        assert "a note" not in req.user_content or req.user_content.count("Row ") <= 5
        return LLMResult(ColumnMapping(invoice_number="Ref", total="Gross", supplier_name="Notiz"),
                         "fake", "m")  # fmt: skip


def test_llm_fills_only_unmapped_columns_and_is_cached() -> None:
    provider = _Columns()
    router = LLMRouter([provider])
    redis = fakeredis.FakeRedis(decode_responses=True)
    headers = ["Ref", "Gross", "Supplier", "Notiz"]
    rows = [["A-1", "10.00", "Acme", "x"]] * 9
    mapping = map_columns(headers, rows, router, redis)
    assert (mapping.invoice_number, mapping.total, mapping.supplier_name) == (
        "Ref",
        "Gross",
        "Supplier",
    )
    map_columns(list(reversed(headers)), rows, router, redis)  # same layout, other order
    assert provider.calls == 1


# --- provider error mapping (SDK clients replaced by stubs; nothing leaves the machine) ---

REQ = LLMRequest(system="s", user_content="u", schema_model=SegmentDecision, purpose="segment")


class _GeminiModels:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome

    def generate_content(self, **_: Any) -> Any:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _gemini(outcome: Any) -> GeminiProvider:
    client: Any = type("C", (), {"models": _GeminiModels(outcome)})()
    return GeminiProvider(SecretStr("k"), "big", "small", client=client)


@pytest.mark.parametrize(
    ("code", "expected"),
    [(429, ProviderRateLimited), (401, ProviderConfigError), (400, ProviderConfigError),
     (503, ProviderRetryable), (500, ProviderRetryable)],
)  # fmt: skip
def test_gemini_status_mapping(code: int, expected: type[Exception]) -> None:
    with pytest.raises(expected):
        _gemini(genai_errors.APIError(code, {"error": {"message": "x"}})).call(REQ)


def test_gemini_timeouts_blocks_and_truncation() -> None:
    with pytest.raises(ProviderRetryable):
        _gemini(httpx.ReadTimeout("slow")).call(REQ)
    from google.genai import types

    def response(finish: str, text: str = '{"starts_new_invoice": true}') -> Any:
        return types.GenerateContentResponse(
            candidates=[types.Candidate(
                finish_reason=types.FinishReason(finish),
                content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
            )],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=10, candidates_token_count=5, thoughts_token_count=3),
        )  # fmt: skip

    with pytest.raises(ProviderBlocked):
        _gemini(response("SAFETY")).call(REQ)
    with pytest.raises(ProviderBadOutput):
        _gemini(response("MAX_TOKENS")).call(REQ)
    result = _gemini(response("STOP")).call(REQ)
    assert result.parsed == SegmentDecision(starts_new_invoice=True)
    assert (result.input_tokens, result.output_tokens, result.model) == (10, 8, "big")


def _openrouter(outcome: Any) -> OpenRouterProvider:
    completions = _GeminiModels(outcome)
    completions.create = completions.generate_content  # type: ignore[attr-defined]
    client: Any = type("C", (), {"chat": type("Ch", (), {"completions": completions})()})()
    return OpenRouterProvider(SecretStr("k"), "vendor/model", client=client)


def _status_error(code: int) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(code, request=request)
    cls = {429: openai.RateLimitError, 401: openai.AuthenticationError}.get(
        code, openai.APIStatusError
    )
    return cls("x", response=response, body=None)


@pytest.mark.parametrize(
    ("error", "expected"),
    [(_status_error(429), ProviderRateLimited), (_status_error(401), ProviderConfigError),
     (_status_error(402), ProviderConfigError), (_status_error(502), ProviderRetryable),
     (openai.APITimeoutError(httpx.Request("POST", "https://x")), ProviderRetryable)],
)  # fmt: skip
def test_openrouter_error_mapping(error: Exception, expected: type[Exception]) -> None:
    with pytest.raises(expected):
        _openrouter(error).call(REQ)


def test_portuguese_receipts_split_by_number() -> None:
    first = (
        "100% ACORES\nAna & Fernando Freixo, Lda\nFATURA SIMPLIFICADA\n"
        "Fatura Simplificada Nr: FS 102/00049191\nTOTAL 9,98"
    )
    second = (
        "HIPER CHINA\nSaltiglobo Lda\nFatura Simplificada Nr: FS 102/00049200\nTotal: 5.00Euros"
    )
    assert features(first).title and features(first).numbers == {"FS10200049191"}
    assert boundary(features(first), features(second)) is True
