"""Tesseract 5 via pytesseract: word boxes grouped into lines, confidence scaled to 0-1."""

from __future__ import annotations

from collections import defaultdict

import numpy as np
import pytesseract
import structlog
from numpy.typing import NDArray

from app.pipeline.ocr.base import OcrLine, OcrResult

log = structlog.get_logger(__name__)

TIMEOUT_S = 60


class TesseractEngine:
    name = "tesseract"

    def recognize(self, image: NDArray[np.uint8]) -> OcrResult:
        """One `image_to_data` call. Only a timeout yields an empty result (a page that can't be
        read in time); any other Tesseract error (missing language data, bad input) raises."""
        try:
            data = pytesseract.image_to_data(
                image,
                lang="eng",
                config="--oem 1 --psm 3",
                output_type=pytesseract.Output.DICT,
                timeout=TIMEOUT_S,
            )
        except pytesseract.TesseractError:
            raise
        except RuntimeError as exc:  # pytesseract's timeout is a bare RuntimeError
            if "timeout" not in str(exc).lower():
                raise
            log.warning("ocr.timeout", engine=self.name, timeout_s=TIMEOUT_S)
            return OcrResult(lines=[])
        groups: dict[tuple[int, int, int], list[int]] = defaultdict(list)
        for i, word in enumerate(data["text"]):
            if word.strip() and float(data["conf"][i]) >= 0:
                groups[(data["block_num"][i], data["par_num"][i], data["line_num"][i])].append(i)
        lines = []
        for idx in groups.values():
            x0 = min(data["left"][i] for i in idx)
            y0 = min(data["top"][i] for i in idx)
            x1 = max(data["left"][i] + data["width"][i] for i in idx)
            y1 = max(data["top"][i] + data["height"][i] for i in idx)
            conf = sum(float(data["conf"][i]) for i in idx) / len(idx) / 100
            text = " ".join(data["text"][i].strip() for i in idx)
            lines.append(OcrLine(text=text, bbox=(x0, y0, x1, y1), confidence=min(1.0, conf)))
        return OcrResult(lines=lines)
