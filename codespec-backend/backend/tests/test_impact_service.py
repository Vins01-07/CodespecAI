from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest

from app.core.impact.service import (
    EntityNotFoundError,
    ImpactService,
    ImpactStorageError,
)
from app.core.repository_identity import repository_id


ROOT_ID = "src/entry.py::run"


class FakeResult:
    def __init__(self, records: list[dict[str, Any]]):
        self.records = records

    def single(self) -> dict[str, Any] | None:
        return self.records[0] if self.records else None

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.records)


class FakeSession:
    def __init__(self, root: dict[str, Any] | None, outgoing: list, incoming: list):
        self.root = root
        self.outgoing = outgoing
        self.incoming = incoming
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query: str, **parameters: Any) -> FakeResult:
        self.calls.append((query, parameters))
        if "RETURN labels(root)" in query:
            return FakeResult([self.root] if self.root else [])
        if ")-[rels:" in query:
            return FakeResult(self.outgoing)
        return FakeResult(self.incoming)


def make_record(entity_ids: list[str], relationships: list[str], depth: int):
    return {
        "entities": [
            {
                "id": entity_id,
                "kind": "Function",
                "name": entity_id.rsplit("::", 1)[-1],
                "file_path": entity_id.split("::", 1)[0],
                "line_start": depth,
                "line_end": depth + 2,
            }
            for entity_id in entity_ids
        ],
        "relationships": relationships,
        "depth": depth,
    }


def test_impact_reports_direct_transitive_and_reverse_dependents():
    caller_id = "src/client.py::call_entry"
    upstream_id = "src/api.py::handle"
    direct_id = "src/service.py::load"
    transitive_id = "src/storage.py::read"
    fake_session = FakeSession(
        root={
            "id": ROOT_ID,
            "kind": "Function",
            "name": "run",
            "file_path": "src/entry.py",
            "line_start": 4,
            "line_end": 10,
        },
        outgoing=[
            make_record([ROOT_ID, direct_id], ["CALLS"], 1),
            make_record([ROOT_ID, direct_id, transitive_id], ["CALLS", "USES"], 2),
        ],
        incoming=[
            make_record([ROOT_ID, caller_id], ["CALLS"], 1),
            make_record([ROOT_ID, caller_id, upstream_id], ["CALLS", "CALLS"], 2),
        ],
    )

    result = ImpactService(lambda: fake_session).analyze(
        "https://example.test/repo", "function", ROOT_ID
    )

    assert [entry.entity.id for entry in result.direct_dependencies] == [direct_id]
    assert [entry.entity.id for entry in result.transitive_dependencies] == [transitive_id]
    assert [entry.entity.id for entry in result.affected_dependents] == [caller_id, upstream_id]
    assert result.affected_dependents[0].relationship_path == ["CALLS"]
    assert all(call[1]["repo_url"] == "https://example.test/repo" for call in fake_session.calls)
    assert all("candidate.repo_url = $repo_url" in call[0] for call in fake_session.calls[1:])


def test_impact_missing_entity_is_distinct_from_storage_failure():
    missing_session = FakeSession(None, [], [])
    with pytest.raises(EntityNotFoundError):
        ImpactService(lambda: missing_session).analyze("repo", "class", "Missing")

    def fail_session():
        raise OSError("database unavailable")

    with pytest.raises(ImpactStorageError):
        ImpactService(fail_session).analyze("repo", "class", "Missing")


def test_repository_id_is_stable_opaque_and_rejects_blank_keys():
    assert repository_id("  zip://fixture\n") == repository_id("zip://fixture")
    assert repository_id("zip://fixture") != "zip://fixture"
    with pytest.raises(ValueError):
        repository_id("  ")


def test_repository_id_is_stable_opaque_and_rejects_blank_keys():
    assert repository_id("  zip://fixture\n") == repository_id("zip://fixture")
    assert repository_id("zip://fixture") != "zip://fixture"
    with pytest.raises(ValueError):
        repository_id("  ")


