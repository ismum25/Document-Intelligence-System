"""Phase 2 review regressions: hostile inputs stay within memory and fail with an error code."""

import io
import struct
import tracemalloc
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import openpyxl
import pymupdf
import pytest
from PIL import Image

from app.core.config import Settings
from app.core.errors import AppError
from app.pipeline import filetype, images, preprocess, spreadsheets
from app.pipeline.ocr.base import OcrLine, OcrResult, ensure_engine_available
from tests.conftest import FIXTURES


def _xlsx_with_entry(path: Path, name: str, data: bytes) -> Path:
    src = zipfile.ZipFile(FIXTURES / "workbook.xlsx")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        for info in src.infolist():
            if info.filename != name:
                out.writestr(info, src.read(info.filename))
    return path


def test_content_types_bomb_is_rejected_without_inflating_it(tmp_path: Path) -> None:
    """R2-2: [Content_Types].xml inflating to 150 MB used to be read before the safety check."""
    bomb = _xlsx_with_entry(tmp_path / "ct.xlsx", "[Content_Types].xml", b" " * (150 * 1024 * 1024))
    tracemalloc.start()
    try:
        with pytest.raises(AppError) as exc:
            filetype.sniff(bomb)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert exc.value.code.value == "ZIP_BOMB"
    assert peak < 10 * 1024 * 1024


def _lie_about_size(path: Path, name: str, declared: int, crc: int) -> None:
    """Rewrite the size (and CRC) of `name` in its local and central headers."""
    raw = bytearray(path.read_bytes())
    encoded = name.encode()
    # (signature, name offset, CRC offset, uncompressed-size offset)
    for sig, name_offset, crc_offset, size_offset in (
        (b"PK\x03\x04", 30, 14, 22),
        (b"PK\x01\x02", 46, 16, 24),
    ):
        start = 0
        while (pos := raw.find(sig, start)) != -1:
            if raw[pos + name_offset : pos + name_offset + len(encoded)] == encoded:
                raw[pos + crc_offset : pos + crc_offset + 4] = struct.pack("<I", crc)
                raw[pos + size_offset : pos + size_offset + 4] = struct.pack("<I", declared)
            start = pos + 4
    path.write_bytes(bytes(raw))


def test_deep_check_catches_a_lying_central_directory(tmp_path: Path) -> None:
    """Declared sizes (and CRCs) are attacker-controlled. With a CRC forged for the first 1000
    bytes, zipfile is satisfied; the worker's bounded inflate still sees 5 MB come out."""
    data = b"\0" * (5 * 1024 * 1024)
    path = _xlsx_with_entry(tmp_path / "liar.xlsx", "xl/media/big.bin", data)
    _lie_about_size(path, "xl/media/big.bin", 1000, zlib.crc32(data[:1000]))
    assert filetype.sniff(path).kind == "xlsx"  # API: cheap checks pass
    with pytest.raises(AppError) as exc:
        filetype.sniff(path, deep=True)  # worker: proven before any parser runs
    assert exc.value.code.value == "ZIP_BOMB"
    assert filetype.sniff(FIXTURES / "workbook.xlsx", deep=True).kind == "xlsx"  # honest files pass


def _set_encrypted_flag(path: Path, name: str) -> None:
    """Set general-purpose bit 0 ("encrypted") on `name` in both headers (writestr resets it)."""
    raw = bytearray(path.read_bytes())
    encoded = name.encode()
    for sig, name_offset, flag_offset in ((b"PK\x03\x04", 30, 6), (b"PK\x01\x02", 46, 8)):
        start = 0
        while (pos := raw.find(sig, start)) != -1:
            if raw[pos + name_offset : pos + name_offset + len(encoded)] == encoded:
                raw[pos + flag_offset] |= 0x1
            start = pos + 4
    path.write_bytes(bytes(raw))


