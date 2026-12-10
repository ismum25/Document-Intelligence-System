"""Synthetic labelled invoices: `python -m eval.generate_dataset --count 150 --seed 7`.

Faker (several locales) fills 8 Jinja2 layouts (autoescape on), rendered to PDF with PyMuPDF's
HTML Story engine (no network, no external resources). Each invoice keeps its exact truth.
Variants: digital PDF, scanned PDF (degraded), phone photo (JPG/PNG/TIFF), multi-invoice PDFs,
ledgers (XLSX/XLS/CSV) with deliberate mismatches, and broken files. Injected faults: missing
tax line, wrong total, exact and near duplicates. Writes files plus `manifest.json`.
"""

from __future__ import annotations

import io
import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Any

import cv2
import jinja2
import numpy as np
import pymupdf
import typer
from babel import Locale
from babel.dates import format_date
from babel.numbers import format_decimal
from faker import Faker

from eval.degrade import degrade, photo
from eval.labels import FileLabel, InvoiceLabel, LineLabel, Manifest
from eval.ledgers import write_ledger

HERE = Path(__file__).parent
CENT = Decimal("0.01")
FONT_DIR = "/usr/share/fonts/truetype/dejavu"
EMPTY_PDF = HERE.parent / "backend" / "tests" / "fixtures" / "empty.pdf"  # a zero-page PDF


@dataclass(frozen=True)
class Layout:
    locale: str
    currency: str
    symbol: str
    date_format: str
    tax_rates: tuple[int, ...]
    heldout: bool = False


LAYOUTS: dict[str, Layout] = {
    "classic_en": Layout("en_US", "USD", "$", "MMM d, y", (0, 5, 7, 10)),
    "modern_gb": Layout("en_GB", "GBP", "£", "d MMMM y", (20,)),
    "de_rechnung": Layout("de_DE", "EUR", "€", "dd.MM.y", (19, 7)),
    "fr_facture": Layout("fr_FR", "EUR", "€", "dd/MM/y", (20, 10)),
    "minimal_en": Layout("en_US", "USD", "$", "y-MM-dd", (0, 5, 10)),
    "boxed_en": Layout("en_GB", "GBP", "£", "dd/MM/y", (20,)),
    # Held out: never looked at while tuning prompts; reported separately.
    "ru_schet": Layout("ru_RU", "RUB", "₽", "dd.MM.y", (20,), heldout=True),
    "twocol_in": Layout("en_IN", "INR", "₹", "dd-MMM-y", (5, 12, 18), heldout=True),
}
ITEMS = {
    "en": ["Consulting services", "Software licence", "Cloud hosting", "Office chairs",
           "Printer toner", "Maintenance contract", "Training workshop", "Network switches",
           "Laptop stand", "Translation services", "Courier delivery", "Design work"],
    "de": ["Beratungsleistung", "Softwarelizenz", "Wartung Druckerpark", "Büromöbel",
           "Schulung", "Reinigung", "Fahrtkosten", "Netzwerktechnik"],
    "fr": ["Prestation de conseil", "Licence logicielle", "Maintenance", "Fournitures de bureau",
           "Formation", "Transport", "Hébergement web"],
    "ru": ["Консультационные услуги", "Лицензия на ПО", "Обслуживание оборудования",
           "Канцелярские товары", "Доставка"],
}  # fmt: skip


@dataclass
class Invoice:
    number: str
    issued: date
    supplier: dict[str, str]
    customer: dict[str, str]
    lines: list[dict[str, Decimal]]
    descriptions: list[str]
    tax_rate: int
    show_tax: bool = True
    total_delta: Decimal = Decimal(0)
    pages: int = 1
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def subtotal(self) -> Decimal:
        return sum((ln["amount"] for ln in self.lines), Decimal(0))

    @property
    def tax(self) -> Decimal | None:
        if not self.show_tax:
            return None
        return (self.subtotal * self.tax_rate / 100).quantize(CENT, ROUND_HALF_UP)

    @property
    def total(self) -> Decimal:
        return self.subtotal + (self.tax or Decimal(0)) + self.total_delta