class FakeGraphSession:
    """In-memory graph session that enforces Cypher root binding and repo filtering."""

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        edges: list[tuple[str, str, str, str]],
    ) -> None:
        # edges: (src_repo_key, src_key, rel_type, dst_key)
        self.nodes = nodes
        self.edges = edges
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    @staticmethod
    def _node_key(node: dict[str, Any]) -> str:
        return node.get("id") or node["path"]

    def _find_root(
        self, label: str, key_prop: str, repo_url: str, entity_id: str
    ) -> dict[str, Any] | None:
        for node in self.nodes:
            if (
                node["kind"] == label
                and node["repo_url"] == repo_url
                and node.get(key_prop) == entity_id
            ):
                return node
        return None

    def _entity_dict(self, node: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": self._node_key(node),
            "kind": node["kind"],
            "name": node.get("name"),
            "file_path": node.get("file_path") or node.get("path"),
            "line_start": node.get("line_start"),
            "line_end": node.get("line_end"),
        }

    def run(self, query: str, **parameters: Any) -> FakeResult:
        self.calls.append((query, parameters))
        repo_url = parameters["repo_url"]
        entity_id = parameters["entity_id"]

        if "RETURN labels(root)" in query:
            match = re.search(
                r"MATCH \(root:(\w+) \{repo_url: \$repo_url, (\w+): \$entity_id\}\)",
                query,
            )
            assert match is not None, f"Root query missing expected binding: {query}"
            label, key_prop = match.groups()
            root = self._find_root(label, key_prop, repo_url, entity_id)
            if root is None:
                return FakeResult([])
            return FakeResult([self._entity_dict(root)])

        match = re.search(
            r"MATCH p = \(root:(\w+) \{repo_url: \$repo_url, (\w+): \$entity_id\}\)(<)?-\[rels:([A-Z|]+)\*1\.\.(\d+)\]->?\(node\)",
            query,
        )
        assert match is not None, f"Traversal query missing bound root: {query}"
        label, key_prop, incoming_flag, rel_expr, max_depth_str = match.groups()
        incoming = incoming_flag == "<"
        allowed_rels = set(rel_expr.split("|")) & set(parameters["relationship_types"])
        max_depth = int(max_depth_str)
        limit_match = re.search(r"LIMIT \$limit \+ 1", query)
        fetch_limit = parameters["limit"] + 1 if limit_match else parameters["limit"]

        root = self._find_root(label, key_prop, repo_url, entity_id)
        if root is None:
            return FakeResult([])

        nodes_by_repo_key = {
            (n["repo_url"], self._node_key(n)): n for n in self.nodes
        }
        paths: list[dict[str, Any]] = []

        def dfs(current: dict[str, Any], path_nodes: list[dict[str, Any]], path_rels: list[str]) -> None:
            if len(path_rels) >= max_depth:
                return
            cur_key = self._node_key(current)
            for src_repo, src_k, rel_type, dst_k in self.edges:
                if rel_type not in allowed_rels or src_repo != repo_url:
                    continue
                if not incoming and src_k == cur_key:
                    nxt = nodes_by_repo_key.get((repo_url, dst_k))
                elif incoming and dst_k == cur_key:
                    nxt = nodes_by_repo_key.get((repo_url, src_k))
                else:
                    continue
                if nxt is None or nxt in path_nodes:
                    continue
                next_nodes = path_nodes + [nxt]
                next_rels = path_rels + [rel_type]
                paths.append(
                    {
                        "entities": [self._entity_dict(n) for n in next_nodes],
                        "relationships": next_rels,
                        "depth": len(next_rels),
                    }
                )
                dfs(nxt, next_nodes, next_rels)

        dfs(root, [root], [])
        paths.sort(key=lambda r: r["depth"])
        return FakeResult(paths[:fetch_limit])


@pytest.mark.parametrize(
    ("entity_kind", "expected_label", "expected_key", "entity_id"),
    [
        ("function", "Function", "id", "src/a.py::run"),
        ("class", "Class", "id", "src/a.py::Service"),
        ("file", "File", "path", "src/a.py"),
    ],
)
def test_traversal_queries_bind_exact_root_for_all_entity_kinds(
    entity_kind: str, expected_label: str, expected_key: str, entity_id: str
):
    fake_session = FakeSession(
        root={
            "id": entity_id,
            "kind": expected_label,
            "name": entity_id,
            "file_path": "src/a.py",
        },
        outgoing=[],
        incoming=[],
    )

    ImpactService(lambda: fake_session).analyze(
        "https://example.test/repo", entity_kind, entity_id, max_depth=3, limit=25
    )

    assert len(fake_session.calls) == 3
    expected_root_pattern = (
        f"(root:{expected_label} {{repo_url: $repo_url, {expected_key}: $entity_id}})"
    )
    expected_rels = "CALLS|INSTANTIATES|USES|EXTENDS|IMPORTS"

    outgoing_query, outgoing_params = fake_session.calls[1]
    incoming_query, incoming_params = fake_session.calls[2]

    assert f"MATCH p = {expected_root_pattern}-[rels:{expected_rels}*1..3]->(node)" in outgoing_query
    assert f"MATCH p = {expected_root_pattern}<-[rels:{expected_rels}*1..3]-(node)" in incoming_query
    for query, params in ((outgoing_query, outgoing_params), (incoming_query, incoming_params)):
        assert "all(candidate IN nodes(p) WHERE candidate.repo_url = $repo_url)" in query
        assert "LIMIT $limit + 1" in query
        assert params["repo_url"] == "https://example.test/repo"
        assert params["entity_id"] == entity_id
        assert params["limit"] == 25


