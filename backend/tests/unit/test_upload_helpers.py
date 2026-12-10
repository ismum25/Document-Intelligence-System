import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from app.api.routes.documents import content_disposition
from app.core.config import Settings
from app.core.errors import AppError
from app.services.uploads import sanitize_filename, scan_with_clamav
from app.workers.celery_app import TASK_QUEUES, celery_app


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\invoice.pdf", "invoice.pdf"),
        ('evil"\r\nX-Injected: 1.pdf', "evilX-Injected: 1.pdf"),
        ("", "upload"),
        (None, "upload"),
        ("..", "upload"),
        ("a" * 300 + ".pdf", "a" * 255),
    ],
)
def test_sanitize_filename(raw: str | None, clean: str) -> None:
    assert sanitize_filename(raw) == clean


def test_content_disposition_is_safe() -> None:
    header = content_disposition('rëport";\r\nSet-Cookie: x=1/..\\a.pdf')
    assert "\r" not in header and "\n" not in header
    assert header.startswith('attachment; filename="r_port') and "filename*=UTF-8''" in header
    assert header.count('"') == 2  # only the quotes around the ASCII fallback


@pytest.fixture
def fake_clamd() -> Iterator[tuple[str, list[bytes]]]:
    """A one-shot clamd that answers FOUND for EICAR and OK otherwise."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    replies: list[bytes] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                data = b""
                while not data.endswith(b"\0\0\0\0"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                verdict = (
                    b"stream: Eicar-Signature FOUND\0" if b"EICAR" in data else b"stream: OK\0"
                )
                replies.append(verdict)
                conn.sendall(verdict)

    threading.Thread(target=serve, daemon=True).start()
    yield f"127.0.0.1:{server.getsockname()[1]}", replies
    server.close()


def test_clamav_clean_infected_and_down(
    tmp_path: Path, fake_clamd: tuple[str, list[bytes]]
) -> None:
    address, _ = fake_clamd
    (tmp_path / "ok.pdf").write_bytes(b"%PDF-1.7 fine")
    scan_with_clamav(tmp_path / "ok.pdf", address)
    (tmp_path / "bad.pdf").write_bytes(b"X5O!P%@AP EICAR-STANDARD-ANTIVIRUS-TEST-FILE")
    with pytest.raises(AppError) as exc:
        scan_with_clamav(tmp_path / "bad.pdf", address)
    assert exc.value.code.value == "MALWARE_DETECTED"
    with pytest.raises(AppError) as exc:
        scan_with_clamav(tmp_path / "ok.pdf", "127.0.0.1:1")
    assert exc.value.http_status == 503


def test_celery_is_json_only_and_routed(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import celery_app as celery_module

    monkeypatch.setattr(celery_module, "get_settings", make_settings)  # no .env needed locally
    conf = celery_app.conf
    assert conf.task_serializer == "json" and conf.accept_content == ["json"]
    assert conf.result_serializer == "json"
    assert conf.task_acks_late and conf.task_reject_on_worker_lost
    assert conf.worker_prefetch_multiplier == 1
    assert conf.broker_transport_options["visibility_timeout"] == 3600
    assert (
        TASK_QUEUES["process_page_range"] == "cpu" and TASK_QUEUES["finalize_document"] == "default"
    )
