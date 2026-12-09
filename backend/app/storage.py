"""Content-addressed file storage for originals and derived page images."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import BinaryIO, Protocol

import structlog

from app.core.errors import AppError, ErrorCode

log = structlog.get_logger(__name__)

CHUNK_SIZE = 1024 * 1024
FILE_MODE = 0o600


@dataclass(frozen=True)
class StoredObject:
    key: str
    sha256: bytes
    size: int


class Storage(Protocol):
    def save_stream(self, stream: BinaryIO, max_bytes: int) -> StoredObject: ...
    def open(self, key: str) -> BinaryIO: ...
    def path(self, key: str) -> Path: ...
    def delete(self, key: str) -> None: ...


class LocalStorage:
    """Files under `root/objects/ab/cd/<sha256>`; keys are generated, never user filenames."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._tmp = self.root / "tmp"
        self._tmp.mkdir(parents=True, exist_ok=True, mode=0o700)

    def save_stream(self, stream: BinaryIO, max_bytes: int) -> StoredObject:
        """Stream to a temp file while hashing; abort past `max_bytes`; fsync; atomic rename."""
        digest = hashlib.sha256()
        size = 0
        fd, tmp_name = tempfile.mkstemp(dir=self._tmp)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out:
                os.fchmod(out.fileno(), FILE_MODE)
                while chunk := stream.read(CHUNK_SIZE):
                    size += len(chunk)
                    if size > max_bytes:
                        log.info("storage.too_large", max_bytes=max_bytes)
                        raise AppError(
                            ErrorCode.FILE_TOO_LARGE, 413, f"File is larger than {max_bytes} bytes"
                        )
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            hexdigest = digest.hexdigest()
            key = f"objects/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest}"
            final = self.path(key)
            final.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.replace(tmp_path, final)  # atomic on one filesystem; same bytes if it existed
            _fsync_dir(final.parent)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        log.debug("storage.saved", key=key, size=size)
        return StoredObject(key=key, sha256=digest.digest(), size=size)

    def open(self, key: str) -> BinaryIO:
        """Open a stored object for reading."""
        return self.path(key).open("rb")

    def path(self, key: str) -> Path:
        """Absolute path for `key`; raises ValueError if it would leave the storage root."""
        if not key or "\x00" in key or Path(key).is_absolute():
            raise ValueError("invalid storage key")
        resolved = (self.root / key).resolve()
        if not resolved.is_relative_to(self.root) or resolved == self.root:
            raise ValueError("storage key escapes the storage root")
        return resolved

    def sweep_tmp(self, max_age_s: int = 3600) -> int:
        """Remove temp files older than `max_age_s` (left when a process was killed mid-save)."""
        cutoff = time.time() - max_age_s
        removed = 0
        for entry in self._tmp.iterdir():
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        return removed

    def delete(self, key: str) -> None:
        """Remove an object; missing objects are fine (purge is idempotent).

        Keys are content-addressed, so identical uploads share one object: callers must first
        check that no unpurged document still references `key`.
        """
        self.path(key).unlink(missing_ok=True)


@cache
def get_storage(root: Path) -> LocalStorage:
    """The process-wide storage for STORAGE_ROOT."""
    return LocalStorage(root)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