def _money_pattern(locale: str) -> str:
    pattern = str(Locale.parse(locale).decimal_formats[None].pattern)
    return pattern.split(";")[0].split(".")[0] + ".00"


def _fmt(value: Decimal, locale: str) -> str:
    return format_decimal(value, format=_money_pattern(locale), locale=locale)


def _qty(value: Decimal, locale: str) -> str:
    return format_decimal(value, format="#,##0.##", locale=locale)


def make_invoice(rng: random.Random, fakers: dict[str, Faker], layout: Layout) -> Invoice:
    fake = fakers[layout.locale]
    lang = layout.locale[:2] if layout.locale[:2] in ITEMS else "en"
    lines = []
    descriptions = []
    for desc in rng.sample(ITEMS[lang], rng.randint(1, 4)):
        qty = Decimal(rng.choice([1, 1, 2, 3, 5, 10, 12])) if rng.random() < 0.85 else Decimal("2.5")
        price = Decimal(rng.randint(500, 90_000)) / 100
        lines.append({"quantity": qty, "unit_price": price, "amount": (qty * price).quantize(CENT)})
        descriptions.append(desc)
    issued = date(2026, 1, 1) + timedelta(days=rng.randint(0, 300))
    return Invoice(
        number=f"{rng.choice(['INV', 'RE', 'FA', 'SC', 'TI'])}-{issued.year}-{rng.randint(1000, 99999)}",
        issued=issued,
        supplier={"name": fake.company(), "address": fake.address().replace("\n", ", ")},
        customer={"name": fake.company(), "address": fake.address().replace("\n", ", ")},
        lines=lines,
        descriptions=descriptions,
        tax_rate=rng.choice(layout.tax_rates),
    )


def _env() -> jinja2.Environment:
    return jinja2.Environment(  # noqa: S701 (autoescape is on)
        loader=jinja2.FileSystemLoader(HERE / "templates"),
        autoescape=jinja2.select_autoescape(["j2", "html"]),
        undefined=jinja2.StrictUndefined,
    )


def render_pdf(inv: Invoice, template: str, layout: Layout) -> bytes:
    """HTML layout -> PDF bytes (PyMuPDF Story: no network, DejaVu for non-Latin scripts)."""
    loc = layout.locale
    html = (
        _env()
        .get_template(f"{template}.html.j2")
        .render(
            number=inv.number,
            date=format_date(inv.issued, layout.date_format, locale=loc),
            supplier=inv.supplier,
            customer=inv.customer,
            lines=[
                {
                    "description": d,
                    "quantity": _qty(ln["quantity"], loc),
                    "unit_price": _fmt(ln["unit_price"], loc),
                    "amount": _fmt(ln["amount"], loc),
                }
                for d, ln in zip(inv.descriptions, inv.lines, strict=True)
            ],  # fmt: skip
            subtotal=_fmt(inv.subtotal, loc),
            tax=_fmt(inv.tax, loc) if inv.tax is not None else None,
            tax_rate=inv.tax_rate,
            total=_fmt(inv.total, loc),
            currency=layout.currency,
            symbol=layout.symbol,
        )
    )
    css = (HERE / "templates" / "_base.css").read_text()
    css += "@font-face {font-family: dv; src: url(DejaVuSans.ttf);} body {font-family: dv;}"
    archive = pymupdf.Archive(FONT_DIR)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    story = pymupdf.Story(html=html, user_css=css, archive=archive)
    page = pymupdf.paper_rect("a4")
    more = True
    pages = 0
    while more:
        device = writer.begin_page(page)
        more, _ = story.place(page + (42, 42, -42, -42))
        story.draw(device)
        writer.end_page()
        pages += 1
    writer.close()
    inv.pages = pages
    return buf.getvalue()