def test_traversal_excludes_unrelated_functions_and_other_repositories():
    repo_url = "https://example.test/app"
    other_repo = "https://example.test/other"
    nodes = [
        {"kind": "Function", "repo_url": repo_url, "id": "src/entry.py::target", "name": "target", "file_path": "src/entry.py"},
        {"kind": "Function", "repo_url": repo_url, "id": "src/dep.py::helper", "name": "helper", "file_path": "src/dep.py"},
        {"kind": "Function", "repo_url": repo_url, "id": "src/db.py::query", "name": "query", "file_path": "src/db.py"},
        {"kind": "Function", "repo_url": repo_url, "id": "src/api.py::endpoint", "name": "endpoint", "file_path": "src/api.py"},
        {"kind": "Function", "repo_url": repo_url, "id": "src/unrelated.py::other_fn", "name": "other_fn", "file_path": "src/unrelated.py"},
        {"kind": "Function", "repo_url": repo_url, "id": "src/unrelated.py::other_dep", "name": "other_dep", "file_path": "src/unrelated.py"},
        {"kind": "Function", "repo_url": other_repo, "id": "src/entry.py::target", "name": "target", "file_path": "src/entry.py"},
        {"kind": "Function", "repo_url": other_repo, "id": "src/other_repo.py::leak", "name": "leak", "file_path": "src/other_repo.py"},
    ]
    edges = [
        (repo_url, "src/entry.py::target", "CALLS", "src/dep.py::helper"),
        (repo_url, "src/dep.py::helper", "CALLS", "src/db.py::query"),
        (repo_url, "src/api.py::endpoint", "CALLS", "src/entry.py::target"),
        # Unrelated subgraph in the same repository
        (repo_url, "src/unrelated.py::other_fn", "CALLS", "src/unrelated.py::other_dep"),
        # Same root ID in a different repository
        (other_repo, "src/entry.py::target", "CALLS", "src/other_repo.py::leak"),
    ]

    session = FakeGraphSession(nodes=nodes, edges=edges)
    result = ImpactService(lambda: session).analyze(repo_url, "function", "src/entry.py::target")

    assert [e.entity.id for e in result.direct_dependencies] == ["src/dep.py::helper"]
    assert all(e.depth == 1 for e in result.direct_dependencies)
    assert [e.entity.id for e in result.transitive_dependencies] == ["src/db.py::query"]
    assert all(e.depth > 1 for e in result.transitive_dependencies)
    assert [e.entity.id for e in result.affected_dependents] == ["src/api.py::endpoint"]
    assert result.truncated is False

    returned_ids = {
        e.entity.id
        for e in (
            result.direct_dependencies
            + result.transitive_dependencies
            + result.affected_dependents
        )
    }
    assert "src/unrelated.py::other_fn" not in returned_ids
    assert "src/unrelated.py::other_dep" not in returned_ids
    assert "src/other_repo.py::leak" not in returned_ids


