"""Build eval/dataset/real-public/combined/ten-real-invoices.pdf from the ten single receipts
(kept out of git: it is 6 MB and fully reproducible): `python -m eval.real_pack`."""

from __future__ import annotations

from pathlib import Path

import pymupdf

ROOT = Path(__file__).parent / "dataset" / "real-public"


def build() -> Path:
    out = ROOT / "combined" / "ten-real-invoices.pdf"
    out.parent.mkdir(exist_ok=True)
    merged = pymupdf.open()
    for single in sorted((ROOT / "pdfs").glob("invoice-*.pdf")):
        merged.insert_pdf(pymupdf.open(single))
    merged.save(out, deflate=True)
    return out


if __name__ == "__main__":
    path = build()
    print(f"Wrote {path} ({pymupdf.open(path).page_count} pages)")
