"""Static prompt files and the one dynamic slot: the document text inside `<document>` tags.

The version comes from the file name (`extract_v1.md` -> "v1"); the sha256 of the file is
stored with every result, so eval runs and production rows can be compared exactly.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from app.pipeline.layout import strip_document_tags

PROMPTS_DIR = Path(__file__).parent / "prompts"


@dataclass(frozen=True)
class Prompt:
    name: str
    text: str
    version: str
    sha256: str


@cache
def load_prompt(name: str) -> Prompt:
    """`load_prompt("extract_v1")` -> the file's text, version and hash."""
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    return Prompt(
        name=name,
        text=text,
        version=name.rsplit("_", 1)[-1],
        sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def build_user_content(document_text: str, *, note: str | None = None) -> str:
    """Wrap untrusted text in data tags (breakout sequences removed again, defence in depth).

    `note` is a short message written by our own code (e.g. the recheck discrepancy), never
    document text, and goes outside the tags.
    """
    body = f"<document>\n{strip_document_tags(document_text)}\n</document>"
    return f"<note>{note}</note>\n{body}" if note else body
