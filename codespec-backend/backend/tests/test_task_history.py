"""Tests for permanent Neo4j task history, recovery, stale detection, and Redis fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app.api.deps import get_graph_builder, get_task_history_repository
from app.api.routes import repos as repos_routes
from app.core.task_history import TaskHistoryRepository, TaskRunRecord, TaskStatusUnavailable
from app.main import app
from app.workers import tasks


class InMemoryNeo4jTaskStore:
    """Simulates Neo4j TaskRun persistence across simulated backend/worker restarts."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.unavailable = False

    def session_factory(self):
        store = self

        class FakeResult:
            def __init__(self, row):
                self._row = row

            def single(self):
                return self._row

        class FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def run(self, query: str, **params):
                if store.unavailable:
                    raise ConnectionError("Neo4j unavailable")
                task_id = params["task_id"]
                now = params.get("now")

                if "RETURN t.task_id AS task_id" in query and "SET t.status = 'FAILURE'" not in query:
                    row = store.nodes.get(task_id)
                    return FakeResult(dict(row) if row is not None else None)

                if "WHERE t.status IN ['PENDING', 'STARTED', 'RETRY']" in query:
                    row = store.nodes.get(task_id)
                    if row is not None and row["status"] in ("PENDING", "STARTED", "RETRY"):
                        row["status"] = "FAILURE"
                        row["interrupted"] = True
                        row["error"] = row.get("error") or params["reason"]
                        row["completed_at"] = row.get("completed_at") or now
                        row["updated_at"] = now
                        return FakeResult(dict(row))
                    return FakeResult(None)

                if "ON CREATE SET" in query and "t.status = 'PENDING'" in query and "FOREACH" not in query.split("WITH t")[0]:
                    if task_id not in store.nodes:
                        store.nodes[task_id] = {
                            "task_id": task_id,
                            "status": "PENDING",
                            "task_name": params.get("task_name"),
                            "repo_url": params.get("repo_url"),
                            "files_scanned": 0,
                            "files_indexed": 0,
                            "chunks_indexed": 0,
                            "failed_files": 0,
                            "retry_count": 0,
                            "result_json": None,
                            "error": None,
                            "interrupted": False,
                            "created_at": now,
                            "started_at": None,
                            "updated_at": now,
                            "completed_at": None,
                            "last_heartbeat_at": now,
                        }
                    else:
                        row = store.nodes[task_id]
                        row["task_name"] = row["task_name"] or params.get("task_name")
                        row["repo_url"] = row["repo_url"] or params.get("repo_url")
                    return FakeResult(None)

                if "SET t.status = 'STARTED'" in query:
                    row = store.nodes.setdefault(
                        task_id,
                        {
                            "task_id": task_id,
                            "status": "PENDING",
                            "task_name": params.get("task_name"),
                            "repo_url": params.get("repo_url"),
                            "files_scanned": 0,
                            "files_indexed": 0,
                            "chunks_indexed": 0,
                            "failed_files": 0,
                            "retry_count": params.get("retry_count") or 0,
                            "result_json": None,
                            "error": None,
                            "interrupted": False,
                            "created_at": now,
                            "started_at": None,
                            "updated_at": now,
                            "completed_at": None,
                            "last_heartbeat_at": now,
                        },
                    )
                    if row["status"] in ("PENDING", "STARTED", "RETRY") and not row["interrupted"]:
                        row["status"] = "STARTED"
                        row["task_name"] = params.get("task_name") or row["task_name"]
                        row["repo_url"] = params.get("repo_url") or row["repo_url"]
                        row["started_at"] = row["started_at"] or now
                        row["updated_at"] = now
                        row["last_heartbeat_at"] = now
                        row["error"] = None
                        if params.get("retry_count") is not None:
                            row["retry_count"] = params["retry_count"]
                    return FakeResult(None)

                if "SET t.repository_url = coalesce" in query:
                    row = store.nodes.get(task_id)
                    if row is not None and row["status"] in ("PENDING", "STARTED", "RETRY") and not row["interrupted"]:
                        if params.get("repo_url") is not None:
                            row["repo_url"] = params["repo_url"]
                        for field in ("files_scanned", "files_indexed", "chunks_indexed", "failed_files"):
                            if params.get(field) is not None:
                                row[field] = params[field]
                        row["updated_at"] = now
                        row["last_heartbeat_at"] = now
                    return FakeResult(None)

                if "SET t.status = 'RETRY'" in query:
                    row = store.nodes.setdefault(
                        task_id,
                        {
                            "task_id": task_id,
                            "status": "RETRY",
                            "task_name": params.get("task_name"),
                            "repo_url": params.get("repo_url"),
                            "files_scanned": 0,
                            "files_indexed": 0,
                            "chunks_indexed": 0,
                            "failed_files": 0,
                            "retry_count": params["retry_count"],
                            "result_json": None,
                            "error": params["error"],
                            "interrupted": False,
                            "created_at": now,
                            "started_at": None,
                            "updated_at": now,
                            "completed_at": None,
                            "last_heartbeat_at": now,
                        },
                    )
                    if row["status"] in ("PENDING", "STARTED", "RETRY") and not row["interrupted"]:
                        row["status"] = "RETRY"
                        row["task_name"] = params.get("task_name") or row["task_name"]
                        row["repo_url"] = params.get("repo_url") or row["repo_url"]
                        row["error"] = params["error"]
                        row["retry_count"] = params["retry_count"]
                        row["updated_at"] = now
                        row["last_heartbeat_at"] = now
                    return FakeResult(None)

                if "SET t.status = 'SUCCESS'" in query:
                    row = store.nodes.setdefault(
                        task_id,
                        {
                            "task_id": task_id,
                            "status": "PENDING",
                            "task_name": params.get("task_name"),
                            "repo_url": params.get("repo_url"),
                            "files_scanned": 0,
                            "files_indexed": 0,
                            "chunks_indexed": 0,
                            "failed_files": 0,
                            "retry_count": 0,
                            "result_json": None,
                            "error": None,
                            "interrupted": False,
                            "created_at": now,
                            "started_at": None,
                            "updated_at": now,
                            "completed_at": None,
                            "last_heartbeat_at": now,
                        },
                    )
                    if row["status"] != "FAILURE" and not row["interrupted"]:
                        row["status"] = "SUCCESS"
                        row["task_name"] = params.get("task_name") or row["task_name"]
                        row["repo_url"] = params.get("repo_url") or row["repo_url"]
                        row["result_json"] = params.get("result_json")
                        for field in ("files_scanned", "files_indexed", "chunks_indexed", "failed_files"):
                            if params.get(field) is not None:
                                row[field] = params[field]
                        row["error"] = None
                        row["completed_at"] = row["completed_at"] or now
                        row["updated_at"] = now
                        row["last_heartbeat_at"] = now
                    return FakeResult(None)

                if "SET t.status = 'FAILURE'" in query:
                    row = store.nodes.setdefault(
                        task_id,
                        {
                            "task_id": task_id,
                            "status": "PENDING",
                            "task_name": params.get("task_name"),
                            "repo_url": params.get("repo_url"),
                            "files_scanned": 0,
                            "files_indexed": 0,
                            "chunks_indexed": 0,
                            "failed_files": 0,
                            "retry_count": params.get("retry_count") or 0,
                            "result_json": None,
                            "error": None,
                            "interrupted": False,
                            "created_at": now,
                            "started_at": None,
                            "updated_at": now,
                            "completed_at": None,
                            "last_heartbeat_at": now,
                        },
                    )
                    if row["status"] != "SUCCESS":
                        row["status"] = "FAILURE"
                        row["task_name"] = params.get("task_name") or row["task_name"]
                        row["repo_url"] = params.get("repo_url") or row["repo_url"]
                        row["error"] = params["error"]
                        row["result_json"] = (
                            params.get("result_json") or row.get("result_json")
                        )
                        for field in (
                            "files_scanned",
                            "files_indexed",
                            "chunks_indexed",
                            "failed_files",
                        ):
                            if params.get(field) is not None:
                                row[field] = params[field]
                        row["interrupted"] = bool(params.get("interrupted") or row["interrupted"])
                        if params.get("retry_count") is not None:
                            row["retry_count"] = params["retry_count"]
                        row["completed_at"] = row["completed_at"] or now
                        row["updated_at"] = now
                    return FakeResult(None)

                return FakeResult(None)

        return FakeSession()


