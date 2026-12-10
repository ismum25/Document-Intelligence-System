"""Reading order and page text: words or OCR lines -> lines with boxes, text for the LLM."""

from __future__ import annotations

import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rapidfuzz import fuzz

MAX_GAP_SPACES = 8
_DOC_TAG = re.compile(r"</?\s*document", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class Word:
    """A piece of text with a box in viewer pixel space; `conf` is 0-1 when it came from OCR."""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float | None = None


@dataclass(frozen=True)
class Line:
    text: str
    bbox: tuple[int, int, int, int]
    conf: float | None


@dataclass(frozen=True)
class Match:
    line_index: int
    score: float


def clean_text(text: str) -> str:
    """Strip NUL and other control characters (Postgres text can't hold NUL)."""
    return _CONTROL.sub("", text)


def build_lines(words: Sequence[Word]) -> list[Line]:
    """Group words into lines (cluster by vertical centre, sort by x) in reading order.

    Wide horizontal gaps become several spaces, so table columns stay visually separate.
    """
    items = [w for w in words if clean_text(w.text).strip()]
    if not items:
        return []
    heights = [max(1.0, w.y1 - w.y0) for w in items]
    tolerance = statistics.median(heights) * 0.5
    rows: list[list[Word]] = []
    for word in sorted(items, key=lambda w: ((w.y0 + w.y1) / 2, w.x0)):
        centre = (word.y0 + word.y1) / 2
        if rows:
            last = rows[-1]
            last_centre = statistics.fmean((w.y0 + w.y1) / 2 for w in last)
            if abs(centre - last_centre) <= tolerance:
                last.append(word)
                continue
        rows.append([word])
    return [_to_line(sorted(row, key=lambda w: w.x0)) for row in rows]


def _to_line(row: list[Word]) -> Line:
    char_width = statistics.fmean(max(1.0, (w.x1 - w.x0) / max(1, len(w.text))) for w in row)
    parts = [clean_text(row[0].text).strip()]
    for prev, word in zip(row, row[1:], strict=False):
        gap = word.x0 - prev.x1
        spaces = 1 if gap < 2 * char_width else min(MAX_GAP_SPACES, max(2, round(gap / char_width)))
        parts.append(" " * spaces + clean_text(word.text).strip())
    confs = [w.conf for w in row if w.conf is not None]
    bbox = (
        round(min(w.x0 for w in row)),
        round(min(w.y0 for w in row)),
        round(max(w.x1 for w in row)),
        round(max(w.y1 for w in row)),
    )
    return Line(text="".join(parts), bbox=bbox, conf=statistics.fmean(confs) if confs else None)


def page_text(lines: Sequence[Line]) -> str:
    """The page's plain text, one line per row."""
    return "\n".join(line.text for line in lines)


def layout_json(
    lines: Sequence[Line], page_no: int, width: int, height: int, **extra: Any
) -> dict[str, Any]:
    """`pages.layout`: viewer image size plus lines with ids (`p3.l17`) and boxes."""
    return {
        "width": width,
        "height": height,
        "lines": [
            {
                "id": f"p{page_no}.l{i}",
                "text": line.text,
                "bbox": list(line.bbox),
                **({"conf": round(line.conf, 3)} if line.conf is not None else {}),
            }
            for i, line in enumerate(lines, start=1)
        ],
        **extra,
    }


def strip_document_tags(text: str) -> str:
    """Remove `<document` / `</document` so text can't open or close the prompt's data tags.

    Repeated until stable: one pass turns `<<documentdocument` into `<document`.
    """
    while True:
        stripped = _DOC_TAG.sub("", text)
        if stripped == text:
            return text
        text = stripped


def render_for_llm(pages: Sequence[tuple[int, Sequence[str]]]) -> str:
    """`=== page N ===` blocks with a line id per line, for the extraction prompt.

    Any `<document` / `</document` sequence is removed, so page content can't close or open
    the prompt's data tags.
    """
    out: list[str] = []
    for page_no, lines in pages:
        out.append(f"=== page {page_no} ===")
        for i, text in enumerate(lines, start=1):
            out.append(f"[p{page_no}.l{i}] {strip_document_tags(text)}")
    return "\n".join(out)


def find_on_page(lines: Sequence[str], needle: str, threshold: float = 90.0) -> Match | None:
    """The line that best contains `needle` (fuzzy, whitespace-insensitive), if good enough."""
    target = " ".join(needle.split())
    if not target:
        return None
    best: Match | None = None
    for i, text in enumerate(lines):
        score = fuzz.partial_ratio(target, " ".join(text.split()))
        if score >= threshold and (best is None or score > best.score):
            best = Match(line_index=i, score=score)
    return best
