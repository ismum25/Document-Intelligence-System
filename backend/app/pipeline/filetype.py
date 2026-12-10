"""Decide what a file really is from its bytes (never its name) and enforce the allow-list."""

from __future__ import annotations

import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

import charset_normalizer
import magic
import structlog

from app.core.errors import AppError, ErrorCode

log = structlog.get_logger(__name__)

Kind = Literal["pdf", "image", "xlsx", "xls", "csv"]

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLS_MIME = "application/vnd.ms-excel"
_DIRECT = {
    "application/pdf": "pdf",
    "image/jpeg": "image",
    "image/png": "image",
    "image/tiff": "image",
}
_ZIP_MIMES = {XLSX_MIME, "application/zip", "application/x-zip-compressed"}
_TEXT_MIMES = {"text/plain", "text/csv", "application/csv"}

ZIP_MAX_ENTRIES = 1000
ZIP_MAX_TOTAL_BYTES = 200 * 1024 * 1024
ZIP_MAX_RATIO = 100
ZIP_RATIO_MIN_BYTES = 1024 * 1024  # tiny repetitive XML parts compress well and are harmless
TEXT_SAMPLE_BYTES = 64 * 1024
CONTENT_TYPES_MAX_BYTES = 1_000_000
READ_CHUNK = 1024 * 1024
# What a hostile archive can raise besides BadZipFile: encrypted entries (RuntimeError),
# unsupported methods (NotImplementedError), broken streams (zlib.error, EOFError).
_ZIP_ERRORS = (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError, OSError,
               ValueError)  # fmt: skip


@dataclass(frozen=True)
class DetectedType:
    kind: Kind
    mime: str


def rejected(code: ErrorCode, detail: str) -> AppError:
    """The error a pipeline step raises for a bad file (recorded on the document)."""
    status = 413 if code is ErrorCode.FILE_TOO_LARGE else 422
    return AppError(code, status, detail)


def sniff(path: Path, *, deep: bool = False) -> DetectedType:
    """Classify `path` by content (libmagic + structure checks); raise for anything else.

    Allowed: PDF, JPEG/PNG/TIFF, XLSX (not macro-enabled), XLS, and CSV/plain text.
    Everything else is rejected, including SVG, HTML, XML, executables and archives.
    `deep` (workers) also decompresses every XLSX entry under a byte budget, so the
    archive's declared sizes are proven true before a parser trusts them.
    """
    if path.stat().st_size == 0:
        raise rejected(ErrorCode.EMPTY_DOCUMENT, "The file is empty")
    mime = magic.from_file(str(path), mime=True)
    if mime in _DIRECT:
        kind: Kind = "pdf" if mime == "application/pdf" else "image"
        return DetectedType(kind, mime)
    if mime in _ZIP_MIMES:
        return _sniff_xlsx(path, deep=deep)
    if mime == XLS_MIME:
        return DetectedType("xls", XLS_MIME)
    if mime in _TEXT_MIMES:
        return _sniff_text(path)
    raise rejected(ErrorCode.UNSUPPORTED_TYPE, f"Unsupported file type ({mime})")


def _sniff_xlsx(path: Path, *, deep: bool) -> DetectedType:
    # Safety first: only the central directory and 4-byte peeks, no decompression yet.
    check_zip_safety(path, deep=deep)
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
                raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Archives other than XLSX are rejected")
            with zf.open("[Content_Types].xml") as entry:  # bounded read, whatever it declares
                content_types = entry.read(CONTENT_TYPES_MAX_BYTES).lower()
    except _ZIP_ERRORS as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The workbook archive is damaged") from exc
    if b"macroenabled" in content_types or any(n.lower().endswith("vbaproject.bin") for n in names):
        raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Macro-enabled workbooks are rejected")
    return DetectedType("xlsx", XLSX_MIME)


