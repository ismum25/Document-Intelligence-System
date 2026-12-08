import shutil
from dataclasses import dataclass

import numpy as np
import pytest

from app.pipeline import images
from app.pipeline.ocr.base import OcrLine, OcrResult, ocr_with_retry
from app.pipeline.preprocess import normalize_geometry
from tests.conftest import FIXTURES


@dataclass
class FakeEngine:
    name: str = "fake"
    calls: int = 0

    def recognize(self, image: np.ndarray) -> OcrResult:
        self.calls += 1
        conf = 0.5 if self.calls == 1 else 0.9  # the aggressive retry reads better
        return OcrResult(lines=[OcrLine("Total 10.00", (0, 0, 10, 10), conf)])


def test_low_confidence_retries_with_aggressive_profile() -> None:
    engine = FakeEngine()
    result = ocr_with_retry(np.full((100, 100), 255, dtype=np.uint8), engine)
    assert engine.calls == 2
    assert result.profile == "aggressive" and result.mean_confidence == pytest.approx(0.9)


def test_mean_confidence_is_character_weighted() -> None:
    result = OcrResult(
        lines=[OcrLine("ab", (0, 0, 1, 1), 1.0), OcrLine("abcdef", (0, 0, 1, 1), 0.5)]
    )
    assert result.mean_confidence == pytest.approx((2 * 1.0 + 6 * 0.5) / 8)
    assert OcrResult(lines=[]).mean_confidence == 0.0


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract runs in the container")
def test_tesseract_reads_the_fixture() -> None:
    from app.pipeline.ocr.tesseract import TesseractEngine

    gray = normalize_geometry(np.asarray(images.load_page(FIXTURES / "invoice.png", 0)))
    result = ocr_with_retry(gray, TesseractEngine())
    text = "\n".join(line.text for line in result.lines)
    assert "INVOICE" in text and "INV-2026-001" in text
    assert result.mean_confidence > 0.6
