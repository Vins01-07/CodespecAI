"""Focused tests for /health (liveness) and /health/ready (dependency readiness)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core import health as health_module
from app.main import app


def _patch_all_healthy(monkeypatch, *, tei_enabled: bool = True, ollama_enabled: bool = True):
    monkeypatch.setattr(health_module.settings, "REDIS_CACHE_ENABLED", True)
    monkeypatch.setattr(health_module.settings, "EMBEDDING_PROVIDER", "dual")
    monkeypatch.setattr(
        health_module.settings, "TEI_ENDPOINT", "http://tei:80" if tei_enabled else None
    )
    monkeypatch.setattr(
        health_module.settings,
        "OLLAMA_BASE_URL",
        "http://ollama:11434" if ollama_enabled else "",
    )
    monkeypatch.setattr(health_module, "_check_neo4j_sync", lambda: True)
    monkeypatch.setattr(health_module, "_check_qdrant_sync", lambda: True)
    monkeypatch.setattr(health_module, "_check_redis_sync", lambda: True)
    monkeypatch.setattr(
        health_module,
        "_tei_provider",
        SimpleNamespace(health=lambda: True) if tei_enabled else None,
    )
    async def _ok_ollama(_timeout: float) -> bool:
        return True

    monkeypatch.setattr(health_module, "_check_ollama_async", _ok_ollama)


def test_liveness_returns_200_without_calling_dependencies(monkeypatch):
    def _fail():
        raise AssertionError("Liveness probe must not contact dependencies")

    monkeypatch.setattr(health_module, "_check_neo4j_sync", _fail)
    monkeypatch.setattr(health_module, "_check_qdrant_sync", _fail)
    monkeypatch.setattr(health_module, "_check_redis_sync", _fail)
    monkeypatch.setattr(health_module, "_check_tei_sync", _fail)

    client = TestClient(app)
    try:
        resp = client.get("/health")
    finally:
        client.close()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["app"] == health_module.settings.APP_NAME
    assert body["version"] == "0.1.0"
    assert "dependencies" not in body


def test_readiness_200_when_all_dependencies_healthy(monkeypatch):
    _patch_all_healthy(monkeypatch)
    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["app"] == health_module.settings.APP_NAME
    assert body["version"] == "0.1.0"
    for name in ("neo4j", "qdrant", "redis", "tei", "ollama"):
        assert body["dependencies"][name]["status"] == "ok"
        assert isinstance(body["dependencies"][name]["latency_ms"], int)


def test_readiness_503_when_neo4j_unavailable(monkeypatch):
    _patch_all_healthy(monkeypatch)
    monkeypatch.setattr(health_module, "_check_neo4j_sync", lambda: False)

    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["dependencies"]["neo4j"]["status"] == "error"
    assert body["dependencies"]["neo4j"]["required"] is True
    assert body["dependencies"]["qdrant"]["status"] == "ok"


def test_readiness_503_when_qdrant_unavailable(monkeypatch):
    _patch_all_healthy(monkeypatch)
    monkeypatch.setattr(health_module, "_check_qdrant_sync", lambda: False)

    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["dependencies"]["qdrant"]["status"] == "error"
    assert body["dependencies"]["qdrant"]["required"] is True


def test_readiness_503_when_redis_unavailable(monkeypatch):
    _patch_all_healthy(monkeypatch)
    monkeypatch.setattr(health_module, "_check_redis_sync", lambda: False)

    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["dependencies"]["redis"]["status"] == "error"
    assert body["dependencies"]["redis"]["required"] is True


def test_readiness_200_when_optional_tei_and_ollama_disabled(monkeypatch):
    _patch_all_healthy(monkeypatch, tei_enabled=False, ollama_enabled=False)

    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["dependencies"]["tei"]["status"] == "disabled"
    assert body["dependencies"]["ollama"]["status"] == "disabled"
    assert body["dependencies"]["tei"]["required"] is False
    assert body["dependencies"]["ollama"]["required"] is False


def test_readiness_reports_optional_dependency_unavailable_without_503(monkeypatch):
    _patch_all_healthy(monkeypatch)
    monkeypatch.setattr(health_module, "_tei_provider", SimpleNamespace(health=lambda: False))

    async def _down_ollama(_timeout: float) -> bool:
        return False

    monkeypatch.setattr(health_module, "_check_ollama_async", _down_ollama)

    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["dependencies"]["tei"]["status"] == "error"
    assert body["dependencies"]["tei"]["required"] is False
    assert body["dependencies"]["ollama"]["status"] == "error"
    assert body["dependencies"]["ollama"]["required"] is False


def test_readiness_bounds_timeout_and_reports_timeout_error(monkeypatch):
    _patch_all_healthy(monkeypatch)

    def _slow_neo4j():
        time.sleep(0.5)
        return True

    monkeypatch.setattr(health_module, "_check_neo4j_sync", _slow_neo4j)

    async def _run():
        start = time.perf_counter()
        status_code, payload = await health_module.check_readiness(timeout_seconds=0.05)
        elapsed = time.perf_counter() - start
        return elapsed, status_code, payload

    # Measure inside the event loop so asyncio.run() executor teardown is excluded.
    elapsed, status_code, payload = asyncio.run(_run())

    assert elapsed < 0.25
    assert status_code == 503
    assert payload["status"] == "degraded"
    assert payload["dependencies"]["neo4j"]["status"] == "error"
    assert payload["dependencies"]["neo4j"]["error"] == "timeout"


def test_dependency_exception_does_not_crash_or_leak_secrets(monkeypatch):
    _patch_all_healthy(monkeypatch)
    secret_error = "bolt://neo4j:super_secret_password@internal-host:7687 auth failed"

    def _boom():
        raise RuntimeError(secret_error)

    monkeypatch.setattr(health_module, "_check_neo4j_sync", _boom)

    client = TestClient(app)
    try:
        resp = client.get("/health/ready")
    finally:
        client.close()

    assert resp.status_code == 503
    raw = resp.text
    assert "super_secret_password" not in raw
    assert "internal-host" not in raw
    assert "bolt://" not in raw
    body = resp.json()
    assert body["dependencies"]["neo4j"]["status"] == "error"
    assert body["dependencies"]["neo4j"]["error"] == "unavailable"


def test_readiness_uses_configured_timeout_and_neo4j_floor(monkeypatch):
    _patch_all_healthy(monkeypatch)
    monkeypatch.setattr(health_module.settings, "HEALTH_CHECK_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr(health_module.settings, "NEO4J_CONNECTION_TIMEOUT_SECONDS", 5.0)

    captured_timeouts: dict[str, float] = {}

    async def fake_run_check(
        name,
        *,
        required,
        disabled,
        timeout_seconds,
        probe,
        is_async=False,
    ):
        captured_timeouts[name] = timeout_seconds
        return name, {"status": "ok", "required": required, "latency_ms": 1}

    monkeypatch.setattr(health_module, "_run_check", fake_run_check)

    status_code, payload = asyncio.run(health_module.check_readiness())
    assert status_code == 200
    assert payload["status"] == "ok"
    assert captured_timeouts["neo4j"] == 5.0
    assert captured_timeouts["qdrant"] == 3.0
    assert captured_timeouts["redis"] == 3.0
    assert captured_timeouts["tei"] == 3.0
    assert captured_timeouts["ollama"] == 3.0