def label_of(inv: Invoice, layout: Layout, page_start: int = 1) -> InvoiceLabel:
    return InvoiceLabel(
        invoice_number=inv.number,
        invoice_date=inv.issued.isoformat(),
        supplier_name=inv.supplier["name"],
        customer_name=inv.customer["name"],
        subtotal=str(inv.subtotal),
        tax=str(inv.tax) if inv.tax is not None else None,
        total=str(inv.total),
        currency=layout.currency,
        line_items=[
            LineLabel(
                description=d,
                quantity=str(ln["quantity"].normalize()),
                unit_price=str(ln["unit_price"]),
                amount=str(ln["amount"]),
            )
            for d, ln in zip(inv.descriptions, inv.lines, strict=True)
        ],  # fmt: skip
        page_start=page_start,
        page_end=page_start + inv.pages - 1,
    )


def _page_images(pdf: bytes, dpi: int = 150) -> list[np.ndarray]:
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    out = []
    for page in doc:
        pix = page.get_pixmap(dpi=dpi)
        out.append(np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[..., :3].copy())
    return out


def scanned_pdf(pdf: bytes, level: str, rng: np.random.Generator) -> bytes:
    """An image-only PDF of degraded page renders (no text layer: OCR has to read it)."""
    out = pymupdf.open()
    for img in _page_images(pdf):
        ok, png = cv2.imencode(".png", degrade(img, level, rng))  # type: ignore[arg-type]
        page = out.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=png.tobytes())
    return out.tobytes(deflate=True)


def photo_file(pdf: bytes, ext: str, rng: np.random.Generator) -> bytes:
    shots = [photo(img, rng) for img in _page_images(pdf)]
    if ext == ".tiff":
        from PIL import Image

        frames = [Image.fromarray(cv2.cvtColor(s, cv2.COLOR_BGR2RGB)) for s in shots]
        buf = io.BytesIO()
        frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:], compression="tiff_deflate")
        return buf.getvalue()
    ok, data = cv2.imencode(ext, shots[0], [cv2.IMWRITE_JPEG_QUALITY, 80] if ext == ".jpg" else [])
    return data.tobytes()


