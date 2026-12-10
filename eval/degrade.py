"""Scan and photo degradation (OpenCV/numpy): skew, blur, noise, low resolution, JPEG
artifacts, uneven lighting, and a perspective warp for phone photos. Deterministic per seed."""

from __future__ import annotations

from typing import Literal

import cv2
import numpy as np
from numpy.typing import NDArray

Level = Literal["light", "medium", "heavy"]
Image = NDArray[np.uint8]

LEVELS: dict[str, dict[str, float]] = {
    "light": {"skew": 0.7, "blur": 0.5, "noise": 4, "scale": 0.85, "jpeg": 85, "shadow": 0.05},
    "medium": {"skew": 1.5, "blur": 0.9, "noise": 9, "scale": 0.6, "jpeg": 60, "shadow": 0.15},
    "heavy": {"skew": 3.0, "blur": 1.4, "noise": 15, "scale": 0.45, "jpeg": 40, "shadow": 0.3},
}


def _rotate(img: Image, degrees: float) -> Image:
    h, w = img.shape[:2]
    matrix = cv2.getRotationMatrix2D((w / 2, h / 2), degrees, 1.0)
    return cv2.warpAffine(img, matrix, (w, h), borderValue=(255, 255, 255))


def _shadow(img: Image, strength: float, rng: np.random.Generator) -> Image:
    h, w = img.shape[:2]
    ramp = np.linspace(1.0, 1.0 - strength, w if rng.random() < 0.5 else h, dtype=np.float32)
    mask = np.tile(ramp, (h, 1)) if ramp.size == w else np.tile(ramp[:, None], (1, w))
    return np.clip(img.astype(np.float32) * mask[..., None], 0, 255).astype(np.uint8)


def _jpeg(img: Image, quality: int) -> Image:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return cv2.imdecode(buf, cv2.IMREAD_COLOR) if ok else img


def degrade(img: Image, level: Level, rng: np.random.Generator) -> Image:
    """A 'scanned' copy of an RGB page image."""
    p = LEVELS[level]
    out = _rotate(img, float(rng.uniform(-p["skew"], p["skew"])))
    h, w = out.shape[:2]
    small = cv2.resize(out, (int(w * p["scale"]), int(h * p["scale"])), interpolation=cv2.INTER_AREA)
    out = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    out = cv2.GaussianBlur(out, (0, 0), p["blur"])
    noise = rng.normal(0, p["noise"], out.shape).astype(np.float32)
    out = np.clip(out.astype(np.float32) + noise, 0, 255).astype(np.uint8)
    out = _shadow(out, p["shadow"], rng)
    return _jpeg(out, int(p["jpeg"]))


def photo(img: Image, rng: np.random.Generator) -> Image:
    """A phone photo of the page: perspective, uneven light, a bit of blur."""
    h, w = img.shape[:2]
    pad = 40
    canvas = cv2.copyMakeBorder(img, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(205, 200, 190))
    jitter = lambda: float(rng.uniform(0.0, 0.05))  # noqa: E731
    src = np.float32([[pad, pad], [w + pad, pad], [w + pad, h + pad], [pad, h + pad]])
    dst = np.float32([
        [pad + w * jitter(), pad + h * jitter()], [w + pad - w * jitter(), pad + h * jitter()],
        [w + pad - w * jitter(), h + pad - h * jitter()], [pad + w * jitter(), h + pad - h * jitter()],
    ])  # fmt: skip
    matrix = cv2.getPerspectiveTransform(src, dst)
    out = cv2.warpPerspective(canvas, matrix, (w + 2 * pad, h + 2 * pad), borderValue=(90, 85, 80))
    out = _shadow(cv2.GaussianBlur(out, (0, 0), 0.8), 0.25, rng)
    return _jpeg(out, 78)


if __name__ == "__main__":  # self-check: shapes are kept, pixels change
    rng = np.random.default_rng(1)
    page = np.full((400, 300, 3), 255, np.uint8)
    cv2.putText(page, "TOTAL 1,234.56", (20, 200), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 0, 0), 2)
    for level in ("light", "medium", "heavy"):
        out = degrade(page, level, rng)  # type: ignore[arg-type]
        if out.shape != page.shape or np.array_equal(out, page):
            raise SystemExit(f"degrade({level}) is wrong")
    if photo(page, rng).shape != (480, 380, 3):
        raise SystemExit("photo() changed the expected canvas size")
    print("degrade ok")
