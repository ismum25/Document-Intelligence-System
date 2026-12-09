"""Deterministic normalization: amounts, dates, currencies, supplier names, invoice numbers.

Pure functions. On ambiguous input they return None rather than guess: `1,234` with no locale
could be 1234 or 1.234; `03/04/2025` could be March or April; `$` could be five currencies.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import cache

import dateparser
from babel import Locale, UnknownLocaleError
from babel.dates import get_date_format
from babel.numbers import get_currency_precision, get_decimal_symbol, list_currencies

_PLAIN = re.compile(r"^-?\d+(\.\d+)?$")
_GROUP_CHARS = "    '’"  # spaces (incl. NBSP/thin) and apostrophes group digits
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMERIC_DATE = re.compile(r"^(\d{1,4})[./\-](\d{1,2})[./\-](\d{1,4})$")
_SYMBOLS = {
    "€": "EUR", "£": "GBP", "₹": "INR", "₩": "KRW", "₺": "TRY", "₽": "RUB", "₪": "ILS",
    "₫": "VND", "₱": "PHP", "฿": "THB", "₦": "NGN", "₴": "UAH", "zł": "PLN", "kč": "CZK",
    "us$": "USD", "c$": "CAD", "a$": "AUD", "nz$": "NZD", "s$": "SGD", "hk$": "HKD",
    "r$": "BRL", "fr.": "CHF", "chf": "CHF", "rs": "INR", "rs.": "INR",
}  # fmt: skip
_DOLLAR_COUNTRIES = {
    "US": "USD", "CA": "CAD", "AU": "AUD", "NZ": "NZD", "SG": "SGD", "HK": "HKD", "MX": "MXN",
    "TW": "TWD",
}  # fmt: skip
_YEN_COUNTRIES = {"JP": "JPY", "CN": "CNY"}
_LEGAL_SUFFIXES = (
    "ltd", "limited", "llc", "inc", "incorporated", "corp", "corporation", "co", "company",
    "gmbh", "ag", "kg", "ug", "sa", "sas", "sarl", "srl", "spa", "bv", "nv", "pvt", "plc",
    "pty", "oy", "ab", "as", "aps", "kft", "sro", "doo",
)  # fmt: skip


@cache
def _iso_currencies() -> frozenset[str]:
    return frozenset(list_currencies())


def to_decimal(value: str | None) -> Decimal | None:
    """A model's normalized amount ("1234.56"); falls back to `parse_amount` for anything else."""
    if value is None:
        return None
    text = value.strip()
    if _PLAIN.fullmatch(text):
        return Decimal(text)
    return parse_amount(text)


def _decimal_symbol(locale_hint: str | None) -> str | None:
    if not locale_hint:
        return None
    try:
        return str(get_decimal_symbol(Locale.parse(locale_hint.replace("-", "_"))))
    except (UnknownLocaleError, ValueError):
        return None


def parse_amount(raw: str | None, locale_hint: str | None = None) -> Decimal | None:
    """Printed amount -> Decimal. Handles 1,234.56 / 1.234,56 / 1 234,56 / 1'234.56, (123.45)
    and trailing or U+2212 minus signs, currency symbols and codes. None when ambiguous."""
    if raw is None:
        return None
    text = unicodedata.normalize("NFKC", raw).strip().replace("−", "-")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    text = re.sub(r"[^\d.,\-" + re.escape(_GROUP_CHARS) + "]", "", text).strip(_GROUP_CHARS)
    if text.endswith("-"):
        negative, text = True, text[:-1]
    if text.startswith("-"):
        negative, text = True, text[1:]
    text = text.strip(_GROUP_CHARS)  # "- 5.00": the sign may stand apart from the digits
    if not text or "-" in text or not any(c.isdigit() for c in text):
        return None
    for ch in _GROUP_CHARS:
        if ch in text:
            ungrouped = _ungroup(text, ch)
            if ungrouped is None:
                return None
            text = ungrouped
    number = _resolve_separators(text, _decimal_symbol(locale_hint))
    if number is None:
        return None
    try:
        value = Decimal(number)
    except InvalidOperation:
        return None
    return -value if negative else value


def _ungroup(text: str, sep: str) -> str | None:
    """Remove a space/apostrophe group separator; every group after the first has 3 digits."""
    head, *groups = text.split(sep)
    groups = [g for g in groups if g != ""]
    if not groups:
        return head
    last = groups[-1]
    body = [*groups[:-1], re.split(r"[.,]", last, maxsplit=1)[0]]
    if not head.isdigit() or any(len(g) != 3 or not g.isdigit() for g in body):
        return None
    return head + "".join(groups)


def _resolve_separators(text: str, decimal_symbol: str | None) -> str | None:
    dots, commas = text.count("."), text.count(",")
    if dots and commas:
        decimal = "." if text.rfind(".") > text.rfind(",") else ","
        group = "," if decimal == "." else "."
        integer, _, fraction = text.rpartition(decimal)
        if text.count(decimal) != 1 or not _valid_grouping(integer, group):
            return None
        return integer.replace(group, "") + "." + fraction
    sep = "." if dots else "," if commas else None
    if sep is None:
        return text
    integer, _, fraction = text.rpartition(sep)
    if text.count(sep) > 1:  # 1,234,567 or 1.234.567: only grouping
        return text.replace(sep, "") if _valid_grouping(text, sep) else None
    if len(fraction) != 3 or not integer or integer == "0":
        return integer + "." + fraction if fraction.isdigit() else None
    # One separator before exactly three digits: 1,234 / 1.234 is ambiguous without a locale.
    if decimal_symbol is None:
        return None
    return integer + "." + fraction if sep == decimal_symbol else integer + fraction