def generate(count: int, seed: int, out: Path, stress: bool = False) -> Manifest:
    rng = random.Random(seed)  # noqa: S311 (reproducible test data, not security)
    nprng = np.random.default_rng(seed)
    fakers = {layout.locale: Faker(layout.locale) for layout in LAYOUTS.values()}
    for i, fake in enumerate(fakers.values()):
        fake.seed_instance(seed + i)
    out.mkdir(parents=True, exist_ok=True)  # files are overwritten; the manifest lists this run's
    files: list[FileLabel] = []
    names = list(LAYOUTS)
    made: list[tuple[Invoice, str, bytes]] = []
    sent: dict[str, bytes] = {}  # invoice number -> the bytes uploaded for it

    def split_of(template: str) -> str:
        return "heldout" if LAYOUTS[template].heldout else "tuning"

    def fresh(template: str) -> tuple[Invoice, str, bytes]:
        """A new clean invoice (not a copy of one already in the set)."""
        inv = make_invoice(rng, fakers, LAYOUTS[template])
        return inv, template, render_pdf(inv, template, LAYOUTS[template])

    for n in range(count):
        template = names[n % len(names)]
        layout = LAYOUTS[template]
        inv = make_invoice(rng, fakers, layout)
        issues: list[str] = []
        roll = rng.random()
        if roll < 0.12:
            inv.show_tax = False  # truth: tax is null, total = subtotal
        elif roll < 0.22:
            inv.total_delta = Decimal(rng.choice(["10.00", "-5.00", "100.00", "0.90"]))
            issues.append("TOTAL_MISMATCH")
        pdf = render_pdf(inv, template, layout)
        made.append((inv, template, pdf))
        kind_roll = rng.random()
        stem = f"{n:04d}_{template}"
        if kind_roll < 0.55:
            name, data, kind, variant = f"{stem}.pdf", pdf, "pdf", "digital"
        elif kind_roll < 0.82:
            level = rng.choice(["light", "medium", "heavy"])
            name, data, kind, variant = (
                f"{stem}_scan_{level}.pdf",
                scanned_pdf(pdf, level, nprng),
                "pdf",
                "scanned",
            )
        else:
            ext = ".tiff" if inv.pages > 1 else rng.choice([".jpg", ".png", ".tiff"])
            name, data, kind, variant = (
                f"{stem}_photo{ext}",
                photo_file(pdf, ext, nprng),
                "image",
                "photo",
            )
        (out / name).write_bytes(data)
        sent[inv.number] = data
        files.append(FileLabel(file=name, kind=kind, split=split_of(template), variant=variant,  # type: ignore[arg-type]
                               template=template, locale=layout.locale,
                               invoices=[label_of(inv, layout)], expected_issues=issues))  # fmt: skip

    # Multi-invoice batch PDFs: three invoices each, for segmentation.
    for m in range(3):
        merged = pymupdf.open()
        labels = []
        for inv, template, pdf in (fresh(rng.choice(names)) for _ in range(3)):
            labels.append(label_of(inv, LAYOUTS[template], page_start=merged.page_count + 1))
            merged.insert_pdf(pymupdf.open(stream=pdf, filetype="pdf"))
        name = f"multi_{m}.pdf"
        (out / name).write_bytes(merged.tobytes())
        files.append(FileLabel(file=name, kind="pdf", split="tuning", variant="multi",
                               invoices=labels))  # fmt: skip

    # Ledgers, each uploaded in its own batch with the PDFs it lists (one total mismatched).
    for b, ext in enumerate([".xlsx", ".csv", ".xls"], start=1):
        western = [t for t in names if LAYOUTS[t].currency in ("EUR", "GBP", "USD")]
        group = [fresh(rng.choice(western)) for _ in range(3)]
        rows, row_labels = [], []
        for i, (inv, template, pdf) in enumerate(group):
            layout = LAYOUTS[template]
            total = inv.total + (Decimal("5.00") if i == 0 else 0)  # the deliberate mismatch
            rows.append([inv.number, inv.issued.isoformat(), inv.supplier["name"], str(inv.subtotal),
                         str(inv.tax or Decimal("0.00")), str(total), layout.currency])  # fmt: skip
            row_labels.append(InvoiceLabel(
                invoice_number=inv.number, invoice_date=inv.issued.isoformat(),
                supplier_name=inv.supplier["name"], customer_name=None, subtotal=str(inv.subtotal),
                tax=str(inv.tax or Decimal("0.00")), total=str(total), currency=layout.currency,
                sheet_row=i + 2,
            ))  # fmt: skip
            pdf_name = f"ledger{b}_{i}_{template}.pdf"
            (out / pdf_name).write_bytes(pdf)
            files.append(FileLabel(
                file=pdf_name, kind="pdf", split=split_of(template), variant="digital",
                template=template, locale=layout.locale, batch=b,
                invoices=[label_of(inv, layout)],
                expected_issues=["RECON_AMOUNT_MISMATCH"] if i == 0 else [],
            ))  # fmt: skip
        name = f"ledger{b}{ext}"
        write_ledger(out / name, rows)
        files.append(FileLabel(file=name, kind=ext[1:] if ext != ".csv" else "csv", split="tuning",  # type: ignore[arg-type]
                               variant="ledger", batch=b, invoices=row_labels))  # fmt: skip

    # Exact and near duplicates, uploaded last (after their originals finished).
    last = 4
    for d, (inv, template, _pdf) in enumerate(rng.sample(made, 6)):
        layout = LAYOUTS[template]
        exact = d % 2 == 0
        original = sent[inv.number]
        ext = ".pdf" if original[:4] == b"%PDF" else ".img"
        name = f"dup_{d}_{template}{ext if exact else '.pdf'}"
        if exact:  # byte-identical re-upload of what was sent
            (out / name).write_bytes(original)
            issues = ["DUPLICATE_INVOICE", "DUPLICATE_FILE"]
            label = label_of(inv, layout)
        else:  # same supplier and total, 2 days later, another number
            near = Invoice(number=inv.number + "B", issued=inv.issued + timedelta(days=2),
                           supplier=inv.supplier, customer=inv.customer, lines=inv.lines,
                           descriptions=inv.descriptions, tax_rate=inv.tax_rate,
                           show_tax=inv.show_tax, total_delta=inv.total_delta)  # fmt: skip
            (out / name).write_bytes(render_pdf(near, template, layout))
            issues = ["POSSIBLE_DUPLICATE"]
            label = label_of(near, layout)
        if inv.total_delta:  # the original printed a wrong total; so does its copy
            issues.append("TOTAL_MISMATCH")
        kind = "pdf" if name.endswith(".pdf") else "image"
        files.append(FileLabel(file=name, kind=kind, split=split_of(template), variant="digital",
                               template=template, locale=layout.locale, batch=last,
                               invoices=[label], expected_issues=issues))  # fmt: skip

    # Broken files: each must fail with a specific error code, never crash a worker.
    good = made[0][2]
    broken = {
        "broken_corrupt.pdf": (
            good[:200] + bytes(rng.randrange(256) for _ in range(3000)),
            "CORRUPT_FILE",
        ),
        "broken_truncated.pdf": (good[: len(good) * 2 // 5], "CORRUPT_FILE"),
        "broken_encrypted.pdf": (_encrypted(good), "ENCRYPTED_PDF"),
        "broken_empty.pdf": (EMPTY_PDF.read_bytes(), "EMPTY_DOCUMENT"),
        # HTML named .pdf: content sniffing refuses it whatever the extension says.
        "broken_html_as.pdf": (b"<!DOCTYPE html><html><body><script>alert(1)</script>Invoice</body></html>", "UNSUPPORTED_TYPE"),
    }
    for name, (data, code) in broken.items():
        (out / name).write_bytes(data)
        files.append(FileLabel(file=name, kind="pdf", split="tuning", variant="broken",
                               expect_error_code=code))  # fmt: skip

    if stress:  # ~1,000 pages: throughput and fan-out, not accuracy
        big = pymupdf.open()
        labels = []
        while big.page_count < 1000:
            inv, template, pdf = made[len(labels) % len(made)]
            labels.append(label_of(inv, LAYOUTS[template], page_start=big.page_count + 1))
            big.insert_pdf(pymupdf.open(stream=pdf, filetype="pdf"))
        (out / "stress_1000p.pdf").write_bytes(big.tobytes(deflate=True))
        files.append(FileLabel(file="stress_1000p.pdf", kind="pdf", split="tuning", variant="stress",
                               batch=last + 1, invoices=labels))  # fmt: skip

    manifest = Manifest(seed=seed, count=count, files=files,
                        heldout_templates=[t for t, lay in LAYOUTS.items() if lay.heldout])  # fmt: skip
    (out / "manifest.json").write_text(manifest.model_dump_json(indent=2))
    return manifest


def _encrypted(pdf: bytes) -> bytes:
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")


def main(
    count: Annotated[int, typer.Option(help="Single-invoice documents to generate")] = 150,
    seed: Annotated[int, typer.Option(help="Same seed, same dataset")] = 7,
    out: Annotated[Path, typer.Option(help="Output folder")] = HERE / "dataset" / "synthetic",
    stress: Annotated[bool, typer.Option(help="Add a ~1,000-page stress file")] = False,
) -> None:
    manifest = generate(count, seed, out, stress)
    kinds: dict[str, int] = {}
    for f in manifest.files:
        kinds[f.variant] = kinds.get(f.variant, 0) + 1
    typer.echo(f"Wrote {len(manifest.files)} files to {out}: {kinds}")


if __name__ == "__main__":
    typer.run(main)
