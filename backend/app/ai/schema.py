"""LLM contracts. Pydantic is the real check on every response from every provider.

`provider_schema` derives the JSON schema sent to providers: constraint keywords some providers
reject or ignore are removed, `$defs` are inlined, every object is closed and every property is
required (OpenAI-style strict mode). `model_validate_json` still applies the full rules below.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Confidence = Literal["high", "medium", "low"]
Short = Field(default=None, max_length=500)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Strict):
    page: int | None = Field(default=None, ge=1, le=100_000)  # 1-based page in the document
    text: str | None = Field(default=None, max_length=500)  # exactly as printed


class TextField(_Strict):
    value: str | None = Short
    evidence: Evidence | None = None
    confidence: Confidence = "low"


class AmountField(_Strict):
    value: str | None = Field(default=None, max_length=40)  # plain decimal, e.g. "1234.56"
    evidence: Evidence | None = None  # printed form, e.g. "1.234,56 €"
    confidence: Confidence = "low"


class LineItem(_Strict):
    description: str | None = Short
    quantity: str | None = Field(default=None, max_length=40)
    unit_price: str | None = Field(default=None, max_length=40)
    amount: str | None = Field(default=None, max_length=40)
    page: int | None = Field(default=None, ge=1, le=100_000)


class InvoiceExtraction(_Strict):
    invoice_number: TextField
    invoice_date: TextField  # ISO 8601 date or null
    supplier_name: TextField
    customer_name: TextField
    subtotal: AmountField
    tax: AmountField
    total: AmountField
    currency: TextField  # ISO 4217 or null
    line_items: list[LineItem] = Field(default_factory=list, max_length=500)
    document_issues: list[str] = Field(default_factory=list, max_length=20)


TEXT_FIELDS = ("invoice_number", "invoice_date", "supplier_name", "customer_name", "currency")
AMOUNT_FIELDS = ("subtotal", "tax", "total")
FIELDS = TEXT_FIELDS[:4] + AMOUNT_FIELDS + ("currency",)


class SegmentDecision(_Strict):
    starts_new_invoice: bool
    invoice_number_seen: str | None = Field(default=None, max_length=100)
    page_x_of_y: str | None = Field(default=None, max_length=20)


class ColumnMapping(_Strict):
    """For each invoice field, the ledger header holding it (exactly as given), or null."""

    invoice_number: str | None = Field(default=None, max_length=200)
    invoice_date: str | None = Field(default=None, max_length=200)
    supplier_name: str | None = Field(default=None, max_length=200)
    customer_name: str | None = Field(default=None, max_length=200)
    subtotal: str | None = Field(default=None, max_length=200)
    tax: str | None = Field(default=None, max_length=200)
    total: str | None = Field(default=None, max_length=200)
    currency: str | None = Field(default=None, max_length=200)


_DROP = frozenset({
    "title", "default", "description", "minLength", "maxLength", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "pattern", "minItems", "maxItems", "format",
})  # fmt: skip


def provider_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """The JSON schema sent to providers: inlined, closed, all-required, no constraint keywords."""
    raw = model_cls.model_json_schema()
    defs: dict[str, Any] = raw.pop("$defs", {})

    def clean(node: Any) -> Any:
        if isinstance(node, list):
            return [clean(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return clean(defs[node["$ref"].rsplit("/", 1)[-1]])
        out = {k: clean(v) for k, v in node.items() if k not in _DROP}
        if isinstance(node.get("properties"), dict):  # field names, not keywords: keep them all
            out["properties"] = {name: clean(v) for name, v in node["properties"].items()}
        if out.get("type") == "object" and "properties" in out:
            out["additionalProperties"] = False
            out["required"] = list(out["properties"])
        return out

    result: dict[str, Any] = clean(raw)
    return result
