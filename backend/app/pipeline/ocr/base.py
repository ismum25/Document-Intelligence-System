"""OCR engine interface, engine factory and the default-then-aggressive retry."""

from __future__ import annotations

import importlib.util
import shutil
import time
from dataclasses import dataclass
from functools import cache
from typing import Protocol

import numpy as np
import structlog
from numpy.typing import NDArray

from app.pipeline.preprocess import apply_profile

log = structlog.get_logger(__name__)

RETRY_BELOW = 0.80


@dataclass(frozen=True)
class OcrLine:
    text: str
    bbox: tuple[int, int, int, int]
    confidence: float  # 0-1


@dataclass(frozen=True)
class OcrResult:
    lines: list[OcrLine]
    profile: str = "default"

    @property
    def mean_confidence(self) -> float:
        """Character-weighted mean line confidence (0 when nothing was read)."""
        weight = sum(len(line.text) for line in self.lines)
        if not weight:
            return 0.0
        return sum(line.confidence * len(line.text) for line in self.lines) / weight


class OcrEngine(Protocol):
    name: str

    def recognize(self, image: NDArray[np.uint8]) -> OcrResult: ...


def ensure_engine_available(name: str) -> None:
    """Fail fast (worker start) when OCR_ENGINE names an engine this image doesn't contain."""
    if name == "paddle" and importlib.util.find_spec("paddleocr") is None:
        raise RuntimeError("OCR_ENGINE=paddle needs an image built with WITH_PADDLE=1")
    if name == "tesseract" and shutil.which("tesseract") is None:
        raise RuntimeError("OCR_ENGINE=tesseract but the tesseract binary is missing")


@cache
def get_engine(name: str) -> OcrEngine:
    """The configured engine (OCR_ENGINE), created once per worker process."""
    if name == "paddle":
        from app.pipeline.ocr.paddle import PaddleEngine

        return PaddleEngine()
    from app.pipeline.ocr.tesseract import TesseractEngine

    return TesseractEngine()


def ocr_with_retry(gray: NDArray[np.uint8], engine: OcrEngine) -> OcrResult:
    """OCR with the default profile; below 0.80 mean confidence, retry aggressive, keep the best."""
    started = time.perf_counter()
    result = _run(engine, gray, "default")
    if result.mean_confidence < RETRY_BELOW:
        retry = _run(engine, gray, "aggressive")
        log.info(
            "ocr.retry",
            engine=engine.name,
            first_confidence=round(result.mean_confidence, 3),
            retry_confidence=round(retry.mean_confidence, 3),
        )
        if retry.mean_confidence > result.mean_confidence:
            result = retry
    log.debug("ocr.done", engine=engine.name, ms=round((time.perf_counter() - started) * 1000))
    return result


def _run(engine: OcrEngine, gray: NDArray[np.uint8], profile: str) -> OcrResult:
    raw = engine.recognize(apply_profile(gray, profile))
    return OcrResult(lines=raw.lines, profile=profile)
