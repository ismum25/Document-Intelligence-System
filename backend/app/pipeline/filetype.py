"""Decide what a file really is from its bytes (never its name) and enforce the allow-list."""

from __future__ import annotations

import zipfile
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


@dataclass(frozen=True)
class DetectedType:
    kind: Kind
    mime: str


def rejected(code: ErrorCode, detail: str) -> AppError:
    """The error a pipeline step raises for a bad file (recorded on the document)."""
    status = 413 if code is ErrorCode.FILE_TOO_LARGE else 422
    return AppError(code, status, detail)


def sniff(path: Path) -> DetectedType:
    """Classify `path` by content (libmagic + structure checks); raise for anything else.

    Allowed: PDF, JPEG/PNG/TIFF, XLSX (not macro-enabled), XLS, and CSV/plain text.
    Everything else is rejected, including SVG, HTML, XML, executables and archives.
    """
    if path.stat().st_size == 0:
        raise rejected(ErrorCode.EMPTY_DOCUMENT, "The file is empty")
    mime = magic.from_file(str(path), mime=True)
    if mime in _DIRECT:
        kind: Kind = "pdf" if mime == "application/pdf" else "image"
        return DetectedType(kind, mime)
    if mime in _ZIP_MIMES:
        return _sniff_xlsx(path)
    if mime == XLS_MIME:
        return DetectedType("xls", XLS_MIME)
    if mime in _TEXT_MIMES:
        return _sniff_text(path)
    raise rejected(ErrorCode.UNSUPPORTED_TYPE, f"Unsupported file type ({mime})")


def _sniff_xlsx(path: Path) -> DetectedType:
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
                raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Archives other than XLSX are rejected")
            content_types = zf.read("[Content_Types].xml")[:1_000_000].lower()
    except zipfile.BadZipFile as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The workbook archive is damaged") from exc
    if b"macroenabled" in content_types or any(n.lower().endswith("vbaproject.bin") for n in names):
        raise rejected(ErrorCode.UNSUPPORTED_TYPE, "Macro-enabled workbooks are rejected")
    check_zip_safety(path)
    return DetectedType("xlsx", XLSX_MIME)


def check_zip_safety(path: Path) -> None:
    """Raise ZIP_BOMB unless the archive is small, flat and sanely compressed.

    At most 1,000 entries, 200 MB uncompressed in total, a compression ratio of 100x or less
    per entry (entries over 1 MB), no absolute or `..` paths, and no archives inside.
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
    except zipfile.BadZipFile as exc:
        raise rejected(ErrorCode.CORRUPT_FILE, "The workbook archive is damaged") from exc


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
