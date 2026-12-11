"""Real Gemini and OpenRouter calls (`make test-live`): the request shape, the structured-output
schema and the error mapping against the live APIs. Skipped without keys. Synthetic data only.
"""

import os

import pytest
from pydantic import SecretStr

from app.ai.grounding import check_all
from app.ai.prompts import build_user_content, load_prompt
from app.ai.providers.base import LLMRequest
from app.ai.schema import InvoiceExtraction, SegmentDecision
from app.pipeline.layout import render_for_llm

pytestmark = pytest.mark.live

PAGE = """Northwind Traders Ltd
INVOICE
Invoice No: NW-7731        Date: 2026-03-14
Bill to: Contoso GmbH
Consulting services    2    500.00    1,000.00
Subtotal               1,000.00
VAT 20%                  200.00
Total due          GBP 1,200.00"""


def _request(small: bool = False) -> LLMRequest:
    text = render_for_llm([(1, PAGE.splitlines())])
    content = build_user_content(text)
    if small:
        prompt = load_prompt("segment_v1").text
        return LLMRequest(system=prompt, user_content=content, schema_model=SegmentDecision,
                          purpose="segment", small=True, max_output_tokens=512)  # fmt: skip
    prompt = load_prompt("extract_v2").text
    return LLMRequest(system=prompt, user_content=content, schema_model=InvoiceExtraction,
                      purpose="extract", timeout_s=60)  # fmt: skip


def _check(ex: object) -> None:
    assert isinstance(ex, InvoiceExtraction)
    assert ex.invoice_number.value == "NW-7731"
    assert ex.total.value is not None and ex.total.value.replace(",", "") in ("1200.00", "1200")
    assert ex.currency.value == "GBP"
    assert check_all(ex, {1: PAGE}, range(1, 2)) == []  # quoted evidence is really on the page


@pytest.mark.skipif(not os.environ.get("GEMINI_API_KEY"), reason="GEMINI_API_KEY not set")
def test_gemini_extracts_with_evidence() -> None:
    from app.ai.providers.gemini import GeminiProvider

    provider = GeminiProvider(
        SecretStr(os.environ["GEMINI_API_KEY"]),
        os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
        os.environ.get("GEMINI_SMALL_MODEL", "gemini-3.5-flash-lite"),
        os.environ.get("GEMINI_THINKING_LEVEL", "low"),
    )
    result = provider.call(_request())
    _check(result.parsed)
    assert result.input_tokens > 0 and result.output_tokens > 0
    assert isinstance(provider.call(_request(small=True)).parsed, SegmentDecision)


@pytest.mark.skipif(not os.environ.get("OPENROUTER_API_KEY"), reason="OPENROUTER_API_KEY not set")
def test_openrouter_extracts_with_evidence() -> None:
    from app.ai.providers.openrouter import OpenRouterProvider

    provider = OpenRouterProvider(
        SecretStr(os.environ["OPENROUTER_API_KEY"]),
        os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini"),
    )
    result = provider.call(_request())
    _check(result.parsed)
    assert result.input_tokens > 0
