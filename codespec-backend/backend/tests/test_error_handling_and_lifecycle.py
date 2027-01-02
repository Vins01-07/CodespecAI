"""Regression tests for sanitized API errors, global 500 handler, and Neo4j lifecycle."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.deps import (
    get_graph_builder,
    get_hybrid_retrieval_service,
    get_ollama_provider,
    get_task_history_repository,
)
from app.core.llm.ollama import (
    OllamaModelUnavailable,
    OllamaResponseError,
    OllamaTimeout,
    OllamaUnavailable,
)
from app.db import neo4j as neo4j_module
from app.main import app, lifespan, unhandled_exception_handler
from app.models.retrieval import ContextItem, HybridRetrievalResponse

_SENTINEL = "bolt://neo4j:sentinel_secret_value@internal-neo4j:7687"


def test_repos_list_sanitizes_neo4j_exception():
    class FailingBuilder:
        def list_repositories(self):
            raise RuntimeError(f"Auth failed for {_SENTINEL}")

    app.dependency_overrides[get_graph_builder] = lambda: FailingBuilder()
    client = TestClient(app)
    try:
        resp = client.get("/api/v1/repos/")
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Repository catalog is temporarily unavailable"
    assert "sentinel_secret_value" not in resp.text
    assert "internal-neo4j" not in resp.text


def test_repos_list_sanitizes_task_history_exception():
    class WorkingBuilder:
        def list_repositories(self):
            return []

    class FailingHistory:
        def list_repository_pipeline_tasks(self):
            raise RuntimeError(f"Task history failed for {_SENTINEL}")

    app.dependency_overrides[get_graph_builder] = lambda: WorkingBuilder()
    app.dependency_overrides[get_task_history_repository] = lambda: FailingHistory()
    client = TestClient(app)
    try:
        resp = client.get("/api/v1/repos/")
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Repository task status is temporarily unavailable"
    assert "sentinel_secret_value" not in resp.text
    assert "internal-neo4j" not in resp.text


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/graph/repo-url/nodes",
        "/api/v1/graph/repo-url/edges",
        "/api/v1/graph/repo-url/file/app.py",
    ],
)
def test_graph_routes_sanitize_neo4j_exceptions(path: str):
    class FailingBuilder:
        def get_repo_nodes(self, *args, **kwargs):
            raise RuntimeError(f"Query failed: {_SENTINEL}")

        def get_repo_edges(self, *args, **kwargs):
            raise RuntimeError(f"Query failed: {_SENTINEL}")

        def get_file_subgraph(self, *args, **kwargs):
            raise RuntimeError(f"Query failed: {_SENTINEL}")

    app.dependency_overrides[get_graph_builder] = lambda: FailingBuilder()
    client = TestClient(app)
    try:
        resp = client.get(path)
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert resp.status_code == 503
    assert resp.json()["detail"] == "Graph database is temporarily unavailable"
    assert "sentinel_secret_value" not in resp.text
    assert "internal-neo4j" not in resp.text


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_detail"),
    [
        (
            OllamaModelUnavailable("secret-model at http://internal-ollama:11434 missing"),
            503,
            "Configured LLM model is unavailable",
        ),
        (
            OllamaTimeout("timed out connecting to http://internal-ollama:11434"),
            504,
            "LLM generation timed out",
        ),
        (
            OllamaUnavailable("connection refused at http://internal-ollama:11434"),
            502,
            "LLM service is temporarily unavailable",
        ),
        (
            OllamaResponseError("malformed payload from http://internal-ollama:11434"),
            502,
            "LLM service is temporarily unavailable",
        ),
    ],
)
def test_chat_route_sanitizes_ollama_exceptions(
    exc: Exception, expected_status: int, expected_detail: str
):
    class FakeRetrieval:
        def search(self, *args, **kwargs):
            return HybridRetrievalResponse(
                repository_id="repo-1",
                query_id="q-1",
                items=[
                    ContextItem(
                        chunk_id="c-1",
                        repository_id="repo-1",
                        file_path="app.py",
                        entity_id="app.py::fn",
                        entity_name="fn",
                        entity_type="function",
                        language="python",
                        start_line=1,
                        end_line=2,
                        text="def fn(): return 1",
                        fusion_score=1.0,
                        fusion_rank=1,
                    )
                ],
                graph_evidence=[],
                truncated=False,
            )

    class FailingOllama:
        async def generate_result(self, *args, **kwargs):
            raise exc

    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: FakeRetrieval()
    app.dependency_overrides[get_ollama_provider] = lambda: FailingOllama()
    client = TestClient(app)
    try:
        resp = client.post(
            "/api/v1/chat/ask",
            json={"repository_url": "https://example.com/repo.git", "question": "What does fn do?"},
        )
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert resp.status_code == expected_status
    assert resp.json()["detail"] == expected_detail
    assert "internal-ollama" not in resp.text
    assert "secret-model" not in resp.text


def test_global_exception_handler_returns_generic_500():
    class FakeURL:
        path = "/boom"

    class FakeRequest:
        method = "GET"
        url = FakeURL()

    response = asyncio.run(
        unhandled_exception_handler(FakeRequest(), RuntimeError(f"boom {_SENTINEL}"))
    )
    assert response.status_code == 500
    assert response.body == b'{"detail":"Internal server error"}'
    assert b"sentinel_secret_value" not in response.body


def test_neo4j_driver_uses_connection_timeout_and_close_driver_resets(monkeypatch):
    captured = {}
    fake_driver = MagicMock()

    def fake_factory(uri, auth=None, connection_timeout=None):
        captured["uri"] = uri
        captured["connection_timeout"] = connection_timeout
        return fake_driver

    monkeypatch.setattr(neo4j_module, "_driver", None)
    monkeypatch.setattr(neo4j_module.GraphDatabase, "driver", fake_factory)
    monkeypatch.setattr(neo4j_module.settings, "NEO4J_CONNECTION_TIMEOUT_SECONDS", 3.5)

    driver = neo4j_module.get_driver()
    assert driver is fake_driver
    assert captured["connection_timeout"] == 3.5

    neo4j_module.close_driver()
    fake_driver.close.assert_called_once()
    assert neo4j_module._driver is None

    # Calling close_driver() again is a safe no-op
    neo4j_module.close_driver()
    assert fake_driver.close.call_count == 1


def test_lifespan_closes_neo4j_driver_on_shutdown(monkeypatch):
    import app.main as main_module

    closed = {"neo4j": 0, "ollama": 0}
    monkeypatch.setattr(main_module, "init_neo4j_schema", lambda: None)
    monkeypatch.setattr(
        main_module,
        "get_vector_store",
        lambda: MagicMock(ensure_collection=lambda: None),
    )
    monkeypatch.setattr(
        main_module,
        "close_driver",
        lambda: closed.__setitem__("neo4j", closed["neo4j"] + 1),
    )

    class FakeOllama:
        async def aclose(self):
            closed["ollama"] += 1

    monkeypatch.setattr(main_module, "get_ollama_provider", lambda: FakeOllama())

    async def _run():
        async with lifespan(app):
            assert closed["neo4j"] == 0
            assert closed["ollama"] == 0
        assert closed["neo4j"] == 1
        assert closed["ollama"] == 1

    asyncio.run(_run())


def test_lifespan_retries_startup_initialization_with_backoff(monkeypatch):
    import app.main as main_module

    attempts = {"neo4j": 0, "qdrant": 0}

    def flaky_neo4j():
        attempts["neo4j"] += 1
        if attempts["neo4j"] < 3:
            raise RuntimeError("neo4j starting")

    def flaky_qdrant():
        attempts["qdrant"] += 1
        if attempts["qdrant"] < 2:
            raise RuntimeError("qdrant starting")

    sleep_delays: list[float] = []

    async def fake_sleep(delay: float):
        sleep_delays.append(delay)

    class FakeOllama:
        async def aclose(self):
            return None

    monkeypatch.setattr(main_module, "init_neo4j_schema", flaky_neo4j)
    monkeypatch.setattr(
        main_module,
        "get_vector_store",
        lambda: MagicMock(ensure_collection=flaky_qdrant),
    )
    monkeypatch.setattr(main_module, "close_driver", lambda: None)
    monkeypatch.setattr(main_module, "get_ollama_provider", lambda: FakeOllama())
    monkeypatch.setattr(main_module.asyncio, "sleep", fake_sleep)

    async def _run():
        async with lifespan(app):
            assert app.state.neo4j_schema_ready is True
            assert app.state.vector_store_ready is True

    asyncio.run(_run())
    assert attempts["neo4j"] == 3
    assert attempts["qdrant"] == 2
    assert sleep_delays == [1.0, 2.0, 1.0]
