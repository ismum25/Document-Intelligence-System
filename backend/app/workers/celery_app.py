"""Celery configuration. JSON only (pickle on a reachable broker is remote code execution).

The API and CLI only *send* tasks by name (`enqueue`), so they never import the pipeline and
its native libraries; workers import `app.workers.tasks` via `include`.
"""

from __future__ import annotations

import logging
from typing import Any

import structlog
from celery import Celery, signals
from celery.schedules import crontab
from kombu.entity import Exchange, Queue

from app.core.config import get_settings
from app.core.logging import configure_logging

log = structlog.get_logger(__name__)

# Queues: cpu (ingest, page ranges, OCR, sheets); io (everything that calls an LLM, the only
# pool with internet egress); default (validation, indexing, finalize, retention).
TASK_QUEUES: dict[str, str] = {
    "ingest_document": "cpu",
    "process_page_range": "cpu",
    "segment_document": "io",
    "extract_segment": "io",
    "validate_document": "default",
    "index_document": "default",
    "finalize_document": "default",
    "purge_originals": "default",
}
QUEUES = ("cpu", "io", "default")

celery_app = Celery("docintel", include=["app.workers.tasks"])


def _config() -> dict[str, Any]:
    settings = get_settings()
    redis_url = settings.redis_url.get_secret_value()
    return {
        "broker_url": redis_url,
        "result_backend": redis_url,
        "task_ignore_result": True,  # tasks report through the DB, not results
        "task_serializer": "json",
        "result_serializer": "json",
        "accept_content": ["json"],
        "task_acks_late": True,
        "task_reject_on_worker_lost": True,
        "worker_prefetch_multiplier": 1,
        "broker_transport_options": {"visibility_timeout": 3600},
        "broker_connection_retry_on_startup": True,
        "worker_max_tasks_per_child": 50,
        # Own exchange and routing key per queue: with a shared "default" key a direct exchange
        # would copy every task into all three queues.
        "task_queues": [
            Queue(name, Exchange(name, type="direct"), routing_key=name) for name in QUEUES
        ],
        "task_default_queue": "default",
        "task_routes": {name: {"queue": queue} for name, queue in TASK_QUEUES.items()},
        "worker_hijack_root_logger": False,
        "worker_send_task_events": True,  # Flower
        "task_send_sent_event": True,
        "timezone": "UTC",
        "beat_schedule": {
            "purge-originals": {
                "task": "purge_originals",
                "schedule": crontab(hour=3, minute=0),
                "args": [settings.retention_days],
            }
        },
    }


celery_app.add_defaults(_config)  # lazy: settings are read on first use, not at import


@signals.setup_logging.connect
def _setup_logging(**_: Any) -> None:
    # Connecting here stops Celery from configuring logging itself: its records go through
    # our structlog pipeline (redaction included).
    configure_logging(get_settings())
    # Celery's own "succeeded in"/"retry" lines duplicate task.end/task.retry and can carry
    # exception reprs; keep only its warnings and errors.
    logging.getLogger("celery.app.trace").setLevel(logging.WARNING)


@signals.worker_init.connect
def _check_ocr_engine(**_: Any) -> None:
    # A misconfigured OCR engine stops the worker at start instead of failing every scan later.
    from app.pipeline.ocr.base import ensure_engine_available

    try:
        ensure_engine_available(get_settings().ocr_engine)
    except RuntimeError as exc:
        log.critical("worker.ocr_engine_unavailable", error=str(exc))
        # Signal.send swallows Exception subclasses; SystemExit is not one, so it stops startup.
        raise SystemExit(1) from exc


def enqueue(task_name: str, *args: str | int, countdown: int | None = None) -> None:
    """Send a task by name to its queue (blocking I/O: call from a thread in async code).

    Keep `countdown` under the broker's visibility timeout (1 h): Redis redelivers longer ETAs.
    """
    celery_app.send_task(
        task_name, args=list(args), queue=TASK_QUEUES[task_name], countdown=countdown
    )
    log.debug("task.enqueued", task=task_name, queue=TASK_QUEUES[task_name])
