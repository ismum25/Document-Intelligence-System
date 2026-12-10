"""normalize: table cases plus hypothesis round-trips through locale-formatted amounts."""

from datetime import date
from decimal import Decimal

import pytest
from babel.numbers import format_decimal
from hypothesis import given
from hypothesis import strategies as st

from app.ai.normalize import (
    amount_candidates,
    currency_precision,
    normalize_currency,
    normalize_invoice_number,
    normalize_supplier,
    parse_amount,
    parse_date,
    to_decimal,
)


@pytest.mark.parametrize(
    ("raw", "locale", "expected"),
    [
        ("1,234.56", None, "1234.56"),
        ("1.234,56", None, "1234.56"),
        ("1 234,56", None, "1234.56"),
        ("1 234,56 €", None, "1234.56"),
        ("1'234.50", None, "1234.50"),
        ("(123.45)", None, "-123.45"),
        ("− 5.00", None, "-5.00"),
        ("5.00-", None, "-5.00"),
        ("USD 260.00", None, "260.00"),
        ("EUR 1.190,00", None, "1190.00"),
        ("12,5", None, "12.5"),
        ("0.125", None, "0.125"),
        ("1,234,567", None, "1234567"),
        ("1,234", "de_DE", "1.234"),
        ("1,234", "en_US", "1234"),
        ("1.234", "de_DE", "1234"),
        ("₹1,23,456.50", None, "123456.50"),  # Indian grouping
        ("12,34,56,789.00", None, "123456789.00"),
    ],
)
def test_parse_amount(raw: str, locale: str | None, expected: str) -> None:
    assert parse_amount(raw, locale) == Decimal(expected)


@pytest.mark.parametrize("raw", ["1,234", "1.234", "abc", "", "1.2.3,4", "12 34", "1-2", None])
def test_ambiguous_or_junk_amounts_are_none(raw: str | None) -> None:
    assert parse_amount(raw) is None


amounts = st.decimals(
    min_value=Decimal("-99999999.99"), max_value=Decimal("99999999.99"), places=2,
    allow_nan=False, allow_infinity=False,
)  # fmt: skip


@given(amounts, st.sampled_from(["en_US", "en_GB", "de_DE", "fr_FR", "de_CH", "es_ES", "en_IN"]))
def test_locale_formatted_amounts_round_trip(value: Decimal, locale: str) -> None:
    printed = format_decimal(value, format="#,##0.00", locale=locale)
    assert parse_amount(printed, locale) == value


@given(amounts)
def test_plain_model_decimals_round_trip(value: Decimal) -> None:
    assert to_decimal(format(value, "f")) == value


@given(amounts)
def test_amount_candidates_contain_the_printed_value(value: Decimal) -> None:
    for locale in ("en_US", "de_DE"):
        printed = format_decimal(value, format="#,##0.00", locale=locale)
        assert value in amount_candidates(f"VAT 20%   Total due: {printed} EUR")


def test_parse_date() -> None:
    assert parse_date("2026-03-14") == date(2026, 3, 14)
    assert parse_date("14 March 2026") == date(2026, 3, 14)
    assert parse_date("March 14, 2026") == date(2026, 3, 14)
    assert parse_date("25/12/2025") == date(2025, 12, 25)  # 25 can only be a day
    assert parse_date("03/04/2025") is None  # March or April: refuse to guess
    assert parse_date("03/04/2025", "en_US") == date(2025, 3, 4)
    assert parse_date("03/04/2025", "de_DE") == date(2025, 4, 3)
    assert parse_date("2026-02-30") is None
    assert parse_date("not a date") is None


@given(st.dates(min_value=date(2000, 1, 1), max_value=date(2099, 12, 31)))
def test_iso_dates_round_trip(value: date) -> None:
    assert parse_date(value.isoformat()) == value


def test_normalize_currency() -> None:
    assert normalize_currency("€") == "EUR"
    assert normalize_currency("TOTAL USD 260") == "USD"
    assert normalize_currency("gbp") == "GBP"
    assert normalize_currency("$") is None  # USD, CAD, AUD, ...
    assert normalize_currency("$", "CA") == "CAD"
    assert normalize_currency("US$") == "USD"
    assert normalize_currency("¥") is None and normalize_currency("¥", "JP") == "JPY"
    assert currency_precision("JPY") == 0 and currency_precision("KWD") == 3
    assert currency_precision(None) == 2


def test_supplier_and_number_normalization() -> None:
    assert normalize_supplier("ACME Supplies, Inc.") == normalize_supplier("Acme Supplies Inc")
    assert normalize_supplier("Müller & Söhne GmbH") == "muller and sohne"
    assert normalize_supplier("Globex S.A.R.L.") == "globex"
    assert normalize_supplier(None) == ""
    assert normalize_invoice_number("inv-2026/001") == "INV2026001"
