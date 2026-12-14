from fastapi.testclient import TestClient

from app.api.deps import (
    get_graph_builder,
    get_hybrid_retrieval_service,
    get_impact_service,
    get_task_history_repository,
)
from app.api.routes import repos as repos_routes
from app.core.impact.service import EntityNotFoundError
from app.core.task_history import TaskHistoryRepository
from app.main import app
from app.models.impact import (
    ImpactAnalysisResponse,
    ImpactEntity,
)
from app.models.retrieval import HybridRetrievalResponse


class FakeImpactService:
    def analyze(self, **kwargs):
        if kwargs["entity_id"] == "missing":
            raise EntityNotFoundError("not present")
        return ImpactAnalysisResponse(
            repository_id="opaque-repo",
            root=ImpactEntity(id=kwargs["entity_id"], kind="function"),
            direct_dependencies=[],
            transitive_dependencies=[],
            affected_dependents=[],
            max_depth=kwargs["max_depth"],
            truncated=False,
        )


class FakeRetrievalService:
    def search(self, **kwargs):
        return HybridRetrievalResponse(
            repository_id="opaque-repo",
            query_id="query-id",
            items=[],
            graph_evidence=[],
            truncated=False,
        )


class EmptyNeo4jSession:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query, **params):
        class EmptyResult:
            def single(self):
                return None

        return EmptyResult()


def test_impact_endpoint_returns_structured_results_and_not_found():
    app.dependency_overrides[get_impact_service] = lambda: FakeImpactService()
    client = TestClient(app)
    try:
        response = client.post(
            "/api/v1/impact/analyze",
            json={"repo_url": "repo", "entity_kind": "function", "entity_id": "src/a.py::run"},
        )
        missing = client.post(
            "/api/v1/impact/analyze",
            json={"repo_url": "repo", "entity_kind": "function", "entity_id": "missing"},
        )
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["root"]["id"] == "src/a.py::run"
    assert missing.status_code == 404


def test_retrieval_and_rag_endpoints_share_grounded_contract():
    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: FakeRetrievalService()
    client = TestClient(app)
    request = {"repo_url": "repo", "query": "how is a request handled?"}
    try:
        retrieval = client.post("/api/v1/retrieval/search", json=request)
        context = client.post("/api/v1/rag/context", json=request)
        invalid = client.post("/api/v1/retrieval/search", json={**request, "top_k": 51})
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert retrieval.status_code == 200
    assert context.status_code == 200
    assert retrieval.json()["query_id"] == context.json()["query_id"]
    assert invalid.status_code == 422


def test_reindex_endpoint_requires_known_repo_and_schedules_task(monkeypatch, tmp_path):
    class FakeBuilder:
        def list_repositories(self):
            return [{"url": "repo-url"}]

    class FakeTask:
        id = "index-task-id"

    app.dependency_overrides[get_graph_builder] = lambda: FakeBuilder()
    app.dependency_overrides[get_task_history_repository] = lambda: TaskHistoryRepository(
        session_factory=lambda: EmptyNeo4jSession()
    )
    monkeypatch.setattr(
        "app.api.routes.repos.resolve_repository_workspace",
        lambda repo_url, workspace: tmp_path,
    )
    monkeypatch.setattr(
        repos_routes,
        "index_repository_task",
        type("FakeIndexTask", (), {"delay": staticmethod(lambda *args: FakeTask())}),
    )
    client = TestClient(app)
    try:
        accepted = client.post("/api/v1/repos/index", json={"repo_url": "repo-url"})
        missing = client.post("/api/v1/repos/index", json={"repo_url": "other-repo"})
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert accepted.status_code == 202
    assert accepted.json()["task_id"] == "index-task-id"
    assert missing.status_code == 404


def test_task_status_endpoint_returns_pending_started_success_and_failure(monkeypatch):
    from app.workers.celery_app import celery_app

    states = {
        "task-pending": ("PENDING", None),
        "task-started": ("STARTED", {"pid": 42, "hostname": "embedding-worker"}),
        "task-success": ("SUCCESS", {"files_indexed": 5, "chunks_indexed": 20, "status": "complete"}),
        "task-failure": ("FAILURE", ValueError("Repository workspace was not found")),
    }

    class FakeAsyncResult:
        def __init__(self, task_id, app=None):
            assert app is celery_app
            self.status, self.result = states[task_id]

        def successful(self):
            return self.status == "SUCCESS"

        def failed(self):
            return self.status == "FAILURE"

    app.dependency_overrides[get_task_history_repository] = lambda: TaskHistoryRepository(
        session_factory=lambda: EmptyNeo4jSession()
    )
    monkeypatch.setattr(repos_routes, "AsyncResult", FakeAsyncResult)
    client = TestClient(app)
    try:
        pending = client.get("/api/v1/repos/task/task-pending")
        started = client.get("/api/v1/repos/task/task-started")
        success = client.get("/api/v1/repos/task/task-success")
        failure = client.get("/api/v1/repos/task/task-failure")
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert pending.status_code == 200
    assert pending.json()["status"] == "PENDING"
    assert pending.json()["result"] is None
    assert pending.json()["error"] is None

    assert started.status_code == 200
    assert started.json()["status"] == "STARTED"
    assert started.json()["result"] is None
    assert started.json()["error"] is None

    assert success.status_code == 200
    assert success.json()["status"] == "SUCCESS"
    assert success.json()["result"] == {"files_indexed": 5, "chunks_indexed": 20, "status": "complete"}
    assert success.json()["error"] is None

    assert failure.status_code == 200
    assert failure.json()["status"] == "FAILURE"
    assert failure.json()["result"] is None
    assert failure.json()["error"] == "Repository workspace was not found"
