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

# Queues: cpu (ingest, page ranges, OCR, sheets); io (LLM calls, phase 3); default (the rest).
TASK_QUEUES: dict[str, str] = {
    "ingest_document": "cpu",
    "process_page_range": "cpu",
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


def enqueue(task_name: str, *args: str | int) -> None:
    """Send a task by name to its queue (blocking I/O: call from a thread in async code)."""
    celery_app.send_task(task_name, args=list(args), queue=TASK_QUEUES[task_name])
    log.debug("task.enqueued", task=task_name, queue=TASK_QUEUES[task_name])
