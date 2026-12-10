"""Read XLSX/XLS cells with calamine in a separate, memory-limited process.

calamine allocates the whole declared cell range before any row cap applies: a 5 KB workbook
with cells at A1 and XFD1048576 asks for ~512 GB and aborts the process. Running it here,
under RLIMIT_AS, turns that into a clean CORRUPT_FILE for the worker instead of a crash.
Deliberately imports nothing from `app` besides this module.

Run as: python -m app.pipeline.sheet_reader <path> <max_sheets> <max_rows> <max_cols> <max_cells>
Prints JSON to stdout; exit 2 = password-protected, 3 = unreadable.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import resource
import sys
from typing import Any

MEMORY_LIMIT_BYTES = 450 * 1024 * 1024
MAX_CELL_CHARS = 200
MAX_TEXT_CHARS = 10_000_000  # characters kept per file; the parent holds them all in memory
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def cell_text(value: object) -> str:
    """Cell value as text: ints without '.0', ISO dates, control characters stripped."""
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    return _CONTROL.sub(" ", str(value)).strip()


def read_sheets(
    path: str, max_sheets: int, max_rows: int, max_cols: int, max_cells: int
) -> list[dict[str, Any]]:
    """Every sheet (capped) as {name, rows, merged, truncated}."""
    import python_calamine as calamine

    workbook = calamine.CalamineWorkbook.from_path(path)
    sheets = []
    chars = 0
    for name in list(workbook.sheet_names)[:max_sheets]:
        raw = workbook.get_sheet_by_name(name)
        width = min(max(1, raw.width), max_cols)
        nrows = min(max_rows, max_cells // width)
        rows: list[list[str]] = []
        truncated = raw.height > nrows or raw.width > max_cols
        for row in raw.to_python(skip_empty_area=False, nrows=nrows):
            cells = [cell_text(c)[:MAX_CELL_CHARS] for c in row[:max_cols]]
            chars += sum(len(c) for c in cells)
            if chars > MAX_TEXT_CHARS:
                truncated = True
                break
            rows.append(cells)
        sheets.append(
            {
                "name": cell_text(name)[:100],
                "rows": rows,
                "merged": [list(map(list, m)) for m in (raw.merged_cell_ranges or [])],
                "truncated": truncated,
                "sheets_truncated": len(workbook.sheet_names) > max_sheets,
            }
        )
    return sheets


def main() -> int:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    path, *caps = sys.argv[1:]
    import python_calamine as calamine

    try:
        sheets = read_sheets(path, *(int(c) for c in caps))
    except calamine.PasswordError:
        return 2
    except (calamine.CalamineError, ValueError, OSError, MemoryError):
        return 3
    json.dump(sheets, sys.stdout, ensure_ascii=False, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
