from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.core.embeddings.service import EmbeddingError
from app.core.indexing.lock import RedisRepositoryLock, RepositoryLockBusy
from app.core.vectors.store import VectorStoreError
from app.workers import tasks
from app.workers.celery_app import celery_app


def test_graph_ingestion_enqueues_separate_index_task(monkeypatch, tmp_path: Path):
    dummy_file = tmp_path / "app.py"
    dummy_file.write_text("print('test')")
    monkeypatch.setattr(tasks._scanner, "scan", lambda root: [dummy_file])
    monkeypatch.setattr(
        tasks._registry,
        "parse_files",
        lambda paths, base_dir: [SimpleNamespace(path="app.py", language="python", functions=[], classes=[], imports=[])],
    )
    monkeypatch.setattr(
        tasks._builder,
        "ingest_full_repo",
        lambda *args: {"files": 1, "functions": 0, "classes": 0},
    )
    enqueued = []
    monkeypatch.setattr(
        tasks.index_repository_task,
        "delay",
        lambda *args: (enqueued.append(args) or SimpleNamespace(id="index-id")),
    )

    result = tasks._run_pipeline(tmp_path, "repo-url", "repo-name")

    assert result["semantic_index_task_id"] == "index-id"
    assert result["semantic_index_error"] is None
    assert enqueued == [(str(tmp_path), "repo-url")]


def test_graph_ingestion_reports_semantic_index_dispatch_failure(monkeypatch, tmp_path: Path):
    dummy_file = tmp_path / "app.py"
    dummy_file.write_text("print('test')")
    monkeypatch.setattr(tasks._scanner, "scan", lambda root: [dummy_file])
    monkeypatch.setattr(
        tasks._registry,
        "parse_files",
        lambda paths, base_dir: [SimpleNamespace(path="app.py", language="python", functions=[], classes=[], imports=[])],
    )
    monkeypatch.setattr(
        tasks._builder,
        "ingest_full_repo",
        lambda *args: {"files": 1, "functions": 0, "classes": 0},
    )

    def fail_to_enqueue(*args):
        raise ConnectionError("task queue unavailable")

    monkeypatch.setattr(tasks.index_repository_task, "delay", fail_to_enqueue)

    result = tasks._run_pipeline(tmp_path, "repo-url", "repo-name")

    assert result["semantic_index_task_id"] is None
    assert result["semantic_index_error"] == "task queue unavailable"


