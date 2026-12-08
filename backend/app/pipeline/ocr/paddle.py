"""PaddleOCR (PP-OCRv5 mobile) engine. Only present in images built with WITH_PADDLE=1.

Models are read from /opt/models (baked in at build time); the worker never downloads.
"""

from __future__ import annotations

import os
from typing import Any

import numpy as np
from numpy.typing import NDArray

from app.pipeline.ocr.base import OcrLine, OcrResult

MODEL_DIR = "/opt/models/paddleocr"


class PaddleEngine:
    name = "paddle"

    def __init__(self) -> None:
        try:
            from paddleocr import PaddleOCR
        except ImportError as exc:  # image built without WITH_PADDLE=1
            raise RuntimeError("OCR_ENGINE=paddle needs an image built with WITH_PADDLE=1") from exc
        os.environ.setdefault("PADDLE_PDX_CACHE_HOME", MODEL_DIR)  # no network at runtime
        self._ocr: Any = PaddleOCR(
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )

    def recognize(self, image: NDArray[np.uint8]) -> OcrResult:
        """Map PaddleOCR's polygons and scores to OcrLine boxes (0-1 confidence)."""
        lines: list[OcrLine] = []
        for page in self._ocr.predict(np.dstack([image] * 3) if image.ndim == 2 else image):
            for text, score, poly in zip(
                page["rec_texts"], page["rec_scores"], page["rec_polys"], strict=False
            ):
                xs, ys = poly[:, 0], poly[:, 1]
                bbox = (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))
                lines.append(OcrLine(text=str(text), bbox=bbox, confidence=float(score)))
        return OcrResult(lines=lines)