def test_task_history_survives_redis_expiration_and_restarts():
    store = InMemoryNeo4jTaskStore()
    now = [datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)]
    repo = TaskHistoryRepository(session_factory=store.session_factory, clock=lambda: now[0])

    task_id = "task-114-files"
    repo.record_submitted(task_id, "codespec.index_repository", repo_url="https://github.com/org/repo")
    now[0] += timedelta(seconds=2)
    repo.record_started(task_id, "codespec.index_repository", repo_url="https://github.com/org/repo")
    now[0] += timedelta(seconds=10)
    repo.record_progress(
        task_id,
        repo_url="https://github.com/org/repo",
        files_scanned=114,
        files_indexed=50,
        chunks_indexed=320,
        failed_files=0,
    )
    now[0] += timedelta(seconds=30)
    expected_result = {
        "repository_id": "abc123",
        "files_scanned": 114,
        "files_indexed": 114,
        "chunks_indexed": 765,
        "failed_files": 0,
        "status": "complete",
    }
    repo.record_success(task_id, expected_result, task_name="codespec.index_repository", repo_url="https://github.com/org/repo")

    # Duplicate/out-of-order submission must not regress SUCCESS back to PENDING
    repo.record_submitted(task_id, "codespec.index_repository", repo_url="https://github.com/org/repo")
    assert len(store.nodes) == 1

    # Simulate 25h elapsed (Redis metadata expired -> PENDING) + new TaskHistoryRepository instance (backend restart)
    now[0] += timedelta(hours=25)
    restarted_repo = TaskHistoryRepository(session_factory=store.session_factory, clock=lambda: now[0])
    resolved = restarted_repo.resolve_status(task_id, lambda _tid: {"status": "PENDING"})

    assert resolved.task_id == task_id
    assert resolved.status == "SUCCESS"
    assert resolved.result == expected_result
    assert resolved.files_scanned == 114
    assert resolved.files_indexed == 114
    assert resolved.chunks_indexed == 765
    assert resolved.failed_files == 0
    assert resolved.error is None
    assert resolved.created_at is not None
    assert resolved.started_at is not None
    assert resolved.completed_at is not None