def test_traversal_supports_class_and_file_entities_with_incoming_and_outgoing():
    repo_url = "https://example.test/app"
    nodes = [
        {"kind": "Class", "repo_url": repo_url, "id": "src/models.py::User", "name": "User", "file_path": "src/models.py"},
        {"kind": "Class", "repo_url": repo_url, "id": "src/models.py::Base", "name": "Base", "file_path": "src/models.py"},
        {"kind": "Function", "repo_url": repo_url, "id": "src/service.py::create_user", "name": "create_user", "file_path": "src/service.py"},
        {"kind": "File", "repo_url": repo_url, "path": "src/service.py", "name": "service.py"},
        {"kind": "File", "repo_url": repo_url, "path": "src/models.py", "name": "models.py"},
        {"kind": "File", "repo_url": repo_url, "path": "src/routes.py", "name": "routes.py"},
    ]
    edges = [
        (repo_url, "src/models.py::User", "EXTENDS", "src/models.py::Base"),
        (repo_url, "src/service.py::create_user", "INSTANTIATES", "src/models.py::User"),
        (repo_url, "src/routes.py", "IMPORTS", "src/service.py"),
        (repo_url, "src/service.py", "IMPORTS", "src/models.py"),
    ]

    class_session = FakeGraphSession(nodes=nodes, edges=edges)
    class_result = ImpactService(lambda: class_session).analyze(
        repo_url, "class", "src/models.py::User"
    )
    assert [e.entity.id for e in class_result.direct_dependencies] == ["src/models.py::Base"]
    assert [e.entity.id for e in class_result.affected_dependents] == ["src/service.py::create_user"]

    file_session = FakeGraphSession(nodes=nodes, edges=edges)
    file_result = ImpactService(lambda: file_session).analyze(
        repo_url, "file", "src/service.py"
    )
    assert file_result.root.id == "src/service.py"
    assert [e.entity.id for e in file_result.direct_dependencies] == ["src/models.py"]
    assert [e.entity.id for e in file_result.affected_dependents] == ["src/routes.py"]


def test_truncated_flag_only_true_when_results_exceed_limit():
    dep1 = "src/b.py::one"
    dep2 = "src/c.py::two"
    dep3 = "src/d.py::three"

    exact_session = FakeSession(
        root={"id": ROOT_ID, "kind": "Function", "name": "run", "file_path": "src/entry.py"},
        outgoing=[
            make_record([ROOT_ID, dep1], ["CALLS"], 1),
            make_record([ROOT_ID, dep2], ["CALLS"], 1),
        ],
        incoming=[],
    )
    exact_result = ImpactService(lambda: exact_session).analyze(
        "https://example.test/repo", "function", ROOT_ID, limit=2
    )
    assert exact_result.truncated is False
    assert [e.entity.id for e in exact_result.direct_dependencies] == [dep1, dep2]

    overflow_session = FakeSession(
        root={"id": ROOT_ID, "kind": "Function", "name": "run", "file_path": "src/entry.py"},
        outgoing=[
            make_record([ROOT_ID, dep1], ["CALLS"], 1),
            make_record([ROOT_ID, dep2], ["CALLS"], 1),
            make_record([ROOT_ID, dep3], ["CALLS"], 1),
        ],
        incoming=[],
    )
    overflow_result = ImpactService(lambda: overflow_session).analyze(
        "https://example.test/repo", "function", ROOT_ID, limit=2
    )
    assert overflow_result.truncated is True
    assert len(overflow_result.direct_dependencies) == 2


def test_direct_caller_entity_path_order():
    repo_url = "https://example.test/app"
    target = "backend/services/bias_engine.py::analyze_bias"
    caller = "backend/routers/analyze.py::analyze_article"
    nodes = [
        {"kind": "Function", "repo_url": repo_url, "id": target, "name": "analyze_bias", "file_path": "backend/services/bias_engine.py"},
        {"kind": "Function", "repo_url": repo_url, "id": caller, "name": "analyze_article", "file_path": "backend/routers/analyze.py"},
    ]
    edges = [
        (repo_url, caller, "CALLS", target),
    ]

    session = FakeGraphSession(nodes=nodes, edges=edges)
    result = ImpactService(lambda: session).analyze(repo_url, "function", target)

    assert len(result.affected_dependents) == 1
    entry = result.affected_dependents[0]
    assert entry.entity.id == caller
    assert entry.entity_path == [caller, target]
    assert entry.relationship_path == ["CALLS"]
    assert entry.depth == 1


