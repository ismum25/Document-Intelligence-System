"""Scan clean-up before OCR. Pure functions on numpy arrays.

Geometry (grey, upscale, deskew) is shared by every profile, so OCR boxes from a retry with
another profile still line up with the same viewer image; profiles only change pixel values.

Profiles were chosen by measurement on the fixtures (Tesseract 5 mean confidence): a 3x3 median
alone beat CLAHE and adaptive thresholding, which amplify scanner noise (0.91-0.94 vs 0.41-0.43).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

Gray = NDArray[np.uint8]
MAX_SKEW_DEG = 15.0
# Every step that can grow an image is capped on its output, not just its input. 16 MP keeps
# A3 at ~290 DPI; measured: a 40 MP page pushed the 768 MiB dev worker to its limit in OCR.
MAX_OCR_PIXELS = 16_000_000


def _u8(array: Any) -> Gray:
    return np.asarray(array, dtype=np.uint8)


def to_gray(image: NDArray[np.uint8]) -> Gray:
    """RGB (or already grey) to a single-channel uint8 image."""
    if image.ndim == 2:
        return image
    return _u8(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY))


def fit_pixels(gray: Gray, max_pixels: int = MAX_OCR_PIXELS) -> Gray:
    """Scale down so width x height stays within `max_pixels` (very large or very long images)."""
    height, width = gray.shape
    if width * height <= max_pixels:
        return gray
    factor = (max_pixels / (width * height)) ** 0.5
    size = (max(1, int(width * factor)), max(1, int(height * factor)))
    return _u8(cv2.resize(gray, size, interpolation=cv2.INTER_AREA))


def upscale_if_small(gray: Gray, min_width: int = 1500, max_pixels: int = MAX_OCR_PIXELS) -> Gray:
    """Small scans OCR badly; enlarge to `min_width` (at most 3x, never past `max_pixels`)."""
    height, width = gray.shape
    factor = min(3.0, min_width / width, (max_pixels / (width * height)) ** 0.5)
    if factor <= 1.0:
        return gray
    size = (int(width * factor), int(height * factor))
    return _u8(cv2.resize(gray, size, interpolation=cv2.INTER_CUBIC))


def estimate_skew(gray: Gray) -> float:
    """Rotation (degrees) of the text block, from the min-area rectangle of the ink pixels.

    Speckle is removed first (median + morphological opening); otherwise scanner noise spread
    over the page makes the rectangle the whole page and the angle 0.
    """
    _, ink = cv2.threshold(cv2.medianBlur(gray, 5), 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    points = cv2.findNonZero(ink)
    if points is None or len(points) < 50:
        return 0.0
    # OpenCV versions disagree on minAreaRect's angle range; fold any of them into (-45, 45].
    angle = float(cv2.minAreaRect(points)[2]) % 90
    return angle - 90 if angle > 45 else angle


def deskew(gray: Gray) -> Gray:
    """Rotate the page straight; skips angles beyond ±15° (likely layout, not skew)."""
    angle = estimate_skew(gray)
    if abs(angle) < 0.3 or abs(angle) > MAX_SKEW_DEG:
        return gray
    height, width = gray.shape
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
    return _u8(
        cv2.warpAffine(
            gray, matrix, (width, height), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE
        )
    )


def remove_speckle(gray: Gray) -> Gray:
    """3x3 median: removes salt-and-pepper noise while keeping glyph edges."""
    return _u8(cv2.medianBlur(gray, 3))


def denoise(gray: Gray) -> Gray:
    """Non-local means denoising (heavier; for the retry profile)."""
    return _u8(cv2.fastNlMeansDenoising(gray, h=15))


def binarize(gray: Gray) -> Gray:
    """Global Otsu threshold: black text on white."""
    return _u8(cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1])


def normalize_geometry(image: NDArray[np.uint8]) -> Gray:
    """Grey, size-capped, upscaled if small, deskewed. The viewer image is derived from this."""
    return deskew(upscale_if_small(fit_pixels(to_gray(image))))


PROFILES: dict[str, list[Callable[[Gray], Gray]]] = {
    "default": [remove_speckle],
    "aggressive": [denoise, binarize],
}


def apply_profile(gray: Gray, profile: str) -> Gray:
    """Run a profile's pixel steps on a geometry-normalised page."""
    for step in PROFILES[profile]:
        gray = step(gray)
    return gray