def test_task_history_serves_record_when_redis_is_unavailable_and_handles_unknown_id():
    store = InMemoryNeo4jTaskStore()
    repo = TaskHistoryRepository(session_factory=store.session_factory)
    repo.record_submitted("done-task", "codespec.index_repository", repo_url="https://github.com/org/repo")
    repo.record_success("done-task", {"files_scanned": 3, "files_indexed": 3, "chunks_indexed": 9, "failed_files": 0})

    def broken_redis(_tid: str):
        raise ConnectionError("Redis down")

    # Terminal record in Neo4j does not require Redis at all
    done_resp = repo.resolve_status("done-task", broken_redis)
    assert done_resp.status == "SUCCESS"
    assert done_resp.result["chunks_indexed"] == 9

    # Unknown task ID with healthy Redis returning PENDING
    unknown_resp = repo.resolve_status("unknown-id", lambda _tid: {"status": "PENDING"})
    assert unknown_resp.status == "PENDING"
    assert unknown_resp.result is None

    # Unknown task ID when Redis is unavailable still degrades gracefully if Neo4j is up
    unknown_redis_down = repo.resolve_status("unknown-id", broken_redis)
    assert unknown_redis_down.status == "PENDING"

    # Both Neo4j and Redis unavailable -> TaskStatusUnavailable (HTTP 503)
    store.unavailable = True
    with pytest.raises(TaskStatusUnavailable):
        repo.resolve_status("done-task", broken_redis)


def test_stale_interrupted_task_marks_failure_and_cannot_become_success():
    store = InMemoryNeo4jTaskStore()
    now = [datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)]
    repo = TaskHistoryRepository(
        session_factory=store.session_factory,
        clock=lambda: now[0],
        stale_timeout_seconds=120,
    )

    repo.record_submitted("crashed-task", "codespec.index_repository", repo_url="https://github.com/org/repo")
    repo.record_started("crashed-task", "codespec.index_repository", repo_url="https://github.com/org/repo")
    repo.record_progress("crashed-task", files_scanned=10, files_indexed=4, chunks_indexed=12)

    # Advance past stale timeout without heartbeat (worker crashed)
    now[0] += timedelta(seconds=180)
    resp = repo.resolve_status("crashed-task", lambda _tid: {"status": "PENDING"})
    assert resp.status == "FAILURE"
    assert resp.result is None
    assert "interrupted" in (resp.error or "").lower()

    # Interrupted task must never be marked SUCCESS later
    repo.record_success("crashed-task", {"files_scanned": 10, "files_indexed": 10, "chunks_indexed": 30})
    after = repo.resolve_status("crashed-task", lambda _tid: {"status": "SUCCESS", "result": {"files_indexed": 10}})
    assert after.status == "FAILURE"
    assert after.result is None


