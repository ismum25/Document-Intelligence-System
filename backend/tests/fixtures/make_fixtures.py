"""Generate the small test fixtures committed next to this file (`make fixtures`).

Good files: digital/scanned/multi-invoice PDFs, JPEG, PNG, multi-frame TIFF, XLSX (two sheets,
merged cells), XLS, and a cp1252 CSV with `;`. Bad files: a renamed EXE, SVG and HTML with
script, zip-bomb / nested-zip / macro XLSX, a decompression-bomb PNG, corrupt, encrypted and
empty PDFs, and an empty CSV. Nothing here is a real invoice.
"""

from __future__ import annotations

import datetime as dt
import io
import random
import struct
import zipfile
import zlib
from pathlib import Path

import openpyxl
import pikepdf
import pymupdf
import xlwt
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent

INVOICE_LINES = [
    "ACME GmbH",
    "INVOICE",
    "Invoice No: INV-2026-001",
    "Date: 2026-03-14",
    "Bill to: Globex Corporation",
    "Description            Qty   Unit price     Amount",
    "Consulting services     10       100.00   1,000.00",
    "Subtotal                                  1,000.00",
    "VAT 19%                                     190.00",
    "Total                                 1,190.00 EUR",
]
FIXED_DATE = "D:20260101000000Z"


def _pdf_save(doc: pymupdf.Document, path: Path) -> None:
    doc.set_metadata({"creationDate": FIXED_DATE, "modDate": FIXED_DATE, "producer": "fixtures"})
    doc.save(path, garbage=4, deflate=True, no_new_id=True)
    doc.close()


def digital_pdf(path: Path, pages: list[list[str]]) -> None:
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page(width=595, height=842)
        for i, line in enumerate(lines):
            page.insert_text((60, 80 + i * 22), line, fontname="cour", fontsize=11)
    _pdf_save(doc, path)


def invoice_image(lines: list[str], *, width: int = 1400, size: int = 34, skew: float = 0.0,
                  noise: bool = False) -> Image.Image:  # fmt: skip
    font = ImageFont.load_default(size=size)
    height = 120 + len(lines) * int(size * 1.9)
    img = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        draw.text((70, 60 + i * int(size * 1.9)), line, fill=0, font=font)
    if skew:
        img = img.rotate(skew, expand=False, fillcolor=255, resample=Image.Resampling.BICUBIC)
    if noise:
        rng = random.Random(7)  # noqa: S311 (deterministic test noise)
        px = img.load()
        for _ in range(width * height // 60):
            x, y = rng.randrange(width), rng.randrange(height)
            px[x, y] = rng.choice((0, 90, 200))  # type: ignore[index]
        img = img.filter(ImageFilter.GaussianBlur(0.6))
    return img


def scanned_pdf(path: Path) -> None:
    img = invoice_image(INVOICE_LINES, width=1600, size=40, skew=1.5, noise=True)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=80)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(
        pymupdf.Rect(20, 20, 575, 20 + 555 * img.height / img.width), stream=buf.getvalue()
    )
    _pdf_save(doc, path)


def xlsx_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    inv = wb.active
    inv.title = "Invoice"
    inv["A1"] = "ACME GmbH — INVOICE"
    inv.merge_cells("A1:D1")
    rows = [
        ("Invoice No", "INV-2026-002"), ("Date", dt.date(2026, 3, 15)),
        ("Bill to", "Globex Corporation"), ("Subtotal", 500.0), ("VAT", 95.0), ("Total", 595.0),
    ]  # fmt: skip
    for r, (label, value) in enumerate(rows, start=3):
        inv.cell(row=r, column=1, value=label)
        inv.cell(row=r, column=2, value=value)
    ledger = wb.create_sheet("Ledger")
    ledger.append(["Invoice No", "Invoice Date", "Supplier", "Net", "VAT", "Total", "Currency"])
    for i in range(1, 4):
        ledger.append([f"INV-2026-00{i}", dt.date(2026, 3, 13 + i), "Acme GmbH",
                       1000.0 * i, 190.0 * i, 1190.0 * i, "EUR"])  # fmt: skip
    wb.properties.created = dt.datetime(2026, 1, 1)
    wb.save(path)


def xls_ledger(path: Path) -> None:
    book = xlwt.Workbook()
    sheet = book.add_sheet("Ledger")
    header = ["Invoice No", "Invoice Date", "Supplier", "Total", "Currency"]
    for c, value in enumerate(header):
        sheet.write(0, c, value)
    for r in range(1, 4):
        for c, value in enumerate(
            [f"INV-2026-01{r}", f"2026-03-{10 + r}", "Initech Ltd", 250.5 * r, "GBP"]
        ):
            sheet.write(r, c, value)
    book.save(str(path))