def test_multi_hop_caller_reverses_entity_and_relationship_paths():
    repo_url = "https://example.test/app"
    target = "src/core.py::target"
    middle = "src/service.py::middle"
    upstream = "src/router.py::upstream"
    nodes = [
        {"kind": "Function", "repo_url": repo_url, "id": target, "name": "target", "file_path": "src/core.py"},
        {"kind": "Function", "repo_url": repo_url, "id": middle, "name": "middle", "file_path": "src/service.py"},
        {"kind": "Function", "repo_url": repo_url, "id": upstream, "name": "upstream", "file_path": "src/router.py"},
    ]
    edges = [
        (repo_url, upstream, "USES", middle),
        (repo_url, middle, "CALLS", target),
    ]

    session = FakeGraphSession(nodes=nodes, edges=edges)
    result = ImpactService(lambda: session).analyze(repo_url, "function", target)

    by_id = {entry.entity.id: entry for entry in result.affected_dependents}
    assert set(by_id) == {middle, upstream}
    assert by_id[middle].entity_path == [middle, target]
    assert by_id[middle].relationship_path == ["CALLS"]
    assert by_id[middle].depth == 1

    assert by_id[upstream].entity_path == [upstream, middle, target]
    assert by_id[upstream].relationship_path == ["USES", "CALLS"]
    assert by_id[upstream].depth == 2


def test_outgoing_dependency_path_and_relationships_unchanged():
    repo_url = "https://example.test/app"
    target = "src/core.py::target"
    dependency = "src/helper.py::dependency"
    leaf = "src/db.py::leaf"
    nodes = [
        {"kind": "Function", "repo_url": repo_url, "id": target, "name": "target", "file_path": "src/core.py"},
        {"kind": "Function", "repo_url": repo_url, "id": dependency, "name": "dependency", "file_path": "src/helper.py"},
        {"kind": "Function", "repo_url": repo_url, "id": leaf, "name": "leaf", "file_path": "src/db.py"},
    ]
    edges = [
        (repo_url, target, "CALLS", dependency),
        (repo_url, dependency, "USES", leaf),
    ]

    session = FakeGraphSession(nodes=nodes, edges=edges)
    result = ImpactService(lambda: session).analyze(repo_url, "function", target)

    assert len(result.direct_dependencies) == 1
    direct = result.direct_dependencies[0]
    assert direct.entity.id == dependency
    assert direct.entity_path == [target, dependency]
    assert direct.relationship_path == ["CALLS"]
    assert direct.depth == 1

    assert len(result.transitive_dependencies) == 1
    transitive = result.transitive_dependencies[0]
    assert transitive.entity.id == leaf
    assert transitive.entity_path == [target, dependency, leaf]
    assert transitive.relationship_path == ["CALLS", "USES"]
    assert transitive.depth == 2


def test_caller_classification_and_truncation_unchanged():
    repo_url = "https://example.test/app"
    target = "src/core.py::target"
    direct_caller = "src/service.py::direct_caller"
    transitive_caller = "src/router.py::transitive_caller"
    nodes = [
        {"kind": "Function", "repo_url": repo_url, "id": target, "name": "target", "file_path": "src/core.py"},
        {"kind": "Function", "repo_url": repo_url, "id": direct_caller, "name": "direct_caller", "file_path": "src/service.py"},
        {"kind": "Function", "repo_url": repo_url, "id": transitive_caller, "name": "transitive_caller", "file_path": "src/router.py"},
    ]
    edges = [
        (repo_url, direct_caller, "CALLS", target),
        (repo_url, transitive_caller, "USES", direct_caller),
    ]

    full_session = FakeGraphSession(nodes=nodes, edges=edges)
    full_result = ImpactService(lambda: full_session).analyze(
        repo_url, "function", target, limit=2
    )
    assert full_result.truncated is False
    assert [e.entity.id for e in full_result.affected_dependents] == [
        direct_caller,
        transitive_caller,
    ]
    assert full_result.affected_dependents[0].depth == 1
    assert full_result.affected_dependents[1].depth == 2

    incoming_records = [
        make_record([target, direct_caller], ["CALLS"], 1),
        make_record([target, direct_caller, transitive_caller], ["CALLS", "USES"], 2),
    ]
    direct_entries, transitive_entries, _ = ImpactService._entries_from_records(
        incoming_records, target, incoming=True
    )
    assert [e.entity.id for e in direct_entries] == [direct_caller]
    assert [e.entity.id for e in transitive_entries] == [transitive_caller]

    truncated_session = FakeGraphSession(nodes=nodes, edges=edges)
    truncated_result = ImpactService(lambda: truncated_session).analyze(
        repo_url, "function", target, limit=1
    )
    assert truncated_result.truncated is True
    assert [e.entity.id for e in truncated_result.affected_dependents] == [direct_caller]