def _valid_grouping(number: str, group: str) -> bool:
    """`1,234,567` (a 1-3 digit head, then groups of 3) or Indian `12,34,567` (groups of 2,
    then a last group of 3)."""
    head, *groups = number.split(group)
    if not head.isdigit() or not all(g.isdigit() for g in groups):
        return False
    if not groups:
        return True
    western = len(head) <= 3 and all(len(g) == 3 for g in groups)
    indian = len(head) <= 2 and len(groups[-1]) == 3 and all(len(g) == 2 for g in groups[:-1])
    return western or indian


_AMOUNT_TOKEN = re.compile(r"[(\-\u2212]?\d(?:[\d.,']*\d)?\)?-?")
_SPACED_AMOUNT = re.compile(r"\d{1,3}(?:[ \u00a0\u202f\u2009]\d{3})+(?:[.,]\d+)?")


def amount_candidates(text: str, locale_hint: str | None = None) -> set[Decimal]:
    """Every amount a printed snippet could contain, e.g. `VAT 20%  200.00` -> {20, 200.00}.

    Used for grounding: the extracted value must be one of them. Ambiguous tokens contribute
    both readings, so `1,234` matches 1234 and 1.234.
    """
    found: set[Decimal] = set()
    tokens = _AMOUNT_TOKEN.findall(text) + _SPACED_AMOUNT.findall(text)
    for token in tokens:
        for hint in (locale_hint, "en_US", "de_DE"):
            value = parse_amount(token, hint)
            if value is not None:
                found.add(value)
    return found


@cache
def _date_order(locale_hint: str) -> str | None:
    try:
        pattern = str(get_date_format("short", Locale.parse(locale_hint.replace("-", "_"))).pattern)
    except (UnknownLocaleError, ValueError):
        return None
    order = "".join(c for c in pattern.lower() if c in "dmy")
    letters = "".join(dict.fromkeys(order))  # first occurrence of each, e.g. "mdy"
    return letters.upper() if len(letters) == 3 else None


def parse_date(raw: str | None, locale_hint: str | None = None) -> date | None:
    """Printed or ISO date -> date. All-numeric day/month dates need a locale to be read."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if _ISO_DATE.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    order = _date_order(locale_hint) if locale_hint else None
    numeric = _NUMERIC_DATE.fullmatch(text)
    if numeric:
        a, b, c = (int(x) for x in numeric.groups())
        if len(numeric.group(1)) == 4:  # year first: Y-M-D
            order = "YMD"
        elif a <= 12 and b <= 12 and a != b and order is None:
            return None  # 03/04/2025: day and month can't be told apart
        elif order is None:
            order = "DMY" if a > 12 else "MDY"
    settings: dict[str, object] = {
        "PREFER_DAY_OF_MONTH": "first",
        "REQUIRE_PARTS": ["day", "month", "year"],
        "RETURN_AS_TIMEZONE_AWARE": False,
    }
    if order:
        settings["DATE_ORDER"] = order
    parsed = dateparser.parse(text, settings=settings)
    return parsed.date() if parsed else None


def normalize_currency(raw: str | None, country_hint: str | None = None) -> str | None:
    """Symbol or code -> ISO 4217. A bare `$` or `¥` needs a country."""
    if raw is None:
        return None
    text = unicodedata.normalize("NFKC", raw).strip()
    for token in re.findall(r"\b[A-Za-z]{3}\b", text):
        if str(token).upper() in _iso_currencies():
            return str(token).upper()
    lowered = text.lower()
    for symbol in sorted(_SYMBOLS, key=len, reverse=True):
        if symbol in lowered:
            return _SYMBOLS[symbol]
    country = (country_hint or "").upper()
    if "$" in text:
        return _DOLLAR_COUNTRIES.get(country)
    if "¥" in text or "￥" in text:
        return _YEN_COUNTRIES.get(country)
    return None


def currency_precision(code: str | None) -> int:
    """Minor-unit digits of a currency (JPY 0, EUR 2, KWD 3); 2 when unknown."""
    if not code:
        return 2
    try:
        return int(get_currency_precision(code))
    except (KeyError, ValueError):
        return 2


def normalize_supplier(name: str | None) -> str:
    """For duplicate matching: casefold, no accents or punctuation, legal suffixes dropped."""
    if not name:
        return ""
    folded = unicodedata.normalize("NFKD", name.casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    folded = folded.replace("&", " and ")
    words = re.sub(r"[^\w\s]", " ", folded.replace(".", "")).split()
    while words and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


def normalize_invoice_number(raw: str | None) -> str:
    """Upper case, alphanumerics only: `inv-2026/001` -> `INV2026001`."""
    return "".join(c for c in (raw or "").upper() if c.isalnum())
