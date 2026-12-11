"""Ground truth for the eval set: the same fields as InvoiceExtraction, values only.

Values are what is *printed* (a wrong total stays wrong; a missing tax line is null), already
in normal form: plain decimals, ISO dates, ISO 4217 codes.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Split = Literal["tuning", "heldout", "real"]
Variant = Literal["digital", "scanned", "photo", "multi", "ledger", "broken", "stress"]


class LineLabel(BaseModel):
    description: str
    quantity: str | None = None
    unit_price: str | None = None
    amount: str


class InvoiceLabel(BaseModel):
    invoice_number: str | None
    invoice_date: str | None
    supplier_name: str | None
    customer_name: str | None
    subtotal: str | None
    tax: str | None
    total: str | None
    currency: str | None
    line_items: list[LineLabel] = Field(default_factory=list)
    page_start: int = 1
    page_end: int = 1
    sheet_row: int | None = None  # ledger rows
    # Other printed values that are equally right (a trading name and a legal name, or null
    # for a placeholder customer such as "Consumidor final").
    aliases: dict[str, list[str | None]] = Field(default_factory=dict)


class FileLabel(BaseModel):
    file: str
    kind: Literal["pdf", "image", "xlsx", "xls", "csv"]
    split: Split
    variant: Variant
    template: str | None = None
    locale: str | None = None
    batch: int = 0  # files of one batch are uploaded together (ledger reconciliation)
    invoices: list[InvoiceLabel] = Field(default_factory=list)
    # rule codes the file should raise (on any of its invoices)
    expected_issues: list[str] = Field(default_factory=list)
    expect_error_code: str | None = None  # broken files: the failure the pipeline should report


class Manifest(BaseModel):
    seed: int
    count: int
    heldout_templates: list[str]
    files: list[FileLabel]


FIELDS = (
    "invoice_number", "invoice_date", "supplier_name", "customer_name",
    "subtotal", "tax", "total", "currency",
)  # fmt: skip
