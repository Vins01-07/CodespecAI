"""Regression tests for GraphBuilder.get_repo_nodes and GraphBuilder.get_repo_edges."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from app.api.deps import get_graph_builder
from app.core.graph.builder import GraphBuilder
from app.main import app


class FakeGraphQuerySession:
    """In-memory Neo4j session simulating GraphBuilder node and edge queries."""

    def __init__(
        self,
        files: list[dict[str, Any]],
        defined_by_file: dict[str, list[dict[str, Any]]],
        edges: list[tuple[dict[str, Any], str, dict[str, Any]]],
    ) -> None:
        self.files = files
        self.defined_by_file = defined_by_file
        self.edges = edges
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query: str, **parameters: Any) -> list[dict[str, Any]]:
        self.calls.append((query, parameters))
        skip = parameters.get("skip", 0)
        limit = parameters.get("limit", 1000)
        repo_url = parameters["url"]

        if "UNWIND rows AS row" in query:
            assert 'node_type: "File"' in query
            assert "id: f.path" in query
            assert "name: f.path" in query
            assert "SKIP $skip LIMIT $limit" in query

            rows: list[dict[str, Any]] = []
            for file_node in self.files:
                if file_node["repo_url"] != repo_url:
                    continue
                rows.append(
                    {
                        "file_path": file_node["path"],
                        "language": file_node["language"],
                        "node_type": "File",
                        "id": file_node["path"],
                        "name": file_node["path"],
                        "line_start": None,
                        "line_end": None,
                        "docstring": None,
                    }
                )
                for entity in self.defined_by_file.get(file_node["path"], []):
                    rows.append(
                        {
                            "file_path": file_node["path"],
                            "language": file_node["language"],
                            "node_type": entity["node_type"],
                            "id": entity["id"],
                            "name": entity["name"],
                            "line_start": entity.get("line_start"),
                            "line_end": entity.get("line_end"),
                            "docstring": entity.get("docstring"),
                        }
                    )
            return rows[skip : skip + limit]

        assert "coalesce(a.id, a.path)   AS from_id" in query
        assert "coalesce(a.name, a.path) AS from_name" in query
        assert "coalesce(b.id, b.path)     AS to_id" in query or "coalesce(b.id, b.path)   AS to_id" in query
        assert "coalesce(b.name, b.path) AS to_name" in query
        assert "SKIP $skip LIMIT $limit" in query

        edge_rows: list[dict[str, Any]] = []
        for src, rel_type, dst in self.edges:
            if src["repo_url"] != repo_url or dst["repo_url"] != repo_url:
                continue
            edge_rows.append(
                {
                    "from_type": src["node_type"],
                    "from_id": src.get("id") or src.get("path"),
                    "from_name": src.get("name") or src.get("path"),
                    "from_path": src.get("path"),
                    "relationship": rel_type,
                    "to_type": dst["node_type"],
                    "to_id": dst.get("id") or dst.get("path"),
                    "to_name": dst.get("name") or dst.get("path"),
                    "to_path": dst.get("path"),
                }
            )
        return edge_rows[skip : skip + limit]


def _sample_session() -> FakeGraphQuerySession:
    repo_url = "https://example.test/repo"
    files = [
        {"repo_url": repo_url, "path": "src/empty.py", "language": "python", "node_type": "File"},
        {"repo_url": repo_url, "path": "src/app.py", "language": "python", "node_type": "File"},
        {"repo_url": repo_url, "path": "src/utils.py", "language": "python", "node_type": "File"},
    ]
    fn_main = {
        "repo_url": repo_url,
        "node_type": "Function",
        "id": "src/app.py::main",
        "name": "main",
        "line_start": 10,
        "line_end": 20,
        "docstring": "Entrypoint",
    }
    cls_service = {
        "repo_url": repo_url,
        "node_type": "Class",
        "id": "src/app.py::AppService",
        "name": "AppService",
        "line_start": 25,
        "line_end": 50,
        "docstring": "Service class",
    }
    fn_helper = {
        "repo_url": repo_url,
        "node_type": "Function",
        "id": "src/utils.py::helper",
        "name": "helper",
        "line_start": 1,
        "line_end": 5,
        "docstring": None,
    }
    defined_by_file = {
        "src/app.py": [fn_main, cls_service],
        "src/utils.py": [fn_helper],
    }
    edges = [
        (files[1], "IMPORTS", files[2]),
        (files[1], "DEFINES", fn_main),
        (fn_main, "CALLS", fn_helper),
    ]
    return FakeGraphQuerySession(files=files, defined_by_file=defined_by_file, edges=edges)


def test_get_repo_nodes_returns_file_function_and_class_nodes(monkeypatch):
    session = _sample_session()
    monkeypatch.setattr("app.core.graph.builder.get_session", lambda: session)

    nodes = GraphBuilder().get_repo_nodes("https://example.test/repo", skip=0, limit=50)

    assert len(nodes) == 6
    file_nodes = [n for n in nodes if n["node_type"] == "File"]
    assert [n["id"] for n in file_nodes] == ["src/empty.py", "src/app.py", "src/utils.py"]
    assert all(n["name"] == n["file_path"] and n["id"] == n["file_path"] for n in file_nodes)

    fn_nodes = [n for n in nodes if n["node_type"] == "Function"]
    assert [n["id"] for n in fn_nodes] == ["src/app.py::main", "src/utils.py::helper"]
    assert fn_nodes[0]["name"] == "main"
    assert fn_nodes[0]["docstring"] == "Entrypoint"

    cls_nodes = [n for n in nodes if n["node_type"] == "Class"]
    assert [n["id"] for n in cls_nodes] == ["src/app.py::AppService"]
    assert cls_nodes[0]["name"] == "AppService"
    assert cls_nodes[0]["line_start"] == 25

    paginated = GraphBuilder().get_repo_nodes("https://example.test/repo", skip=1, limit=2)
    assert len(paginated) == 2
    assert paginated[0]["id"] == "src/app.py"


def test_get_repo_edges_populates_file_endpoints_and_preserves_relationships(monkeypatch):
    session = _sample_session()
    monkeypatch.setattr("app.core.graph.builder.get_session", lambda: session)

    edges = GraphBuilder().get_repo_edges("https://example.test/repo", skip=0, limit=50)

    assert len(edges) == 3

    file_to_file = edges[0]
    assert file_to_file["relationship"] == "IMPORTS"
    assert file_to_file["from_type"] == "File"
    assert file_to_file["from_id"] == "src/app.py"
    assert file_to_file["from_name"] == "src/app.py"
    assert file_to_file["to_type"] == "File"
    assert file_to_file["to_id"] == "src/utils.py"
    assert file_to_file["to_name"] == "src/utils.py"

    file_to_fn = edges[1]
    assert file_to_fn["relationship"] == "DEFINES"
    assert file_to_fn["from_id"] == "src/app.py"
    assert file_to_fn["to_id"] == "src/app.py::main"
    assert file_to_fn["to_name"] == "main"

    fn_to_fn = edges[2]
    assert fn_to_fn["relationship"] == "CALLS"
    assert fn_to_fn["from_id"] == "src/app.py::main"
    assert fn_to_fn["to_id"] == "src/utils.py::helper"

    paginated = GraphBuilder().get_repo_edges("https://example.test/repo", skip=1, limit=1)
    assert len(paginated) == 1
    assert paginated[0]["relationship"] == "DEFINES"


def test_graph_routes_return_formatted_nodes_and_edges(monkeypatch):
    session = _sample_session()
    monkeypatch.setattr("app.core.graph.builder.get_session", lambda: session)
    app.dependency_overrides[get_graph_builder] = lambda: GraphBuilder()
    client = TestClient(app)
    try:
        nodes_resp = client.get("/api/v1/graph/https%3A%2F%2Fexample.test%2Frepo/nodes")
        edges_resp = client.get("/api/v1/graph/https%3A%2F%2Fexample.test%2Frepo/edges")
    finally:
        app.dependency_overrides.clear()

    assert nodes_resp.status_code == 200
    assert any(n["node_type"] == "File" and n["id"] == "src/empty.py" for n in nodes_resp.json())

    assert edges_resp.status_code == 200
    imports_edge = edges_resp.json()[0]
    assert imports_edge["from_id"] == "src/app.py"
    assert imports_edge["to_id"] == "src/utils.py"
