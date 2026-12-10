"""PDF handling: open and validate (pikepdf), classify pages, words and rendering (PyMuPDF).

PDF JavaScript, embedded files, links and form actions are never executed or extracted: only
page text and page pixels are read.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pikepdf
import pymupdf
from PIL import Image

from app.core.errors import ErrorCode
from app.pipeline.filetype import rejected
from app.pipeline.layout import Word

VIEW_DPI = 150  # viewer images and every stored bounding box use this pixel space
OCR_DPI = 300
MAX_RENDER_PIXELS = 40_000_000  # a huge page size can't exhaust memory
MIN_DIGITAL_CHARS = 50
MIN_PLAUSIBLE_RATIO = 0.6
_TOKEN = re.compile(r"\S+")


@dataclass(frozen=True)
class PdfInfo:
    page_count: int


def open_pdf(path: Path, max_pages: int) -> PdfInfo:
    """Validate a PDF and count its pages (qpdf repairs many damaged files while opening).

    Raises ENCRYPTED_PDF, CORRUPT_FILE, EMPTY_DOCUMENT or TOO_MANY_PAGES.
    """
    try:
        with pikepdf.open(path) as pdf:
            count = len(pdf.pages)
    except pikepdf.PasswordError as exc:
        raise rejected(ErrorCode.ENCRYPTED_PDF, "The PDF is password-protected") from exc
    except (pikepdf.PdfError, ValueError, OSError) as exc:
        raise rejected(
            ErrorCode.CORRUPT_FILE, "The PDF is damaged and couldn't be repaired"
        ) from exc
    if count == 0:
        raise rejected(ErrorCode.EMPTY_DOCUMENT, "The PDF has no pages")
    if count > max_pages:
        raise rejected(ErrorCode.TOO_MANY_PAGES, f"The PDF has {count} pages (limit {max_pages})")
    return PdfInfo(page_count=count)


def open_document(path: Path) -> pymupdf.Document:
    """PyMuPDF handle for page work (after `open_pdf` has validated the file)."""
    try:
        return pymupdf.open(path, filetype="pdf")
    except (pymupdf.FileDataError, RuntimeError) as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The PDF couldn't be read") from exc


def _plausible(token: str) -> bool:
    if len(token) > 40 or "�" in token:
        return False
    ok = sum(
        1 for c in token if unicodedata.category(c)[0] in "LNPS" and unicodedata.category(c) != "Co"
    )
    return ok / len(token) >= 0.8


def is_digital_text(text: str) -> bool:
    """A real text layer: at least 50 characters, 60% of them in plausible words (not mojibake)."""
    tokens = _TOKEN.findall(text)
    total = sum(len(t) for t in tokens)
    if total < MIN_DIGITAL_CHARS:
        return False
    return sum(len(t) for t in tokens if _plausible(t)) / total >= MIN_PLAUSIBLE_RATIO


def classify_page(page: pymupdf.Page) -> Literal["digital", "scanned"]:
    """Digital pages use their text layer; scanned ones (or broken text layers) are OCR'd."""
    return "digital" if is_digital_text(page.get_text("text")) else "scanned"


def extract_words(page: pymupdf.Page, scale: float = VIEW_DPI / 72) -> list[Word]:
    """Words with boxes in viewer pixel space (`scale` = viewer pixels per PDF point)."""
    return [
        Word(text=w[4], x0=w[0] * scale, y0=w[1] * scale, x1=w[2] * scale, y1=w[3] * scale)
        for w in page.get_text("words")
        if w[4].strip()
    ]


def render_page(
    page: pymupdf.Page, dpi: int, max_pixels: int = MAX_RENDER_PIXELS, *, gray: bool = False
) -> Image.Image:
    """Render at `dpi` (RGB, or greyscale for OCR: a third of the memory), lowering the DPI if
    the pixel count would pass `max_pixels`."""
    width_in, height_in = page.rect.width / 72, page.rect.height / 72
    pixels = width_in * height_in * dpi * dpi
    if pixels > max_pixels:
        dpi = max(1, math.floor(dpi * math.sqrt(max_pixels / pixels)))
    colorspace = pymupdf.csGRAY if gray else pymupdf.csRGB
    pix = page.get_pixmap(dpi=dpi, colorspace=colorspace, alpha=False, annots=False)
    return Image.frombytes("L" if gray else "RGB", (pix.width, pix.height), pix.samples)


def viewer_size(page: pymupdf.Page) -> tuple[int, int]:
    """Pixel size of the page at VIEW_DPI."""
    scale = VIEW_DPI / 72
    return round(page.rect.width * scale), round(page.rect.height * scale)