def test_index_task_persists_retry_and_failure_and_success_lifecycle(monkeypatch, tmp_path: Path):
    store = InMemoryNeo4jTaskStore()
    repo = TaskHistoryRepository(session_factory=store.session_factory)
    monkeypatch.setattr(tasks, "_task_history", repo)

    # Mock Qdrant, embeddings, Redis lock, and RepositoryIndexingService
    class FakeVectorStore:
        def ensure_collection(self):
            return None

    monkeypatch.setattr(tasks, "QdrantVectorStore", FakeVectorStore)
    monkeypatch.setattr(tasks, "_build_embedding_provider", lambda: object())
    monkeypatch.setattr(tasks.Redis, "from_url", staticmethod(lambda url: object()))
    monkeypatch.setattr(tasks, "RedisRepositoryLock", lambda *a, **kw: (lambda _key: None))

    # 1. Transient error -> records RETRY and increments retry_count
    class RetryIndexingService:
        def __init__(self, *args, **kwargs):
            pass

        def index_repository(self, repo_dir, repo_url, progress_callback=None):
            if progress_callback:
                progress_callback({"files_scanned": 5, "files_indexed": 2, "chunks_indexed": 6, "failed_files": 0})
            raise TimeoutError("TEI timeout")

    monkeypatch.setattr(tasks, "RepositoryIndexingService", RetryIndexingService)
    res_retry = tasks.index_repository_task.apply(args=[str(tmp_path), "https://github.com/org/repo"])
    # In eager .apply(), Celery executes retries up to max_retries=3 and then fails
    assert res_retry.status == "FAILURE"
    stored = repo.get_task(res_retry.id)
    assert stored is not None
    assert stored.status == "FAILURE"
    assert "TEI timeout" in (stored.error or "")

    # 2. Successful indexing run -> records progress and final SUCCESS metrics
    class SuccessIndexingService:
        def __init__(self, *args, **kwargs):
            pass

        def index_repository(self, repo_dir, repo_url, progress_callback=None):
            if progress_callback:
                progress_callback({"files_scanned": 2, "files_indexed": 2, "chunks_indexed": 7, "failed_files": 0})
            return {
                "repository_id": "repo-hash",
                "files_scanned": 2,
                "files_indexed": 2,
                "chunks_indexed": 7,
                "failed_files": 0,
                "status": "complete",
            }

    monkeypatch.setattr(tasks, "RepositoryIndexingService", SuccessIndexingService)
    res_ok = tasks.index_repository_task.apply(args=[str(tmp_path), "https://github.com/org/repo"])
    assert res_ok.status == "SUCCESS"
    ok_record = repo.get_task(res_ok.id)
    assert ok_record is not None
    assert ok_record.status == "SUCCESS"
    assert ok_record.files_scanned == 2
    assert ok_record.files_indexed == 2
    assert ok_record.chunks_indexed == 7
    assert ok_record.failed_files == 0


def test_task_status_api_serves_durable_neo4j_history_when_redis_expired(monkeypatch, tmp_path: Path):
    store = InMemoryNeo4jTaskStore()
    repo = TaskHistoryRepository(session_factory=store.session_factory)

    class FakeBuilder:
        def list_repositories(self):
            return [{"url": "https://github.com/org/repo"}]

    class FakeTask:
        id = "durable-task-1"

    app.dependency_overrides[get_graph_builder] = lambda: FakeBuilder()
    app.dependency_overrides[get_task_history_repository] = lambda: repo
    monkeypatch.setattr("app.api.routes.repos.resolve_repository_workspace", lambda u, w: tmp_path)
    monkeypatch.setattr(
        repos_routes,
        "index_repository_task",
        type("FakeIndexTask", (), {"delay": staticmethod(lambda *args: FakeTask())}),
    )
    # Simulate Redis returning PENDING (e.g. after 24h TTL expiration)
    monkeypatch.setattr(repos_routes, "_read_redis_task_state", lambda _tid: {"status": "PENDING"})

    client = TestClient(app)
    try:
        post_resp = client.post("/api/v1/repos/index", json={"repo_url": "https://github.com/org/repo"})
        assert post_resp.status_code == 202
        assert post_resp.json()["task_id"] == "durable-task-1"

        # Worker finishes and writes Neo4j SUCCESS
        repo.record_started("durable-task-1", "codespec.index_repository", repo_url="https://github.com/org/repo")
        repo.record_success(
            "durable-task-1",
            {"repository_id": "hash", "files_scanned": 114, "files_indexed": 114, "chunks_indexed": 765, "failed_files": 0, "status": "complete"},
            task_name="codespec.index_repository",
            repo_url="https://github.com/org/repo",
        )

        # Even though Redis reports PENDING (expired), GET /repos/task/{id} returns SUCCESS
        status_resp = client.get("/api/v1/repos/task/durable-task-1")
        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["status"] == "SUCCESS"
        assert body["files_scanned"] == 114
        assert body["files_indexed"] == 114
        assert body["chunks_indexed"] == 765
        assert body["result"]["chunks_indexed"] == 765

        # Both Neo4j and Redis unavailable -> 503
        store.unavailable = True
        monkeypatch.setattr(repos_routes, "_read_redis_task_state", lambda _tid: (_ for _ in ()).throw(ConnectionError("down")))
        outage_resp = client.get("/api/v1/repos/task/durable-task-1")
        assert outage_resp.status_code == 503
    finally:
        client.close()
        app.dependency_overrides.clear()