def test_encrypted_zip_entry_is_corrupt_not_a_crash(tmp_path: Path) -> None:
    """R2-5: zipfile raises RuntimeError for encrypted entries; that must map to CORRUPT_FILE."""
    path = tmp_path / "enc.xlsx"
    path.write_bytes((FIXTURES / "workbook.xlsx").read_bytes())
    _set_encrypted_flag(path, "xl/workbook.xml")
    with pytest.raises(AppError) as exc:
        filetype.sniff(path)
    assert exc.value.code.value == "CORRUPT_FILE"


def test_sparse_workbook_fails_cleanly_on_first_attempt(tmp_path: Path) -> None:
    """R2-4 (c): cells at A1 and XFD1048576 made calamine allocate ~512 GB and abort."""
    wb = openpyxl.Workbook()
    wb.active["A1"] = "a"
    wb.active["XFD1048576"] = "z"
    wb.save(tmp_path / "sparse.xlsx")
    with pytest.raises(AppError) as exc:
        spreadsheets.read_workbook(tmp_path / "sparse.xlsx")
    assert exc.value.code.value == "CORRUPT_FILE"


def test_csv_cell_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-4 (d): CSV stops at MAX_CELLS too, not only at MAX_ROWS."""
    monkeypatch.setattr(spreadsheets, "MAX_CELLS", 100)
    (tmp_path / "wide.csv").write_text("\n".join(",".join(["v"] * 50) for _ in range(20)))
    sheet = spreadsheets.read_csv(tmp_path / "wide.csv")
    assert sheet.truncated and sum(len(r) for r in sheet.rows) <= 100


def test_upscale_and_fit_respect_the_pixel_budget() -> None:
    """R2-4 (b): a 500x119000 image (just under the 60 MP cap) must not be upscaled 9x."""
    tall = np.full((119_000, 500), 255, dtype=np.uint8)
    out = preprocess.normalize_geometry(tall)
    assert out.shape[0] * out.shape[1] <= preprocess.MAX_OCR_PIXELS
    small = np.full((100, 200), 255, dtype=np.uint8)
    up = preprocess.upscale_if_small(small, max_pixels=100_000)
    assert up.shape[0] * up.shape[1] <= 100_000 and up.shape[1] > 200


@dataclass
class _NoText:
    name: str = "fake"

    def recognize(self, image: np.ndarray) -> OcrResult:
        return OcrResult(lines=[OcrLine("x", (0, 0, 10, 10), 0.99)])


def test_viewer_image_never_exceeds_the_ocr_image_or_its_budget() -> None:
    """R2-4 (a): the viewer target came from the uncapped 150 DPI page size."""
    from app.pipeline.ingest import _ocr_image

    result = _ocr_image(Image.new("L", (2000, 2600), 255), _NoText(), viewer_width=30_000)
    assert result.width <= 2000 and result.width <= images.VIEWER_MAX_WIDTH
    tall = _ocr_image(Image.new("L", (1500, 30_000), 255), _NoText(), viewer_width=None)
    assert tall.width * tall.height <= images.VIEWER_MAX_PIXELS * 1.01


def test_digital_viewer_of_a_huge_page_is_capped_and_boxes_follow() -> None:
    from app.pipeline.ingest import _digital_page

    doc = pymupdf.open()
    page = doc.new_page(width=14_400, height=14_400)
    page.insert_text((7000, 7000), "Total 1.00", fontsize=200)
    result = _digital_page(page)
    assert result.width * result.height <= images.VIEWER_MAX_PIXELS * 1.01
    (line,) = result.lines
    assert line.bbox[2] <= result.width and line.bbox[3] <= result.height
    assert 0.45 < line.bbox[0] / result.width < 0.52  # still where the text is on the page


def test_tesseract_errors_raise_and_only_timeouts_are_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-10 (a)."""
    import pytesseract

    from app.pipeline.ocr.tesseract import TesseractEngine

    def broken(*_: object, **__: object) -> None:
        raise pytesseract.TesseractError(1, "Failed loading language 'eng'")

    monkeypatch.setattr(pytesseract, "image_to_data", broken)
    with pytest.raises(pytesseract.TesseractError):
        TesseractEngine().recognize(np.zeros((10, 10), dtype=np.uint8))

    def slow(*_: object, **__: object) -> None:
        raise RuntimeError("Tesseract process timeout")

    monkeypatch.setattr(pytesseract, "image_to_data", slow)
    assert TesseractEngine().recognize(np.zeros((10, 10), dtype=np.uint8)).lines == []


