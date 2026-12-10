"""Image uploads (JPEG, PNG, multi-frame TIFF): safe loading and clean viewer PNGs."""

from __future__ import annotations

import io
import warnings
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.errors import ErrorCode
from app.pipeline.filetype import rejected

MAX_IMAGE_PIXELS = 60_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS  # Pillow refuses decompression bombs past this
VIEWER_MAX_WIDTH = 1600
VIEWER_MAX_PIXELS = 8_000_000  # e.g. 1600 x 5000; a page image never needs more


def _open(path: Path) -> Image.Image:
    with warnings.catch_warnings():
        # Between 1x and 2x the limit Pillow only warns; treat that as a bomb too.
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            return Image.open(path)
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise rejected(ErrorCode.FILE_TOO_LARGE, "The image has too many pixels") from exc
        except (UnidentifiedImageError, OSError) as exc:
            raise rejected(ErrorCode.CORRUPT_FILE, "The image couldn't be read") from exc


def count_pages(path: Path, max_pages: int) -> int:
    """Number of frames (TIFF pages); TOO_MANY_PAGES past `max_pages`."""
    with _open(path) as img:
        frames = int(getattr(img, "n_frames", 1))
    if frames > max_pages:
        raise rejected(
            ErrorCode.TOO_MANY_PAGES, f"The image has {frames} pages (limit {max_pages})"
        )
    return frames


def load_page(path: Path, index: int, mode: str = "RGB") -> Image.Image:
    """Frame `index` (0-based), EXIF-rotated, in `mode` (OCR asks for "L": a third of the
    memory of RGB). Every frame gets the pixel check."""
    with _open(path) as img:
        try:
            img.seek(index)
            if img.width * img.height > MAX_IMAGE_PIXELS:
                raise rejected(ErrorCode.FILE_TOO_LARGE, "The image has too many pixels")
            img.load()
        except (EOFError, OSError, ValueError) as exc:
            raise rejected(ErrorCode.CORRUPT_FILE, "The image couldn't be decoded") from exc
        frame = ImageOps.exif_transpose(img) or img
        return frame.convert(mode)


def save_viewer_png(image: Image.Image) -> bytes:
    """Re-encode as a fresh PNG: pixels only, so EXIF/GPS and other metadata never reach users."""
    clean = Image.frombytes(image.mode, image.size, image.tobytes())
    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=False, compress_level=6)
    return buf.getvalue()


def fit_width(image: Image.Image, max_width: int) -> tuple[Image.Image, float]:
    """Downscale to at most `max_width`; returns the image and the scale applied."""
    if image.width <= max_width:
        return image, 1.0
    scale = max_width / image.width
    return image.resize(
        (max_width, max(1, round(image.height * scale))), Image.Resampling.LANCZOS
    ), scale
