"""Spreadsheets (XLSX, XLS via calamine; CSV via charset detection + csv.Sniffer).

Formulas are never evaluated: calamine returns the cached values. Every read is capped
(50 sheets, 100k rows, 200 columns, 2M cells), and control characters are stripped from cells.
"""

from __future__ import annotations

import csv
import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import charset_normalizer
import python_calamine as calamine
import structlog

from app.core.errors import ErrorCode
from app.pipeline.filetype import rejected

log = structlog.get_logger(__name__)

MAX_SHEETS = 50
MAX_ROWS = 100_000
MAX_COLS = 200
MAX_CELLS = 2_000_000
MAX_CELL_CHARS = 200
HEADER_SCAN_ROWS = 20
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_NUMBER = re.compile(r"^[-+(]?[\d.,\s]+%?\)?$")
_HEADER_WORDS = (
    "invoice", "inv", "bill", "number", "no", "date", "supplier", "vendor", "customer",
    "total", "amount", "currency", "tax", "vat", "net", "gross", "due",
    "rechnung", "rechnungsnr", "datum", "lieferant", "betrag", "steuer",
)  # fmt: skip

Merged = tuple[tuple[int, int], tuple[int, int]]


@dataclass
class Sheet:
    name: str
    rows: list[list[str]]  # cell text, A1-anchored
    merged: list[Merged] = field(default_factory=list)
    truncated: bool = False


def _cell_text(value: object) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    return _CONTROL.sub(" ", str(value)).strip()


def _trim(rows: list[list[str]]) -> list[list[str]]:
    while rows and not any(rows[-1]):
        rows.pop()
    width = max((max((i + 1 for i, c in enumerate(r) if c), default=0) for r in rows), default=0)
    return [r[:width] for r in rows]


def read_workbook(path: Path) -> list[Sheet]:
    """Every sheet of an XLSX/XLS as text cells (capped). Raises CORRUPT_FILE/EMPTY_DOCUMENT."""
    try:
        workbook = calamine.CalamineWorkbook.from_path(str(path))
    except calamine.PasswordError as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The workbook is password-protected") from exc
    except (calamine.CalamineError, ValueError, OSError) as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The workbook couldn't be read") from exc
    names = list(workbook.sheet_names)
    if len(names) > MAX_SHEETS:
        log.warning("sheets.truncated", sheets=len(names), kept=MAX_SHEETS)
    sheets = []
    for name in names[:MAX_SHEETS]:
        try:
            raw = workbook.get_sheet_by_name(name)
            width = min(max(1, raw.width), MAX_COLS)
            nrows = min(MAX_ROWS, MAX_CELLS // width)
            data = raw.to_python(skip_empty_area=False, nrows=nrows)
            merged = list(raw.merged_cell_ranges or [])
        except (calamine.CalamineError, ValueError) as exc:
            raise rejected(ErrorCode.CORRUPT_FILE, "A sheet couldn't be read") from exc
        rows = _trim([[_cell_text(c) for c in row[:MAX_COLS]] for row in data])
        truncated = raw.height > nrows or raw.width > MAX_COLS
        sheets.append(
            Sheet(name=_cell_text(name)[:100], rows=rows, merged=merged, truncated=truncated)
        )
    if not any(s.rows for s in sheets):
        raise rejected(ErrorCode.EMPTY_DOCUMENT, "The workbook has no data")
    return sheets


def _encoding(sample: bytes) -> str:
    if sample.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        sample.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError as exc:
        if exc.start >= len(sample) - 3:  # a character cut off by the sample boundary
            return "utf-8"
    best = charset_normalizer.from_bytes(sample).best()
    return best.encoding if best is not None else "cp1252"


def read_csv(path: Path) -> Sheet:
    """A CSV as one sheet: detected encoding (cp1252, UTF-16, ...) and delimiter (, ; tab |)."""
    with path.open("rb") as fh:
        sample = fh.read(64 * 1024)
    encoding = _encoding(sample)
    head = sample.decode(encoding, errors="ignore")
    try:
        dialect: type[csv.Dialect] | csv.Dialect = csv.Sniffer().sniff(head, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows: list[list[str]] = []
    truncated = False
    try:
        with path.open(encoding=encoding, errors="replace", newline="") as fh:
            for row in csv.reader(fh, dialect):
                if len(rows) >= MAX_ROWS:
                    truncated = True
                    break
                rows.append([_cell_text(c) for c in row[:MAX_COLS]])
    except csv.Error as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The CSV couldn't be parsed") from exc
    rows = _trim(rows)
    if not rows:
        raise rejected(ErrorCode.EMPTY_DOCUMENT, "The CSV has no data")
    return Sheet(name="CSV", rows=rows, truncated=truncated)


def _is_texty(cell: str) -> bool:
    return bool(cell) and not _NUMBER.match(cell)


def detect_header_row(sheet: Sheet) -> int:
    """Index of the header row: the first of the top 20 with 2+ text cells followed by data."""
    rows = sheet.rows
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        if sum(_is_texty(c) for c in row) >= 2 and any(any(r) for r in rows[i + 1 :]):
            return i
    return next((i for i, r in enumerate(rows) if any(r)), -1)


def classify_sheet(sheet: Sheet) -> Literal["invoice", "ledger", "other"]:
    """Ledger: a header with 3+ invoice-ish columns and 2+ data rows. Invoice: one document."""
    header = detect_header_row(sheet)
    if header >= 0:
        hits = sum(
            1
            for cell in sheet.rows[header]
            if any(word in re.split(r"[^a-z]+", cell.lower()) for word in _HEADER_WORDS)
        )
        data_rows = sum(1 for r in sheet.rows[header + 1 :] if any(r))
        if hits >= 3 and data_rows >= 2:
            return "ledger"
    sample = " ".join(c.lower() for r in sheet.rows[:200] for c in r if c)
    if "invoice" in sample and "total" in sample:
        return "invoice"
    return "other"


def column_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def sheet_to_text(sheet: Sheet) -> str:
    """One line per non-empty row, each cell as `Sheet1!B7: value`; the references are evidence."""
    lines = []
    for r, row in enumerate(sheet.rows):
        cells = [
            f"{sheet.name}!{column_letter(c)}{r + 1}: {value[:MAX_CELL_CHARS]}"
            for c, value in enumerate(row)
            if value
        ]
        if cells:
            lines.append(" | ".join(cells))
    return "\n".join(lines)
