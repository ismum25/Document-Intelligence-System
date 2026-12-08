import zipfile
from pathlib import Path

import pytest

from app.core.errors import AppError
from app.pipeline.filetype import check_zip_safety, sniff
from tests.conftest import FIXTURES


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("digital_invoice.pdf", "pdf"),
        ("scanned_invoice.pdf", "pdf"),
        ("invoice.jpg", "image"),
        ("invoice.png", "image"),
        ("invoice_multipage.tiff", "image"),
        ("workbook.xlsx", "xlsx"),
        ("ledger.xls", "xls"),
        ("ledger_cp1252.csv", "csv"),
        ("corrupt.pdf", "pdf"),  # looks like a PDF; the worker finds it damaged
        ("bomb.png", "image"),  # header-only check here; the worker refuses the pixels
    ],
)
def test_allowed_types_by_content(name: str, kind: str) -> None:
    assert sniff(FIXTURES / name).kind == kind


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("renamed_exe.pdf", "UNSUPPORTED_TYPE"),
        ("script.svg", "UNSUPPORTED_TYPE"),
        ("polyglot.html", "UNSUPPORTED_TYPE"),
        ("macro.xlsm", "UNSUPPORTED_TYPE"),
        ("zipbomb.xlsx", "ZIP_BOMB"),
        ("nested_zip.xlsx", "ZIP_BOMB"),
        ("empty.csv", "EMPTY_DOCUMENT"),
    ],
)
def test_rejected_types(name: str, code: str) -> None:
    with pytest.raises(AppError) as exc:
        sniff(FIXTURES / name)
    assert exc.value.code.value == code


def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


@pytest.mark.parametrize("name", ["../evil.xml", "/abs.xml", "xl/../../evil", "C:/win.xml"])
def test_zip_unsafe_paths(tmp_path: Path, name: str) -> None:
    with pytest.raises(AppError, match="Unsafe path"):
        check_zip_safety(_zip(tmp_path / "a.zip", {name: b"x"}))


def test_zip_too_many_entries(tmp_path: Path) -> None:
    with pytest.raises(AppError, match="Too many entries"):
        check_zip_safety(_zip(tmp_path / "a.zip", {f"f{i}": b"x" for i in range(1001)}))


def test_zip_ok(tmp_path: Path) -> None:
    check_zip_safety(_zip(tmp_path / "a.zip", {"a.xml": b"<a/>" * 100}))


def test_text_with_markup_or_binary_rejected(tmp_path: Path) -> None:
    (tmp_path / "a.csv").write_bytes(b"a,b\n1,2\x00\x01\x02 binary")
    with pytest.raises(AppError):
        sniff(tmp_path / "a.csv")


def test_utf16_csv_accepted(tmp_path: Path) -> None:
    (tmp_path / "u.csv").write_bytes("Invoice\tTotal\nINV-1\t10,50\n".encode("utf-16"))
    assert sniff(tmp_path / "u.csv").kind == "csv"
