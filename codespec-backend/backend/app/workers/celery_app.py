"""
Celery application factory for CodeSpec AI.

Broker  : Redis  (REDIS_URL from settings)
Backend : Redis  (same URL, different DB index)
"""
from urllib.parse import urlsplit, urlunsplit

from celery import Celery
from app.config import settings


def derive_celery_result_backend(
    redis_url: str,
    explicit_backend: str | None = None,
) -> str:
    """Return CELERY_RESULT_BACKEND when set, or derive a separate Redis DB via urllib.parse."""
    if explicit_backend and explicit_backend.strip():
        return explicit_backend.strip()
    parts = urlsplit(redis_url)
    raw_db = parts.path.lstrip("/")
    if not raw_db or raw_db == "0":
        target_db = "1"
    elif raw_db.isdigit():
        target_db = str(int(raw_db) + 1)
    else:
        target_db = "1"
    return urlunsplit((parts.scheme, parts.netloc, f"/{target_db}", parts.query, parts.fragment))


celery_app = Celery(
    "codespec",
    broker=settings.REDIS_URL,
    backend=derive_celery_result_backend(
        settings.REDIS_URL,
        settings.CELERY_RESULT_BACKEND,
    ),
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    # Keep task results for 24 h
    result_expires=86400,
    task_track_started=True,
    # Retry failed tasks up to 3 times with exponential backoff
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_routes={"codespec.index_repository": {"queue": "embeddings"}},
)
