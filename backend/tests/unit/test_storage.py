import hashlib
import io
import os
import stat
from pathlib import Path

import pytest

from app.core.errors import AppError, ErrorCode
from app.storage import LocalStorage


class _ExplodingStream(io.BytesIO):
    """Fails halfway, like a dropped upload connection."""

    def read(self, size: int | None = -1) -> bytes:
        if self.tell() > 0:
            raise ConnectionError("client went away")
        return super().read(size)


def _leftovers(root: Path) -> list[Path]:
    return [p for p in (root / "tmp").iterdir()]


def test_save_is_content_addressed_private_and_atomic(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    data = b"%PDF-1.7 fake" * 1000
    obj = storage.save_stream(io.BytesIO(data), max_bytes=len(data))
    digest = hashlib.sha256(data).hexdigest()
    assert obj.key == f"objects/{digest[:2]}/{digest[2:4]}/{digest}"
    assert obj.sha256 == bytes.fromhex(digest)
    assert obj.size == len(data)
    path = storage.path(obj.key)
    assert path.read_bytes() == data
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert _leftovers(tmp_path) == []
    with storage.open(obj.key) as fh:
        assert fh.read(8) == b"%PDF-1.7"


def test_same_bytes_twice_is_idempotent(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    first = storage.save_stream(io.BytesIO(b"same bytes"), max_bytes=100)
    second = storage.save_stream(io.BytesIO(b"same bytes"), max_bytes=100)
    assert first == second
    assert storage.path(first.key).read_bytes() == b"same bytes"


def test_size_cutoff_aborts_and_leaves_nothing(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    with pytest.raises(AppError) as exc:
        storage.save_stream(io.BytesIO(b"x" * 101), max_bytes=100)
    assert exc.value.code is ErrorCode.FILE_TOO_LARGE
    assert exc.value.http_status == 413
    assert _leftovers(tmp_path) == []
    assert not (tmp_path / "objects").exists()


def test_failed_stream_leaves_no_partial_file(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    with pytest.raises(ConnectionError):
        storage.save_stream(_ExplodingStream(b"y" * (3 * 1024 * 1024)), max_bytes=10**9)
    assert _leftovers(tmp_path) == []
    assert not (tmp_path / "objects").exists()


@pytest.mark.parametrize(
    "key",
    ["../outside", "objects/../../outside", "/etc/passwd", "", ".", "objects/\x00x"],
)
def test_keys_cannot_escape_the_root(tmp_path: Path, key: str) -> None:
    storage = LocalStorage(tmp_path / "root")
    with pytest.raises(ValueError, match="storage key"):
        storage.path(key)


def test_symlink_escape_blocked(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "root")
    (tmp_path / "root" / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="escapes"):
        storage.path("link/secret")


def test_delete_is_idempotent(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    obj = storage.save_stream(io.BytesIO(b"bye"), max_bytes=10)
    storage.delete(obj.key)
    storage.delete(obj.key)
    assert not storage.path(obj.key).exists()