def test_graph_ingestion_rejects_empty_repository(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(tasks._scanner, "scan", lambda root: [])
    with pytest.raises(ValueError, match="No supported source files found"):
        tasks._run_pipeline(tmp_path, "repo-url", "repo-name", branch="main")


def test_graph_ingestion_rejects_unparseable_repository(monkeypatch, tmp_path: Path):
    dummy_file = tmp_path / "corrupt.py"
    dummy_file.write_text("...")
    monkeypatch.setattr(tasks._scanner, "scan", lambda root: [dummy_file])
    monkeypatch.setattr(tasks._registry, "parse_files", lambda paths, base_dir: [])
    with pytest.raises(ValueError, match="Failed to parse any source files"):
        tasks._run_pipeline(tmp_path, "repo-url", "repo-name", branch="main")


def test_celery_routes_indexing_to_dedicated_queue():
    assert celery_app.conf.task_routes["codespec.index_repository"]["queue"] == "embeddings"


def test_celery_tracks_started_tasks():
    assert celery_app.conf.task_track_started is True


def test_only_transient_index_errors_are_retried():
    network_error = httpx.ConnectError("qdrant unavailable")
    wrapped_network_error = VectorStoreError("qdrant unavailable")
    wrapped_network_error.__cause__ = network_error

    assert tasks._is_retryable_index_error(network_error)
    assert tasks._is_retryable_index_error(wrapped_network_error)
    assert not tasks._is_retryable_index_error(EmbeddingError("model unavailable"))
    assert not tasks._is_retryable_index_error(ValueError("bad configuration"))


def test_repository_lock_releases_and_reports_contention():
    class FakeLock:
        def __init__(self, acquired):
            self.acquired = acquired
            self.released = False

        def acquire(self, **kwargs):
            return self.acquired

        def release(self):
            self.released = True

    class FakeRedis:
        def __init__(self, acquired):
            self.lock_instance = FakeLock(acquired)
            self.lock_args = None

        def lock(self, *args, **kwargs):
            self.lock_args = (args, kwargs)
            return self.lock_instance

    redis_client = FakeRedis(acquired=True)
    with RedisRepositoryLock(redis_client)("opaque-repo"):
        pass
    assert redis_client.lock_args[0] == ("codespec:index:opaque-repo",)
    assert redis_client.lock_instance.released

    with pytest.raises(RepositoryLockBusy):
        with RedisRepositoryLock(FakeRedis(acquired=False))("opaque-repo"):
            pass


def test_task_status_reports_pending_started_success_and_failure(monkeypatch):
    def _run_sync(coro):
        try:
            coro.send(None)
        except StopIteration as exc:
            return exc.value
        raise AssertionError('Expected coroutine to complete synchronously')
    from app.api.routes import repos as repos_routes

    seen_calls = []

    class FakeAsyncResult:
        def __init__(self, task_id, app=None):
            seen_calls.append((task_id, app))
            self.task_id = task_id
            state = states[task_id]
            self.status = state["status"]
            self.result = state["result"]
            self._successful = state["status"] == "SUCCESS"
            self._failed = state["status"] == "FAILURE"

        def successful(self):
            return self._successful

        def failed(self):
            return self._failed

    states = {
        "pending-id": {"status": "PENDING", "result": None},
        "started-id": {"status": "STARTED", "result": {"pid": 123, "hostname": "worker"}},
        "retry-id": {"status": "RETRY", "result": ConnectionError("transient")},
        "success-index-id": {
            "status": "SUCCESS",
            "result": {"repository_id": "abc", "files_indexed": 10, "status": "complete"},
        },
        "success-ingest-id": {
            "status": "SUCCESS",
            "result": {"repo_url": "https://github.com/org/repo", "semantic_index_task_id": "idx-1"},
        },
        "failure-id": {"status": "FAILURE", "result": RuntimeError("TEI unreachable")},
        "empty-failure-id": {"status": "FAILURE", "result": RuntimeError()},
    }

    from app.core.task_history import TaskHistoryRepository

    class EmptySession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def run(self, query, **params):
            return type("R", (), {"single": lambda self: None})()

    empty_history = TaskHistoryRepository(session_factory=lambda: EmptySession())
    monkeypatch.setattr(repos_routes, "AsyncResult", FakeAsyncResult)

    pending = _run_sync(repos_routes.get_task_status("pending-id", history_repo=empty_history))
    assert pending.status == "PENDING"
    assert pending.result is None
    assert pending.error is None

    started = _run_sync(repos_routes.get_task_status("started-id", history_repo=empty_history))
    assert started.status == "STARTED"
    assert started.result is None
    assert started.error is None

    retrying = _run_sync(repos_routes.get_task_status("retry-id", history_repo=empty_history))
    assert retrying.status == "RETRY"
    assert retrying.result is None
    assert retrying.error is None

    success_idx = _run_sync(repos_routes.get_task_status("success-index-id", history_repo=empty_history))
    assert success_idx.status == "SUCCESS"
    assert success_idx.result == {"repository_id": "abc", "files_indexed": 10, "status": "complete"}
    assert success_idx.error is None

    success_ingest = _run_sync(repos_routes.get_task_status("success-ingest-id", history_repo=empty_history))
    assert success_ingest.status == "SUCCESS"
    assert success_ingest.result["semantic_index_task_id"] == "idx-1"
    assert success_ingest.error is None

    failed = _run_sync(repos_routes.get_task_status("failure-id", history_repo=empty_history))
    assert failed.status == "FAILURE"
    assert failed.result is None
    assert failed.error == "TEI unreachable"

    empty_failed = _run_sync(repos_routes.get_task_status("empty-failure-id", history_repo=empty_history))
    assert empty_failed.status == "FAILURE"
    assert empty_failed.result is None
    assert empty_failed.error == "RuntimeError"

    assert all(app is celery_app for _, app in seen_calls)