def cp1252_csv(path: Path) -> None:
    text = (
        "Rechnungsnr;Datum;Lieferant;Betrag;Währung\r\n"
        "RE-1001;14.03.2026;Müller & Söhne GmbH;1.190,00;EUR\r\n"
        "RE-1002;15.03.2026;Bäckerei Größe;59,50 €;EUR\r\n"
    )
    path.write_bytes(text.encode("cp1252"))


def _xlsx_with_extras(
    path: Path, extras: dict[str, bytes], content_type_patch: bytes = b""
) -> None:
    buf = io.BytesIO()
    openpyxl.Workbook().save(buf)
    with zipfile.ZipFile(buf) as src, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "[Content_Types].xml" and content_type_patch:
                data = data.replace(b"</Types>", content_type_patch + b"</Types>")
            dst.writestr(info, data)
        for name, data in extras.items():
            dst.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def bomb_png(path: Path) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    ihdr = struct.pack(">IIBBBBB", 20_000, 20_000, 8, 0, 0, 0, 0)  # 400 Mpx greyscale
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\0" * 1024))
        + chunk(b"IEND", b"")
    )  # fmt: skip


def main() -> None:
    random.seed(7)
    digital_pdf(HERE / "digital_invoice.pdf", [INVOICE_LINES])
    second = [
        line.replace("INV-2026-001", "INV-2026-003").replace("ACME", "INITECH")
        for line in INVOICE_LINES
    ]
    digital_pdf(
        HERE / "multi_invoice.pdf",
        [INVOICE_LINES[:6] + ["Page 1 of 2"], INVOICE_LINES[6:] + ["Page 2 of 2"], second],
    )
    scanned_pdf(HERE / "scanned_invoice.pdf")
    photo = invoice_image(INVOICE_LINES, skew=-2.0, noise=True).convert("RGB")
    photo.save(HERE / "invoice.jpg", quality=85)
    invoice_image(INVOICE_LINES).save(HERE / "invoice.png", optimize=True)
    frames = [invoice_image(INVOICE_LINES[:5]), invoice_image(INVOICE_LINES[5:])]
    frames[0].save(HERE / "invoice_multipage.tiff", save_all=True, append_images=frames[1:],
                   compression="tiff_lzw")  # fmt: skip
    xlsx_workbook(HERE / "workbook.xlsx")
    xls_ledger(HERE / "ledger.xls")
    cp1252_csv(HERE / "ledger_cp1252.csv")

    (HERE / "renamed_exe.pdf").write_bytes(b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 56
                                          + b"PE\x00\x00" + bytes(range(256)) * 4)  # fmt: skip
    (HERE / "script.svg").write_bytes(
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(document.cookie)</script></svg>'
    )
    (HERE / "polyglot.html").write_bytes(
        b"<!DOCTYPE html><html><body><script>fetch('/api/v1/auth/me')</script>"
        b"INVOICE Total 1,190.00 EUR</body></html>"
    )
    _xlsx_with_extras(HERE / "zipbomb.xlsx", {"xl/media/image1.bin": b"\0" * (50 * 1024 * 1024)})
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("payload.txt", b"nested")
    _xlsx_with_extras(HERE / "nested_zip.xlsx", {"xl/embeddings/inner.zip": inner.getvalue()})
    _xlsx_with_extras(
        HERE / "macro.xlsm",
        {"xl/vbaProject.bin": b"\xd0\xcf\x11\xe0fake-vba"},
        b'<Override PartName="/xl/workbook.xml" '
        b'ContentType="application/vnd.ms-excel.sheet.macroEnabled.main+xml"/>',
    )
    bomb_png(HERE / "bomb.png")
    rng = random.Random(11)  # noqa: S311
    (HERE / "corrupt.pdf").write_bytes(
        b"%PDF-1.7\n" + bytes(rng.randrange(256) for _ in range(4096))
    )
    with pikepdf.open(HERE / "digital_invoice.pdf") as pdf:
        pdf.save(
            HERE / "encrypted.pdf", encryption=pikepdf.Encryption(user="secret-user", owner="o")
        )
    pikepdf.new().save(HERE / "empty.pdf")
    (HERE / "empty.csv").write_bytes(b"")
    for p in sorted(HERE.iterdir()):
        if p.suffix not in (".py",) and p.is_file():
            print(f"{p.name:28} {p.stat().st_size:>9} bytes")  # noqa: T201


if __name__ == "__main__":
    main()