def check_zip_safety(path: Path, *, deep: bool = False) -> None:
    """Raise ZIP_BOMB unless the archive is small, flat and sanely compressed.

    At most 1,000 entries, 200 MB uncompressed in total, a compression ratio of 100x or less
    per entry (entries over 1 MB), no absolute or `..` paths, and no archives inside. These
    checks read only the central directory (plus 4-byte peeks). With `deep`, every entry is
    also streamed through in 1 MB chunks: zipfile stops at the declared size and verifies the
    CRC, so a lying central directory fails here instead of inside a parser.
    """
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > ZIP_MAX_ENTRIES:
                raise rejected(ErrorCode.ZIP_BOMB, "Too many entries in the archive")
            total = 0
            for info in infos:
                parts = PurePosixPath(info.filename.replace("\\", "/")).parts
                if info.filename.startswith(("/", "\\")) or ".." in parts or ":" in info.filename:
                    raise rejected(ErrorCode.ZIP_BOMB, "Unsafe path inside the archive")
                total += info.file_size
                if total > ZIP_MAX_TOTAL_BYTES:
                    raise rejected(ErrorCode.ZIP_BOMB, "The archive expands to more than 200 MB")
                if info.file_size > ZIP_RATIO_MIN_BYTES and (
                    info.compress_size == 0 or info.file_size / info.compress_size > ZIP_MAX_RATIO
                ):
                    raise rejected(ErrorCode.ZIP_BOMB, "Suspicious compression ratio")
                if not info.is_dir() and info.file_size >= 4:
                    with zf.open(info) as entry:
                        if entry.read(4) == b"PK\x03\x04":
                            raise rejected(ErrorCode.ZIP_BOMB, "Nested archives are rejected")
        if deep:
            _verify_declared_sizes(path, infos)
    except _ZIP_ERRORS as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The workbook archive is damaged") from exc


def _verify_declared_sizes(path: Path, infos: list[zipfile.ZipInfo]) -> None:
    """Inflate every entry's raw bytes under a budget equal to its *declared* size.

    zipfile itself stops quietly at the declared size, but native parsers may inflate the whole
    stream, so a central directory that understates sizes would slip past every check above.
    Output is produced in bounded steps; one byte over the declared size is a ZIP_BOMB, and
    a short or CRC-mismatched entry is CORRUPT_FILE.
    """
    with path.open("rb") as fh:
        for info in infos:
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise rejected(ErrorCode.CORRUPT_FILE, "Unsupported compression in the archive")
            if info.flag_bits & 0x1:
                raise rejected(ErrorCode.CORRUPT_FILE, "Encrypted workbook entries are rejected")
            fh.seek(info.header_offset)
            header = fh.read(30)
            if len(header) != 30 or header[:4] != b"PK\x03\x04":
                raise rejected(ErrorCode.CORRUPT_FILE, "The workbook archive is damaged")
            name_len, extra_len = struct.unpack("<HH", header[26:30])
            fh.seek(info.header_offset + 30 + name_len + extra_len)
            inflater = (
                zlib.decompressobj(-15) if info.compress_type == zipfile.ZIP_DEFLATED else None
            )
            remaining, produced, crc = info.compress_size, 0, 0
            while remaining > 0:
                chunk = fh.read(min(READ_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                while chunk:
                    budget = info.file_size - produced + 1
                    if inflater is None:
                        out, chunk = chunk[:budget], chunk[budget:]
                    else:
                        out = inflater.decompress(chunk, min(budget, READ_CHUNK))
                        chunk = inflater.unconsumed_tail
                    produced += len(out)
                    crc = zlib.crc32(out, crc)
                    if produced > info.file_size:
                        raise rejected(ErrorCode.ZIP_BOMB, "An entry is larger than it declares")
                    if not out:
                        break
            if produced != info.file_size or crc != info.CRC:
                raise rejected(ErrorCode.CORRUPT_FILE, "The workbook archive is damaged")


def _sniff_text(path: Path) -> DetectedType:
    with path.open("rb") as fh:
        sample = fh.read(TEXT_SAMPLE_BYTES)
    if b"\x00" in sample and not sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Binary content is not a CSV")
    if sample.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Markup (HTML/XML/SVG) is rejected")
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A cut-off multi-byte character at the end of the sample is fine.
        if exc.start < len(sample) - 3 and charset_normalizer.from_bytes(sample).best() is None:
            raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Unreadable text encoding") from exc
    return DetectedType("csv", "text/csv")
