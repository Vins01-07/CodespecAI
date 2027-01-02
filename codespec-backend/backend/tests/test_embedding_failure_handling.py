"""Focused tests for TEI retries, transient propagation, and Celery retry classification."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.core.chunking.models import CodeChunk
from app.core.embeddings import service as embedding_service
from app.core.embeddings.service import (
    DualModeEmbeddingProvider,
    EmbeddingError,
    TEIEmbeddingProvider,
    TransientEmbeddingError,
)
from app.core.indexing.service import RepositoryIndexingService
from app.core.vectors.store import VectorStoreError
from app.workers.tasks import _is_retryable_index_error, index_repository_task


def _sample_chunk(repo_id: str = "repo-1", file_path: str = "app.py") -> CodeChunk:
    return CodeChunk(
        chunk_id="c-1",
        repository_id=repo_id,
        file_path=file_path,
        entity_id=f"{file_path}::fn",
        entity_name="fn",
        entity_type="function",
        language="python",
        start_line=1,
        end_line=2,
        chunk_index=0,
        content_hash="hash-1",
        file_revision="rev-1",
        text="def fn(): return 1",
    )


@pytest.mark.parametrize("status_code", [502, 503, 504])
def test_tei_retries_retryable_http_status_with_backoff_then_succeeds(
    monkeypatch, status_code: int
):
    sleeps: list[float] = []
    monkeypatch.setattr(embedding_service.time, "sleep", sleeps.append)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < 3:
            return httpx.Response(status_code, text="temporary outage")
        return httpx.Response(200, json=[[3.0, 4.0]])

    provider = TEIEmbeddingProvider(
        endpoint="http://tei.test",
        vector_size=2,
        max_retries=2,
        retry_delay_seconds=0.5,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    vectors = provider.embed_texts(["hello"])
    assert calls["count"] == 3
    assert sleeps == [0.5, 1.0]
    assert len(vectors) == 1
    assert pytest.approx(vectors[0], rel=1e-6) == [0.6, 0.8]


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: httpx.ConnectError("connection refused"),
        lambda: httpx.ReadTimeout("timed out"),
    ],
)
def test_tei_exhausted_network_retries_raise_transient_error_with_cause(
    monkeypatch, exc_factory
):
    sleeps: list[float] = []
    monkeypatch.setattr(embedding_service.time, "sleep", sleeps.append)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise exc_factory()

    provider = TEIEmbeddingProvider(
        endpoint="http://tei.test",
        vector_size=2,
        max_retries=2,
        retry_delay_seconds=0.25,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(TransientEmbeddingError) as exc_info:
        provider.embed_texts(["hello"])

    assert calls["count"] == 3
    assert sleeps == [0.25, 0.5]
    assert isinstance(exc_info.value.__cause__, httpx.RequestError)


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422, 500])
def test_tei_does_not_retry_permanent_http_errors(monkeypatch, status_code: int):
    sleeps: list[float] = []
    monkeypatch.setattr(embedding_service.time, "sleep", sleeps.append)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(status_code, text="permanent error")

    provider = TEIEmbeddingProvider(
        endpoint="http://tei.test",
        vector_size=2,
        max_retries=2,
        retry_delay_seconds=0.5,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(EmbeddingError) as exc_info:
        provider.embed_texts(["hello"])

    assert not isinstance(exc_info.value, TransientEmbeddingError)
    assert calls["count"] == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "payload",
    [
        [],  # count mismatch
        [[1.0]],  # wrong dimension
        [[float("nan"), 1.0]],  # non-finite
        [[0.0, 0.0]],  # zero magnitude
    ],
)
def test_tei_does_not_retry_invalid_embedding_outputs(monkeypatch, payload):
    sleeps: list[float] = []
    monkeypatch.setattr(embedding_service.time, "sleep", sleeps.append)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json=payload)

    provider = TEIEmbeddingProvider(
        endpoint="http://tei.test",
        vector_size=2,
        max_retries=2,
        retry_delay_seconds=0.5,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(EmbeddingError) as exc_info:
        provider.embed_texts(["hello"])

    assert not isinstance(exc_info.value, TransientEmbeddingError)
    assert calls["count"] == 1
    assert sleeps == []


def test_dual_mode_tei_only_never_falls_back_to_local():
    local = MagicMock()
    tei = MagicMock()
    tei.embed_texts.side_effect = TransientEmbeddingError("TEI down")

    provider = DualModeEmbeddingProvider(
        tei_provider=tei,
        local_provider=local,
        mode="tei",
    )
    with pytest.raises(TransientEmbeddingError):
        provider.embed_texts(["hello"])

    local.embed_texts.assert_not_called()


def test_indexing_service_propagates_transient_embedding_error_without_pruning(
    tmp_path: Path,
):
    a_py = tmp_path / "a.py"
    b_py = tmp_path / "b.py"
    a_py.write_text("def a(): pass\n", encoding="utf-8")
    b_py.write_text("def b(): pass\n", encoding="utf-8")

    scanner = SimpleNamespace(scan=lambda root: [a_py, b_py])
    parser = SimpleNamespace(parse_file=lambda path, base_dir=None: {"file": path.name})
    chunker = SimpleNamespace(
        chunk_source_file=lambda repo_url, root, summary: [_sample_chunk("repo-1", summary["file"])]
    )
    indexer = MagicMock()
    indexer.index_file.side_effect = TransientEmbeddingError("TEI unavailable")
    vector_store = MagicMock()
    cache_invalidator = MagicMock()

    svc = RepositoryIndexingService(
        scanner=scanner,
        parser_registry=parser,
        chunker=chunker,
        indexer=indexer,
        vector_store=vector_store,
        max_file_bytes=100_000,
        cache_invalidator=cache_invalidator,
    )

    with pytest.raises(TransientEmbeddingError):
        svc.index_repository(tmp_path, "https://example.com/repo.git")

    assert indexer.index_file.call_count == 1
    vector_store.upsert.assert_not_called()
    vector_store.delete_missing_files.assert_not_called()
    cache_invalidator.assert_not_called()


def test_indexing_service_propagates_transient_qdrant_error_for_task_retry(
    tmp_path: Path,
):
    source = tmp_path / "a.py"
    source.write_text("def a(): pass\n", encoding="utf-8")
    scanner = SimpleNamespace(scan=lambda root: [source])
    parser = SimpleNamespace(parse_file=lambda path, base_dir=None: {"file": path.name})
    chunker = SimpleNamespace(
        chunk_source_file=lambda repo_url, root, summary: [
            _sample_chunk("repo-1", summary["file"])
        ]
    )
    qdrant_error = VectorStoreError("Qdrant upsert failed")
    qdrant_error.__cause__ = httpx.ConnectError("connection refused")
    indexer = MagicMock()
    indexer.index_file.side_effect = qdrant_error
    vector_store = MagicMock()

    service = RepositoryIndexingService(
        scanner=scanner,
        parser_registry=parser,
        chunker=chunker,
        indexer=indexer,
        vector_store=vector_store,
        max_file_bytes=100_000,
    )

    with pytest.raises(VectorStoreError) as exc_info:
        service.index_repository(tmp_path, "https://example.com/repo.git")

    assert _is_retryable_index_error(exc_info.value)
    vector_store.delete_missing_files.assert_not_called()


def test_indexing_service_keeps_partial_status_for_permanent_embedding_error(
    tmp_path: Path,
):
    a_py = tmp_path / "a.py"
    b_py = tmp_path / "b.py"
    a_py.write_text("def a(): pass\n", encoding="utf-8")
    b_py.write_text("def b(): pass\n", encoding="utf-8")

    scanner = SimpleNamespace(scan=lambda root: [a_py, b_py])
    parser = SimpleNamespace(parse_file=lambda path, base_dir=None: {"file": path.name})
    chunker = SimpleNamespace(
        chunk_source_file=lambda repo_url, root, summary: [_sample_chunk("repo-1", summary["file"])]
    )
    indexer = MagicMock()
    indexer.index_file.side_effect = [EmbeddingError("bad vector"), 1]
    vector_store = MagicMock()
    cache_invalidator = MagicMock()

    svc = RepositoryIndexingService(
        scanner=scanner,
        parser_registry=parser,
        chunker=chunker,
        indexer=indexer,
        vector_store=vector_store,
        max_file_bytes=100_000,
        cache_invalidator=cache_invalidator,
    )

    result = svc.index_repository(tmp_path, "https://example.com/repo.git")
    assert result["status"] == "partial"
    assert result["files_indexed"] == 1
    assert result["failed_files"] == 1
    assert result["failed_file_details"][0]["error_type"] == "EmbeddingError"
    vector_store.delete_missing_files.assert_not_called()
    cache_invalidator.assert_not_called()


def test_is_retryable_index_error_classifies_embedding_errors():
    assert _is_retryable_index_error(TransientEmbeddingError("TEI down")) is True

    wrapped = EmbeddingError("wrapped")
    wrapped.__cause__ = httpx.ConnectError("refused")
    assert _is_retryable_index_error(wrapped) is True

    assert _is_retryable_index_error(EmbeddingError("invalid vector")) is False
    assert _is_retryable_index_error(ValueError("bad input")) is False


def test_index_repository_task_retries_transient_embedding_error(
    monkeypatch, tmp_path: Path
):
    import app.workers.tasks as tasks_mod

    fake_vs = MagicMock()
    monkeypatch.setattr(tasks_mod, "QdrantVectorStore", lambda: fake_vs)
    monkeypatch.setattr(tasks_mod, "_build_embedding_provider", lambda: MagicMock())
    monkeypatch.setattr(tasks_mod.Redis, "from_url", lambda url: MagicMock())

    fake_svc = MagicMock()
    fake_svc.index_repository.side_effect = TransientEmbeddingError("TEI 503")
    monkeypatch.setattr(tasks_mod, "RepositoryIndexingService", lambda **kwargs: fake_svc)

    recorded = {}
    monkeypatch.setattr(
        tasks_mod,
        "_record_retry_or_failure",
        lambda task, exc, *, repo_url, retryable: recorded.update(
            {"exc": exc, "repo_url": repo_url, "retryable": retryable}
        ),
    )

    index_repository_task.run(str(tmp_path), "https://example.com/repo.git")
    assert recorded["retryable"] is True
    assert isinstance(recorded["exc"], TransientEmbeddingError)


def test_index_repository_task_records_partial_indexing_as_failure(
    monkeypatch, tmp_path: Path
):
    import app.workers.tasks as tasks_mod

    monkeypatch.setattr(tasks_mod, "QdrantVectorStore", lambda: MagicMock())
    monkeypatch.setattr(tasks_mod, "_build_embedding_provider", lambda: MagicMock())
    monkeypatch.setattr(tasks_mod.Redis, "from_url", lambda url: MagicMock())
    partial_result = {
        "status": "partial",
        "files_scanned": 2,
        "files_indexed": 1,
        "chunks_indexed": 3,
        "failed_files": 1,
        "failed_file_details": [
            {"file_path": "src/broken.py", "reason": "parse failed"}
        ],
    }
    service = MagicMock()
    service.index_repository.return_value = partial_result
    monkeypatch.setattr(
        tasks_mod, "RepositoryIndexingService", lambda **kwargs: service
    )
    task_history = MagicMock()
    monkeypatch.setattr(tasks_mod, "_task_history", task_history)

    task = index_repository_task
    task.push_request(id="partial-task", retries=0)
    try:
        with pytest.raises(RuntimeError, match="Semantic indexing incomplete"):
            task.run(str(tmp_path), "https://example.com/repo.git")
    finally:
        task.pop_request()

    task_history.record_success.assert_not_called()
    task_history.record_failure.assert_called_once_with(
        "partial-task",
        "Semantic indexing incomplete: 1 of 2 files failed",
        task_name=task.name,
        repo_url="https://example.com/repo.git",
        result=partial_result,
        retry_count=0,
    )
