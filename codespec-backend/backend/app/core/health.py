"""Concurrent, bounded-timeout readiness checks for CodeSpec AI dependencies."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.api.deps import (
    _tei_provider,
    get_context_cache,
    get_ollama_provider,
    get_vector_store,
)
from app.config import settings
from app.core.graph.neo4j_client import get_session

DEFAULT_HEALTH_TIMEOUT_SECONDS = 5.0


def _elapsed_ms(start: float) -> int:
    return max(0, int(round((time.perf_counter() - start) * 1000)))


def _check_neo4j_sync() -> bool:
    with get_session() as session:
        result = session.run("RETURN 1 AS ok")
        record = result.single()
        return record is not None and record.get("ok") == 1


def _check_qdrant_sync() -> bool:
    store = get_vector_store()
    return bool(store.client.collection_exists(store.collection_name))


def _check_redis_sync() -> bool:
    cache = get_context_cache()
    if not cache.enabled:
        return True
    return bool(cache.health())


def _check_tei_sync() -> bool:
    if _tei_provider is None:
        return False
    return bool(_tei_provider.health())


async def _check_ollama_async(timeout_seconds: float) -> bool:
    provider = get_ollama_provider()
    return bool(await provider.health(timeout=timeout_seconds))


async def _run_check(
    name: str,
    *,
    required: bool,
    disabled: bool,
    timeout_seconds: float,
    probe: Callable[[], Awaitable[bool]] | Callable[[], bool],
    is_async: bool = False,
) -> tuple[str, dict[str, Any]]:
    if disabled:
        return name, {"status": "disabled", "required": required, "latency_ms": None}

    start = time.perf_counter()
    try:
        coro = probe() if is_async else asyncio.to_thread(probe)
        ok = await asyncio.wait_for(coro, timeout=timeout_seconds)
        latency = _elapsed_ms(start)
        if ok:
            return name, {"status": "ok", "required": required, "latency_ms": latency}
        return name, {
            "status": "error",
            "required": required,
            "latency_ms": latency,
            "error": "unavailable",
        }
    except asyncio.TimeoutError:
        return name, {
            "status": "error",
            "required": required,
            "latency_ms": _elapsed_ms(start),
            "error": "timeout",
        }
    except Exception:
        return name, {
            "status": "error",
            "required": required,
            "latency_ms": _elapsed_ms(start),
            "error": "unavailable",
        }


async def check_readiness(
    timeout_seconds: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run all dependency readiness checks concurrently and return (http_status, payload)."""
    effective_timeout = (
        settings.HEALTH_CHECK_TIMEOUT_SECONDS
        if timeout_seconds is None
        else timeout_seconds
    )
    neo4j_timeout = (
        max(effective_timeout, settings.NEO4J_CONNECTION_TIMEOUT_SECONDS)
        if timeout_seconds is None
        else timeout_seconds
    )

    embedding_mode = settings.EMBEDDING_PROVIDER.lower()
    tei_configured = bool(settings.TEI_ENDPOINT) and _tei_provider is not None
    tei_disabled = not tei_configured or embedding_mode == "local"
    tei_required = embedding_mode == "tei" and not tei_disabled

    redis_disabled = not settings.REDIS_CACHE_ENABLED
    ollama_disabled = not bool((settings.OLLAMA_BASE_URL or "").strip())

    results = await asyncio.gather(
        _run_check(
            "neo4j",
            required=True,
            disabled=False,
            timeout_seconds=neo4j_timeout,
            probe=_check_neo4j_sync,
        ),
        _run_check(
            "qdrant",
            required=True,
            disabled=False,
            timeout_seconds=effective_timeout,
            probe=_check_qdrant_sync,
        ),
        _run_check(
            "redis",
            required=not redis_disabled,
            disabled=redis_disabled,
            timeout_seconds=effective_timeout,
            probe=_check_redis_sync,
        ),
        _run_check(
            "tei",
            required=tei_required,
            disabled=tei_disabled,
            timeout_seconds=effective_timeout,
            probe=_check_tei_sync,
        ),
        _run_check(
            "ollama",
            required=False,
            disabled=ollama_disabled,
            timeout_seconds=effective_timeout,
            probe=lambda: _check_ollama_async(effective_timeout),
            is_async=True,
        ),
    )

    dependencies = dict(results)
    ready = all(
        info["status"] in ("ok", "disabled")
        for info in dependencies.values()
        if info["required"]
    )
    payload = {
        "status": "ok" if ready else "degraded",
        "app": settings.APP_NAME,
        "version": "0.1.0",
        "dependencies": dependencies,
    }
    return (200 if ready else 503), payload