def test_task_history_persists_and_exposes_failed_file_details():
    store = InMemoryNeo4jTaskStore()
    repo = TaskHistoryRepository(session_factory=store.session_factory)
    details = [
        {
            "file_path": "src/large.py",
            "reason": "File size exceeds max_file_bytes (50)",
            "error_type": "FileTooLarge",
        }
    ]
    payload = {
        "repository_id": "hash",
        "files_scanned": 2,
        "files_indexed": 1,
        "chunks_indexed": 3,
        "failed_files": 1,
        "failed_file_details": details,
        "status": "partial",
    }

    repo.record_success("partial-task-1", payload, task_name="codespec.index_repository", repo_url="https://github.com/org/repo")
    resolved = repo.resolve_status("partial-task-1", lambda _tid: None)

    assert resolved.status == "SUCCESS"
    assert resolved.failed_files == 1
    assert resolved.failed_file_details == details
    assert resolved.result["failed_file_details"] == details

    # Backward compatibility when result has no failed_file_details
    repo.record_success(
        "legacy-task-1",
        {"repository_id": "hash", "files_scanned": 1, "files_indexed": 1, "chunks_indexed": 2, "failed_files": 0, "status": "complete"},
        task_name="codespec.index_repository",
        repo_url="https://github.com/org/repo",
    )
    legacy = repo.resolve_status("legacy-task-1", lambda _tid: None)
    assert legacy.failed_file_details is None


def test_task_history_exposes_partial_result_for_terminal_failure():
    store = InMemoryNeo4jTaskStore()
    repo = TaskHistoryRepository(session_factory=store.session_factory)
    result = {
        "status": "partial",
        "files_scanned": 2,
        "files_indexed": 1,
        "chunks_indexed": 3,
        "failed_files": 1,
        "failed_file_details": [
            {"file_path": "src/broken.py", "reason": "parse failed"}
        ],
    }
    repo.record_submitted("partial-task", "codespec.index_repository")
    repo.record_failure(
        "partial-task",
        "Semantic indexing incomplete: 1 of 2 files failed",
        result=result,
    )

    response = repo.resolve_status("partial-task", lambda _task_id: None)

    assert response.status == "FAILURE"
    assert response.error == "Semantic indexing incomplete: 1 of 2 files failed"
    assert response.result == result
    assert response.failed_file_details == result["failed_file_details"]
    assert response.files_scanned == 2
    assert response.files_indexed == 1
    assert response.chunks_indexed == 3
    assert response.failed_files == 1


def test_repository_pipeline_task_listing_returns_graph_and_semantic_history():
    rows = [
        {
            "task_id": "graph-task",
            "status": "SUCCESS",
            "task_name": "codespec.ingest_git_repo",
            "repo_url": "https://github.com/org/repo",
            "result_json": '{"semantic_index_task_id":"semantic-task"}',
            "created_at": "2027-01-01T10:00:00+00:00",
        },
        {
            "task_id": "semantic-task",
            "status": "RETRY",
            "task_name": "codespec.index_repository",
            "repo_url": "https://github.com/org/repo",
            "retry_count": 2,
            "error": "embedding service unavailable",
            "created_at": "2027-01-01T10:00:01+00:00",
        },
    ]

    class PipelineSession:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def run(self, query):
            assert "codespec.ingest_git_repo" in query
            assert "codespec.index_repository" in query
            return rows

    tasks = TaskHistoryRepository(session_factory=PipelineSession).list_repository_pipeline_tasks()

    assert [task.task_id for task in tasks] == ["graph-task", "semantic-task"]
    assert isinstance(tasks[0], TaskRunRecord)
    assert tasks[0].result == {"semantic_index_task_id": "semantic-task"}
    assert tasks[1].status == "RETRY"
    assert tasks[1].retry_count == 2
    assert tasks[1].to_response().error == "embedding service unavailable"

