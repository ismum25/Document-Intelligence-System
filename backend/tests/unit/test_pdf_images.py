import io
from pathlib import Path

import pymupdf
import pytest
from PIL import Image

from app.core.errors import AppError
from app.pipeline import images, pdf
from tests.conftest import FIXTURES


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("corrupt.pdf", "CORRUPT_FILE"),
        ("encrypted.pdf", "ENCRYPTED_PDF"),
        ("empty.pdf", "EMPTY_DOCUMENT"),
    ],
)
def test_open_pdf_errors(name: str, code: str) -> None:
    with pytest.raises(AppError) as exc:
        pdf.open_pdf(FIXTURES / name, 2000)
    assert exc.value.code.value == code


def test_page_cap(tmp_path: Path) -> None:
    doc = pymupdf.open()
    for _ in range(2001):
        doc.new_page(width=100, height=100)
    doc.save(tmp_path / "big.pdf")
    with pytest.raises(AppError) as exc:
        pdf.open_pdf(tmp_path / "big.pdf", 2000)
    assert exc.value.code.value == "TOO_MANY_PAGES"
    assert pdf.open_pdf(FIXTURES / "multi_invoice.pdf", 2000).page_count == 3


def test_classify_and_words() -> None:
    digital = pdf.open_document(FIXTURES / "digital_invoice.pdf")[0]
    scanned = pdf.open_document(FIXTURES / "scanned_invoice.pdf")[0]
    assert pdf.classify_page(digital) == "digital"
    assert pdf.classify_page(scanned) == "scanned"
    words = pdf.extract_words(digital)
    assert any(w.text == "INVOICE" for w in words)
    width, height = pdf.viewer_size(digital)
    assert all(0 <= w.x0 < w.x1 <= width and 0 <= w.y0 < w.y1 <= height for w in words)


def test_mojibake_text_layer_is_not_digital() -> None:
    assert pdf.is_digital_text("Invoice INV-42 total 1,234.56 EUR due on 2026-03-14 thanks")
    assert not pdf.is_digital_text("\ufffd\ufffd\ufffd " * 30)
    assert not pdf.is_digital_text("short")


def test_render_respects_pixel_cap() -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=14_400, height=14_400)  # 200 x 200 inches
    image = pdf.render_page(page, 300)
    assert image.width * image.height <= pdf.MAX_RENDER_PIXELS * 1.01


def test_image_pages_and_bomb() -> None:
    assert images.count_pages(FIXTURES / "invoice_multipage.tiff", 10) == 2
    with pytest.raises(AppError) as exc:
        images.count_pages(FIXTURES / "invoice_multipage.tiff", 1)
    assert exc.value.code.value == "TOO_MANY_PAGES"
    with pytest.raises(AppError) as exc:
        images.load_page(FIXTURES / "bomb.png", 0)
    assert exc.value.code.value == "FILE_TOO_LARGE"
    assert images.load_page(FIXTURES / "invoice_multipage.tiff", 1).mode == "RGB"


def test_viewer_png_strips_metadata(tmp_path: Path) -> None:
    img = Image.new("RGB", (40, 30), "white")
    exif = Image.Exif()
    exif[0x8825] = {2: (51, 30, 0)}  # GPS
    exif[0x010F] = "SecretCam"
    img.save(tmp_path / "geo.jpg", exif=exif)
    loaded = images.load_page(tmp_path / "geo.jpg", 0)
    png = images.save_viewer_png(loaded)
    assert b"SecretCam" not in png
    out = Image.open(io.BytesIO(png))
    assert out.format == "PNG" and not out.getexif() and not out.info.get("exif")


def test_exif_rotation_applied(tmp_path: Path) -> None:
    img = Image.new("RGB", (60, 20), "white")
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90°
    img.save(tmp_path / "r.jpg", exif=exif)
    assert images.load_page(tmp_path / "r.jpg", 0).size == (20, 60)
