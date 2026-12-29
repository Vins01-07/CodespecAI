"""Regression tests for DiagramService subgraph selection and diagram routes."""

from __future__ import annotations

import random
from typing import Any
from urllib.parse import quote

from fastapi.testclient import TestClient

from app.api.deps import get_graph_builder
from app.core.diagrams.service import DiagramService
from app.main import app


REPO_URL = "https://github.com/Vins01-07/CodespecAI"


class FakeGraphBuilder:
    """In-memory GraphBuilder supporting paginated get_repo_nodes/get_repo_edges."""

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        repo_url: str = REPO_URL,
        repo_name: str = "CodespecAI",
        branch: str = "main",
    ) -> None:
        self._nodes = list(nodes)
        self._edges = list(edges)
        self._repo = {
            "url": repo_url,
            "name": repo_name,
            "branch": branch,
            "file_count": sum(1 for n in nodes if n.get("node_type") == "File"),
        }
        self.node_calls: list[tuple[int, int]] = []
        self.edge_calls: list[tuple[int, int]] = []

    def list_repositories(self) -> list[dict[str, Any]]:
        return [dict(self._repo)]

    def get_repo_nodes(self, repo_url: str, skip: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        if repo_url != self._repo["url"]:
            return []
        self.node_calls.append((skip, limit))
        return self._nodes[skip : skip + limit]

    def get_repo_edges(self, repo_url: str, skip: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        if repo_url != self._repo["url"]:
            return []
        self.edge_calls.append((skip, limit))
        return self._edges[skip : skip + limit]


def _make_node(
    node_id: str,
    node_type: str,
    file_path: str,
    name: str | None = None,
    language: str = "python",
) -> dict[str, Any]:
    return {
        "id": node_id,
        "node_type": node_type,
        "file_path": file_path,
        "name": name or node_id,
        "language": language,
        "line_start": None if node_type == "File" else 1,
        "line_end": None if node_type == "File" else 10,
    }


def _make_edge(from_id: str, relationship: str, to_id: str) -> dict[str, Any]:
    return {
        "from_id": from_id,
        "to_id": to_id,
        "relationship": relationship,
    }


def _build_class_heavy_fixture() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Reproduces the original bug:
    - 120 disconnected Class nodes appear first (so naive sorting + slicing keeps only Classes).
    - Connected File, Class, and Function nodes with IMPORTS, CALLS, EXTENDS, INSTANTIATES,
      USES, and DEFINES edges appear later in the node list.
    """
    nodes: list[dict[str, Any]] = [
        _make_node(f"aaa/orphan_{i:03d}.py::OrphanClass{i:03d}", "Class", f"aaa/orphan_{i:03d}.py", f"OrphanClass{i:03d}")
        for i in range(120)
    ]

    # Connected core subgraph
    nodes.extend(
        [
            _make_node("src/main.py", "File", "src/main.py"),
            _make_node("src/service.py", "File", "src/service.py"),
            _make_node("src/repo.py", "File", "src/repo.py"),
            _make_node("src/main.py::run", "Function", "src/main.py", "run"),
            _make_node("src/service.py::process", "Function", "src/service.py", "process"),
            _make_node("src/repo.py::load", "Function", "src/repo.py", "load"),
            _make_node("src/service.py::BaseService", "Class", "src/service.py", "BaseService"),
            _make_node("src/service.py::AppService", "Class", "src/service.py", "AppService"),
            _make_node("src/repo.py::Store", "Class", "src/repo.py", "Store"),
        ]
    )

    edges: list[dict[str, Any]] = [
        # Put noise DEFINES edges first to simulate arbitrary Neo4j ordering
        _make_edge("src/main.py", "DEFINES", "src/main.py::run"),
        _make_edge("src/service.py", "DEFINES", "src/service.py::process"),
        _make_edge("src/repo.py", "DEFINES", "src/repo.py::load"),
        _make_edge("src/service.py", "DEFINES", "src/service.py::AppService"),
        # Meaningful edges
        _make_edge("src/main.py", "IMPORTS", "src/service.py"),
        _make_edge("src/service.py", "IMPORTS", "src/repo.py"),
        _make_edge("src/main.py::run", "CALLS", "src/service.py::process"),
        _make_edge("src/service.py::process", "CALLS", "src/repo.py::load"),
        _make_edge("src/service.py::AppService", "EXTENDS", "src/service.py::BaseService"),
        _make_edge("src/main.py::run", "INSTANTIATES", "src/service.py::AppService"),
        _make_edge("src/service.py::process", "USES", "src/repo.py::Store"),
    ]
    return nodes, edges


def test_architecture_diagram_avoids_only_classes_and_returns_valid_edges():
    nodes, edges = _build_class_heavy_fixture()
    service = DiagramService(FakeGraphBuilder(nodes, edges))

    resp = service.build_architecture(REPO_URL, max_nodes=20, max_edges=50)

    assert resp.status == "ok"
    assert len(resp.nodes) == 20
    assert len(resp.edges) == 7
    assert resp.summary.edges == len(resp.edges)
    assert resp.summary.files > 0
    assert resp.summary.classes > 0
    assert resp.summary.functions > 0
    assert resp.summary.truncated is True

    node_ids = {n.id for n in resp.nodes}
    assert all(e.source in node_ids and e.target in node_ids for e in resp.edges)
    rels = {e.relationship for e in resp.edges}
    assert rels == {"IMPORTS", "CALLS", "EXTENDS", "INSTANTIATES", "USES"}


def test_mermaid_architecture_diagram_contains_edges():
    nodes, edges = _build_class_heavy_fixture()
    service = DiagramService(FakeGraphBuilder(nodes, edges))

    resp = service.build_mermaid(REPO_URL, diagram_type="architecture", max_nodes=12, max_edges=20)

    assert resp.status == "ok"
    assert resp.node_count > 0
    assert resp.edge_count > 0
    assert resp.truncated is True
    assert "flowchart LR" in resp.mermaid
    assert "-->|IMPORTS|" in resp.mermaid
    assert "-->|CALLS|" in resp.mermaid
    assert "-->|EXTENDS|" in resp.mermaid


def test_mermaid_module_dependencies_includes_imports_only():
    nodes, edges = _build_class_heavy_fixture()
    service = DiagramService(FakeGraphBuilder(nodes, edges))

    resp = service.build_mermaid(
        REPO_URL, diagram_type="module_dependencies", max_nodes=10, max_edges=20
    )

    assert resp.status == "ok"
    assert resp.node_count == 3
    assert resp.edge_count == 2
    assert resp.truncated is False
    assert "-->|IMPORTS|" in resp.mermaid
    assert "-->|CALLS|" not in resp.mermaid
    assert "-->|DEFINES|" not in resp.mermaid


def test_mermaid_symbols_includes_supported_symbol_relationships():
    nodes, edges = _build_class_heavy_fixture()
    service = DiagramService(FakeGraphBuilder(nodes, edges))

    resp = service.build_mermaid(REPO_URL, diagram_type="symbols", max_nodes=10, max_edges=20)

    assert resp.status == "ok"
    assert resp.edge_count == 5
    assert "-->|CALLS|" in resp.mermaid
    assert "-->|EXTENDS|" in resp.mermaid
    assert "-->|INSTANTIATES|" in resp.mermaid
    assert "-->|USES|" in resp.mermaid
    assert "-->|IMPORTS|" not in resp.mermaid
    assert "-->|DEFINES|" not in resp.mermaid


def test_limits_max_nodes_and_max_edges_are_respected_strictly():
    nodes, edges = _build_class_heavy_fixture()
    service = DiagramService(FakeGraphBuilder(nodes, edges))

    arch_small = service.build_architecture(REPO_URL, max_nodes=6, max_edges=2)
    assert len(arch_small.nodes) <= 6
    assert len(arch_small.edges) <= 2
    assert arch_small.summary.truncated is True
    node_ids = {n.id for n in arch_small.nodes}
    assert all(e.source in node_ids and e.target in node_ids for e in arch_small.edges)

    arch_one = service.build_architecture(REPO_URL, max_nodes=1, max_edges=10)
    assert len(arch_one.nodes) == 1
    assert len(arch_one.edges) == 0
    assert arch_one.summary.truncated is True


def test_disconnected_graph_without_edges_does_not_crash():
    nodes = [
        _make_node("a.py", "File", "a.py"),
        _make_node("b.py", "File", "b.py"),
        _make_node("a.py::Foo", "Class", "a.py", "Foo"),
    ]
    service = DiagramService(FakeGraphBuilder(nodes, edges=[]))

    arch = service.build_architecture(REPO_URL, max_nodes=10, max_edges=10)
    assert arch.status == "ok"
    assert len(arch.nodes) == 3
    assert arch.edges == []
    assert arch.summary.truncated is False

    mermaid = service.build_mermaid(REPO_URL, diagram_type="architecture", max_nodes=10, max_edges=10)
    assert mermaid.status == "ok"
    assert mermaid.node_count == 2  # File nodes fallback
    assert mermaid.edge_count == 0
    assert mermaid.truncated is False


def test_empty_graph_returns_valid_empty_responses():
    service = DiagramService(FakeGraphBuilder(nodes=[], edges=[]))

    arch = service.build_architecture(REPO_URL)
    assert arch.status == "empty"
    assert arch.nodes == []
    assert arch.edges == []
    assert arch.summary.edges == 0
    assert arch.summary.truncated is False

    mermaid = service.build_mermaid(REPO_URL, diagram_type="architecture")
    assert mermaid.status == "insufficient_data"
    assert mermaid.mermaid == ""
    assert mermaid.node_count == 0
    assert mermaid.edge_count == 0
    assert mermaid.truncated is False


def test_output_is_deterministic_regardless_of_input_order():
    nodes, edges = _build_class_heavy_fixture()
    service_a = DiagramService(FakeGraphBuilder(nodes, edges))

    rng = random.Random(42)
    shuffled_nodes = list(nodes)
    shuffled_edges = list(edges)
    rng.shuffle(shuffled_nodes)
    rng.shuffle(shuffled_edges)
    service_b = DiagramService(FakeGraphBuilder(shuffled_nodes, shuffled_edges))

    arch_a = service_a.build_architecture(REPO_URL, max_nodes=15, max_edges=20)
    arch_b = service_b.build_architecture(REPO_URL, max_nodes=15, max_edges=20)
    assert arch_a.model_dump() == arch_b.model_dump()

    mer_a = service_a.build_mermaid(REPO_URL, diagram_type="architecture", max_nodes=15, max_edges=20)
    mer_b = service_b.build_mermaid(REPO_URL, diagram_type="architecture", max_nodes=15, max_edges=20)
    assert mer_a.model_dump() == mer_b.model_dump()


def test_diagram_api_routes_end_to_end():
    nodes, edges = _build_class_heavy_fixture()
    app.dependency_overrides[get_graph_builder] = lambda: FakeGraphBuilder(nodes, edges)
    client = TestClient(app)
    encoded_repo = quote(REPO_URL, safe="")
    try:
        arch_resp = client.get(f"/api/v1/diagrams/{encoded_repo}/architecture?max_nodes=20&max_edges=50")
        mer_resp = client.get(
            f"/api/v1/diagrams/{encoded_repo}/mermaid?diagram_type=architecture&max_nodes=20&max_edges=50"
        )
    finally:
        app.dependency_overrides.clear()

    assert arch_resp.status_code == 200
    arch_data = arch_resp.json()
    assert arch_data["status"] == "ok"
    assert arch_data["summary"]["edges"] > 0
    node_ids = {n["id"] for n in arch_data["nodes"]}
    assert all(e["source"] in node_ids and e["target"] in node_ids for e in arch_data["edges"])

    assert mer_resp.status_code == 200
    mer_data = mer_resp.json()
    assert mer_data["status"] == "ok"
    assert mer_data["edge_count"] > 0
    assert mer_data["node_count"] > 0


def test_fetch_all_nodes_advances_past_all_duplicate_page(monkeypatch):
    monkeypatch.setattr("app.core.diagrams.service._NODE_PAGE_SIZE", 2)
    monkeypatch.setattr("app.core.diagrams.service._MAX_SCAN_NODES", 10)

    nodes = [
        _make_node("a.py", "File", "a.py"),
        _make_node("b.py", "File", "b.py"),
        # Entire second page consists of duplicates -> added == 0
        _make_node("a.py", "File", "a.py"),
        _make_node("b.py", "File", "b.py"),
        # Third page contains a valid new node that must still be loaded
        _make_node("c.py", "File", "c.py"),
    ]
    builder = FakeGraphBuilder(nodes, edges=[])
    service = DiagramService(builder)

    loaded, scan_truncated = service._fetch_all_nodes(REPO_URL)

    assert sorted(loaded.keys()) == ["a.py", "b.py", "c.py"]
    assert scan_truncated is False
    assert builder.node_calls == [(0, 2), (2, 2), (4, 2)]


def test_fetch_all_edges_advances_past_all_invalid_or_duplicate_page(monkeypatch):
    monkeypatch.setattr("app.core.diagrams.service._EDGE_PAGE_SIZE", 2)
    monkeypatch.setattr("app.core.diagrams.service._MAX_SCAN_EDGES", 10)

    edges = [
        # Page 1: one valid edge + one dangling edge
        _make_edge("a.py", "IMPORTS", "b.py"),
        _make_edge("a.py", "IMPORTS", "missing.py"),
        # Page 2: entirely duplicate and invalid rows -> added == 0
        _make_edge("a.py", "IMPORTS", "b.py"),
        _make_edge("", "IMPORTS", "b.py"),
        # Page 3: valid new edge that must still be loaded
        _make_edge("b.py", "IMPORTS", "c.py"),
    ]
    builder = FakeGraphBuilder(nodes=[], edges=edges)
    service = DiagramService(builder)

    loaded, scan_truncated = service._fetch_all_edges(REPO_URL, {"a.py", "b.py", "c.py"})

    assert [(e.source, e.relationship, e.target) for e in loaded] == [
        ("a.py", "IMPORTS", "b.py"),
        ("b.py", "IMPORTS", "c.py"),
    ]
    assert scan_truncated is False
    assert builder.edge_calls == [(0, 2), (2, 2), (4, 2)]


def test_scan_cap_counts_raw_scanned_rows_and_sets_truncated(monkeypatch):
    monkeypatch.setattr("app.core.diagrams.service._NODE_PAGE_SIZE", 2)
    monkeypatch.setattr("app.core.diagrams.service._MAX_SCAN_NODES", 4)
    monkeypatch.setattr("app.core.diagrams.service._EDGE_PAGE_SIZE", 2)
    monkeypatch.setattr("app.core.diagrams.service._MAX_SCAN_EDGES", 4)

    # 5 raw node rows (even though only 2 unique IDs exist) -> exceeds cap of 4
    nodes = [
        _make_node("a.py", "File", "a.py"),
        _make_node("a.py", "File", "a.py"),
        _make_node("b.py", "File", "b.py"),
        _make_node("a.py", "File", "a.py"),
        _make_node("c.py", "File", "c.py"),
    ]
    # 5 raw edge rows (duplicates/invalid count toward cap) -> exceeds cap of 4
    edges = [
        _make_edge("a.py", "IMPORTS", "b.py"),
        _make_edge("missing.py", "IMPORTS", "b.py"),
        _make_edge("a.py", "IMPORTS", "b.py"),
        _make_edge("", "", ""),
        _make_edge("b.py", "IMPORTS", "a.py"),
    ]
    builder = FakeGraphBuilder(nodes, edges)
    service = DiagramService(builder)

    arch = service.build_architecture(REPO_URL, max_nodes=20, max_edges=20)

    assert arch.status == "ok"
    assert sorted(n.id for n in arch.nodes) == ["a.py", "b.py"]
    assert [(e.source, e.relationship, e.target) for e in arch.edges] == [
        ("a.py", "IMPORTS", "b.py")
    ]
    assert arch.summary.truncated is True
    assert builder.node_calls == [(0, 2), (2, 2), (4, 1)]
    assert builder.edge_calls == [(0, 2), (2, 2), (4, 1)]


def test_exact_scan_cap_without_extra_rows_is_not_truncated(monkeypatch):
    monkeypatch.setattr("app.core.diagrams.service._NODE_PAGE_SIZE", 2)
    monkeypatch.setattr("app.core.diagrams.service._MAX_SCAN_NODES", 3)
    monkeypatch.setattr("app.core.diagrams.service._EDGE_PAGE_SIZE", 2)
    monkeypatch.setattr("app.core.diagrams.service._MAX_SCAN_EDGES", 2)

    nodes = [
        _make_node("a.py", "File", "a.py"),
        _make_node("b.py", "File", "b.py"),
        _make_node("c.py", "File", "c.py"),
    ]
    edges = [
        _make_edge("a.py", "IMPORTS", "b.py"),
        _make_edge("b.py", "IMPORTS", "c.py"),
    ]
    builder = FakeGraphBuilder(nodes, edges)
    service = DiagramService(builder)

    arch = service.build_architecture(REPO_URL, max_nodes=10, max_edges=10)

    assert arch.status == "ok"
    assert len(arch.nodes) == 3
    assert len(arch.edges) == 2
    assert arch.summary.truncated is False
