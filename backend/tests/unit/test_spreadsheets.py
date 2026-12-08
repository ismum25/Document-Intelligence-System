from pathlib import Path

import pytest

from app.core.errors import AppError
from app.pipeline import spreadsheets
from tests.conftest import FIXTURES


def test_workbook_sheets_merged_and_text() -> None:
    sheets = spreadsheets.read_workbook(FIXTURES / "workbook.xlsx")
    assert [s.name for s in sheets] == ["Invoice", "Ledger"]
    invoice, ledger = sheets
    assert invoice.merged == [((0, 0), (0, 3))]
    assert spreadsheets.classify_sheet(invoice) == "invoice"
    assert spreadsheets.classify_sheet(ledger) == "ledger"
    assert spreadsheets.detect_header_row(ledger) == 0
    text = spreadsheets.sheet_to_text(ledger)
    assert "Ledger!A2: INV-2026-001" in text and "Ledger!F2: 1190" in text


def test_xls_and_cp1252_csv() -> None:
    (xls,) = spreadsheets.read_workbook(FIXTURES / "ledger.xls")
    assert spreadsheets.classify_sheet(xls) == "ledger"
    csv_sheet = spreadsheets.read_csv(FIXTURES / "ledger_cp1252.csv")
    assert csv_sheet.rows[1][2] == "Müller & Söhne GmbH"  # cp1252 decoded, ';' detected
    assert csv_sheet.rows[2][3] == "59,50 €"


def test_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spreadsheets, "MAX_ROWS", 5)
    (tmp_path / "big.csv").write_text("\n".join(f"r{i},x\x07y" for i in range(50)))
    sheet = spreadsheets.read_csv(tmp_path / "big.csv")
    assert len(sheet.rows) == 5 and sheet.truncated
    assert sheet.rows[0][1] == "x y"  # control characters stripped


def test_corrupt_and_empty(tmp_path: Path) -> None:
    (tmp_path / "bad.xlsx").write_bytes(b"PK\x03\x04 not really")
    with pytest.raises(AppError) as exc:
        spreadsheets.read_workbook(tmp_path / "bad.xlsx")
    assert exc.value.code.value == "CORRUPT_FILE"
    (tmp_path / "blank.csv").write_text("\n\n;;\n")
    with pytest.raises(AppError) as exc:
        spreadsheets.read_csv(tmp_path / "blank.csv")
    assert exc.value.code.value == "EMPTY_DOCUMENT"


@pytest.mark.parametrize(
    ("index", "letters"), [(0, "A"), (25, "Z"), (26, "AA"), (701, "ZZ"), (702, "AAA")]
)
def test_column_letter(index: int, letters: str) -> None:
    assert spreadsheets.column_letter(index) == letters