def test_paddle_engine_fails_fast_when_not_installed() -> None:
    """R2-10 (b): checked at worker start (celery worker_init), not per scanned page."""
    with pytest.raises(RuntimeError, match="WITH_PADDLE=1"):
        ensure_engine_available("paddle")


def test_worker_init_signal_stops_the_worker(
    monkeypatch: pytest.MonkeyPatch, make_settings: Callable[..., Settings]
) -> None:
    """R2-16: Celery's Signal.send catches Exception, so the receiver must raise SystemExit."""
    from celery import signals

    from app.workers import celery_app

    monkeypatch.setattr(celery_app, "get_settings", lambda: make_settings(ocr_engine="paddle"))
    with pytest.raises(SystemExit):
        signals.worker_init.send(sender=None)


def test_storage_sweeps_stale_temp_files(tmp_path: Path) -> None:
    """R2-15."""
    import os

    from app.storage import LocalStorage

    storage = LocalStorage(tmp_path)
    old = tmp_path / "tmp" / "tmpabandoned"
    old.write_bytes(b"partial")
    os.utime(old, (0, 0))
    fresh = tmp_path / "tmp" / "tmpinflight"
    fresh.write_bytes(b"partial")
    assert storage.sweep_tmp(3600) == 1
    assert not old.exists() and fresh.exists()


def test_bidi_controls_stripped_from_names() -> None:
    """R2-12: U+202E would display 'a‮gnp.pdf' as 'afdp.png'."""
    from app.api.routes.documents import content_disposition
    from app.services.uploads import sanitize_filename

    assert sanitize_filename("a‮gnp.pdf") == "agnp.pdf"
    assert "‮" not in content_disposition("a‮gnp.pdf")
    assert "%E2%80%AE" not in content_disposition("a‮gnp.pdf")


def test_image_fixture_still_reads() -> None:
    img = images.load_page(FIXTURES / "invoice.png", 0)
    assert img.size == (1400, 760)
    buf = io.BytesIO()
    img.save(buf, "PNG")


def test_non_ascii_csv_stays_within_its_text_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-19: cells are cut to MAX_CELL_CHARS on read and the sheet text stops at the budget."""
    monkeypatch.setattr(spreadsheets, "MAX_TEXT_CHARS", 200_000)
    row = ",".join(["€" * 1000] * 10)
    (tmp_path / "wide.csv").write_text("\n".join([row] * 200), encoding="utf-8")
    tracemalloc.start()
    sheet = spreadsheets.read_csv(tmp_path / "wide.csv")
    text = spreadsheets.sheet_to_text(sheet)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert sheet.truncated
    assert max(len(c) for r in sheet.rows for c in r) == spreadsheets.MAX_CELL_CHARS
    assert len(text) <= 200_000
    assert peak < 20 * 1024 * 1024  # the file is 6 MB of 3-byte characters


def test_extreme_aspect_ratio_is_rejected_cleanly() -> None:
    """R2-21: Tesseract refuses sides over 32767 px; that is the file's problem, not ours."""
    from app.pipeline.ingest import _ocr_image

    with pytest.raises(AppError) as exc:
        _ocr_image(Image.new("L", (259, 61_742), 255), _NoText(), viewer_width=None)
    assert exc.value.code.value == "FILE_TOO_LARGE"
