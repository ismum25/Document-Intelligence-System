"""Spreadsheet ledgers (XLSX, XLS, CSV) built from the same truth as the PDFs, with deliberate
mismatches for the reconciliation rules."""

from __future__ import annotations

import csv
from collections.abc import Sequence
from pathlib import Path

HEADER = ["Invoice No", "Invoice Date", "Supplier", "Net", "VAT", "Total", "Currency"]


def write_ledger(path: Path, rows: Sequence[Sequence[str]]) -> None:
    """One header row plus `rows`; the format follows the file extension."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        # German-style CSV: cp1252, semicolons (what an Excel export in de_DE produces).
        with path.open("w", encoding="cp1252", newline="") as fh:
            writer = csv.writer(fh, delimiter=";")
            writer.writerow(HEADER)
            writer.writerows([[c.replace(".", ",") if i in (3, 4, 5) else c for i, c in enumerate(r)]
                              for r in rows])  # fmt: skip
    elif suffix == ".xlsx":
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Ledger"
        ws.append(HEADER)
        for r in rows:
            ws.append([r[0], r[1], r[2], float(r[3]), float(r[4]), float(r[5]), r[6]])
        wb.save(path)
    elif suffix == ".xls":
        import xlwt

        wb = xlwt.Workbook()
        ws = wb.add_sheet("Ledger")
        for c, name in enumerate(HEADER):
            ws.write(0, c, name)
        for r_i, r in enumerate(rows, start=1):
            for c, value in enumerate(r):
                ws.write(r_i, c, float(value) if c in (3, 4, 5) else value)
        wb.save(str(path))
    else:
        raise ValueError(f"unsupported ledger type: {suffix}")
