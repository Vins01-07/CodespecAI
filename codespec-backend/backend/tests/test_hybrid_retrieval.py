from contextlib import contextmanager

from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.repository_identity import repository_id
from app.core.vectors.store import VectorHit


class FakeEmbedding:
    def embed_texts(self, texts):
        return [[1.0, 0.0] for _ in texts]


class FakeVectorStore:
    def __init__(self):
        self.search_args = None
        self.entity_args = None
        self.semantic = [
            VectorHit(
                "chunk-semantic",
                0.91,
                {
                    "repository_id": "repo",
                    "file_path": "src/a.py",
                    "entity_id": "src/a.py::start",
                    "entity_name": "start",
                    "entity_type": "function",
                    "language": "python",
                    "start_line": 1,
                    "end_line": 3,
                    "text": "def start(): pass",
                },
            )
        ]
        self.related = [
            VectorHit(
                "chunk-graph",
                0,
                {
                    "repository_id": "repo",
                    "file_path": "src/b.py",
                    "entity_id": "src/b.py::called",
                    "entity_name": "called",
                    "entity_type": "function",
                    "language": "python",
                    "start_line": 5,
                    "end_line": 7,
                    "text": "def called(): pass",
                },
            )
        ]

    def search(self, repository_key, vector, top_k, score_threshold):
        self.search_args = (repository_key, vector, top_k)
        return self.semantic

    def get_chunks_for_entities(self, repository_key, entity_ids, limit):
        self.entity_args = (repository_key, entity_ids)
        return self.related


class FakeSession:
    def __init__(self):
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query, **kwargs):
        self.queries.append((query, kwargs))
        if kwargs["source_ids"] == ["src/a.py::start"]:
            return [
                {
                    "source_id": "src/a.py::start",
                    "entity_id": "src/b.py::called",
                    "entity_kind": "Function",
                    "entity_name": "called",
                    "file_path": "src/b.py",
                    "line_start": 5,
                    "line_end": 7,
                    "rel_type": "CALLS",
                    "direction": "outgoing",
                }
            ]
        return []


class ComponentScopeSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.functions = [
            {
                "id": "src/pages/Menu.jsx::Menu",
                "name": "Menu",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 10,
                "parent_function": None,
            },
            {
                "id": "src/pages/Menu.jsx::Menu::handleClose",
                "name": "handleClose",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 42,
                "parent_function": "Menu",
            },
            {
                "id": "src/pages/Menu.jsx::Menu::navigateTo",
                "name": "navigateTo",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 73,
                "parent_function": "Menu",
            },
            {
                "id": "src/pages/Menu.jsx::Menu::<anonymous@161:22>",
                "name": "<anonymous@161:22>",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 161,
                "parent_function": "Menu",
            },
            {
                "id": "src/pages/Menu.jsx::Menu::legacyHandler",
                "name": "legacyHandler",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 180,
                "parent_function": None,
            },
            {
                "id": "src/pages/Menu.jsx::OtherWidget",
                "name": "OtherWidget",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 200,
                "parent_function": None,
            },
            {
                "id": "src/pages/Menu.jsx::OtherWidget::otherHandler",
                "name": "otherHandler",
                "file_path": "src/pages/Menu.jsx",
                "line_start": 220,
                "parent_function": "OtherWidget",
            },
            {
                "id": "src/pages/Other.jsx::Menu::otherFileHandler",
                "name": "otherFileHandler",
                "file_path": "src/pages/Other.jsx",
                "line_start": 20,
                "parent_function": "Menu",
            },
        ]

    def run(self, query, **kwargs):
        self.queries.append((query, kwargs))
        if "entity_names" in kwargs:
            names = set(kwargs["entity_names"])
            return [
                {"entity_id": fn["id"]}
                for fn in self.functions
                if fn["name"] in names
            ][: kwargs["limit"]]
        if "component_id" in kwargs:
            component = next(
                fn for fn in self.functions if fn["id"] == kwargs["component_id"]
            )
            members = [
                fn
                for fn in self.functions
                if fn["file_path"] == component["file_path"]
                and (
                    fn["id"] == component["id"]
                    or fn.get("parent_function") == component["name"]
                    or (
                        fn.get("parent_function") is None
                        and fn["id"].startswith(component["id"] + "::")
                    )
                )
            ]
            members.sort(key=lambda fn: (fn["line_start"], fn["id"]))
            return [{"entity_id": fn["id"]} for fn in members]
        if "component_name" in kwargs:
            name = kwargs["component_name"]
            return [
                {
                    "component_id": fn["id"],
                    "component_name": fn["name"],
                    "file_path": fn["file_path"],
                }
                for fn in self.functions
                if fn["name"] == name
                and fn["id"] == f'{fn["file_path"]}::{fn["name"]}'
            ][: kwargs.get("limit", 2)]
        if "source_ids" in kwargs:
            return []
        return []


def test_hybrid_fusion_keeps_semantic_and_graph_evidence_separate():
    vector_store = FakeVectorStore()
    session = FakeSession()
    graph = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(FakeEmbedding(), vector_store, graph)

    result = service.search("repo-url", "find call", top_k=4, graph_depth=1)

    assert vector_store.search_args[0] == repository_id("repo-url")
    assert vector_store.entity_args[0] == repository_id("repo-url")
    assert {item.chunk_id for item in result.items} == {"chunk-semantic", "chunk-graph"}
    graph_item = next(item for item in result.items if item.chunk_id == "chunk-graph")
    assert graph_item.graph_paths[0].relationships == ["CALLS"]
    assert graph_item.semantic_score is None
    assert graph_item.fusion_score > 0
    assert result.graph_evidence[0].path.directions == ["outgoing"]
    assert all(call[1]["repo_url"] == "repo-url" for call in session.queries)


def test_graph_retriever_expands_in_bounded_repository_scoped_levels():
    session = FakeSession()
    evidence = Neo4jGraphRetriever(lambda: session).expand(
        "repo-url", ["src/a.py::start"], depth=1, limit=10
    )

    assert [item.entity_id for item in evidence] == ["src/b.py::called"]
    assert session.queries[0][1]["relationship_types"]
    assert "neighbor.repo_url = $repo_url" in session.queries[0][0]
    assert "LIMIT $limit" in session.queries[0][0]


def test_component_function_lookup_includes_named_anonymous_and_legacy_callbacks_only():
    repo_url = "https://example.com/org/frontend.git"
    session = ComponentScopeSession()

    entity_ids = Neo4jGraphRetriever(lambda: session).find_component_function_ids(
        repo_url, "Menu"
    )

    assert entity_ids == [
        "src/pages/Menu.jsx::Menu",
        "src/pages/Menu.jsx::Menu::handleClose",
        "src/pages/Menu.jsx::Menu::navigateTo",
        "src/pages/Menu.jsx::Menu::<anonymous@161:22>",
        "src/pages/Menu.jsx::Menu::legacyHandler",
    ]
    resolve_query = session.queries[0][0]
    assert "name: $component_name" in resolve_query
    assert "component.id = component.file_path + '::' + component.name" in resolve_query
    member_query = next(query for query, kwargs in session.queries if "component_id" in kwargs)
    assert "repo_url: $repo_url" in member_query
    assert "file_path: $file_path" in member_query
    assert "member.parent_function = $component_name" in member_query
    assert "member.id STARTS WITH ($component_id + '::')" in member_query


def test_component_execution_flow_seeds_only_resolved_component_functions():
    repo_url = "https://example.com/org/frontend.git"
    session = ComponentScopeSession()
    graph = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(FakeEmbedding(), FakeVectorStore(), graph)

    service.search(
        repo_url,
        "Trace the complete execution flow of Menu",
        top_k=4,
        graph_depth=1,
    )

    expand_query, expand_call = next(
        (query, kwargs) for query, kwargs in session.queries if "source_ids" in kwargs
    )
    assert expand_call["source_ids"] == [
        "src/pages/Menu.jsx::Menu",
        "src/pages/Menu.jsx::Menu::<anonymous@161:22>",
        "src/pages/Menu.jsx::Menu::handleClose",
        "src/pages/Menu.jsx::Menu::legacyHandler",
        "src/pages/Menu.jsx::Menu::navigateTo",
    ]
    assert expand_call["relationship_types"] == ["CALLS"]
    assert "AND startNode(rel) = source" in expand_query


def test_function_specific_execution_flow_does_not_use_component_scope():
    repo_url = "https://example.com/org/frontend.git"
    session = ComponentScopeSession()
    graph = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(FakeEmbedding(), FakeVectorStore(), graph)

    service.search(
        repo_url,
        "Trace the complete execution flow of navigateTo",
        top_k=4,
        graph_depth=1,
    )

    assert not any("component_name" in kwargs for _, kwargs in session.queries)
    expand_call = next(
        kwargs for _, kwargs in session.queries if "source_ids" in kwargs
    )
    assert expand_call["source_ids"] == ["src/pages/Menu.jsx::Menu::navigateTo"]


def test_semantic_only_evidence_works_without_graph_neighbors():
    class EmptyGraph:
        def expand(self, *args, **kwargs):
            return []

    result = HybridRetrievalService(
        FakeEmbedding(), FakeVectorStore(), EmptyGraph()
    ).search("repo-url", "meaning", top_k=1, graph_depth=0, max_context_chars=100)

    assert len(result.items) == 1
    assert result.items[0].semantic_rank == 1
    assert result.items[0].graph_paths == []


def test_execution_flow_graph_seeds_are_sorted_independent_of_vector_rank():
    repo_url = "https://example.com/org/frontend.git"
    repo_id = repository_id(repo_url)
    hits = [
        VectorHit(
            "chunk-z",
            0.9,
            {
                "repository_id": repo_id,
                "file_path": "src/z.js",
                "entity_id": "src/z.js::zHandler",
                "entity_name": "zHandler",
                "entity_type": "function",
                "language": "javascript",
                "start_line": 1,
                "end_line": 2,
                "text": "function zHandler() {}",
            },
        ),
        VectorHit(
            "chunk-a",
            0.8,
            {
                "repository_id": repo_id,
                "file_path": "src/a.js",
                "entity_id": "src/a.js::aHandler",
                "entity_name": "aHandler",
                "entity_type": "function",
                "language": "javascript",
                "start_line": 1,
                "end_line": 2,
                "text": "function aHandler() {}",
            },
        ),
    ]

    class _VectorStore:
        def __init__(self, ranked_hits):
            self.ranked_hits = ranked_hits

        def search(self, repo_key, vector, top_k, score_threshold):
            return self.ranked_hits[:top_k]

        def get_chunks_for_entities(self, repo_key, entity_ids, limit):
            return []

    class _Graph:
        def __init__(self):
            self.seeds = None

        def find_entities_by_name(self, *args, **kwargs):
            return []

        def expand(self, repo_url, seed_entity_ids, **kwargs):
            self.seeds = seed_entity_ids
            return []

    observed = []
    for ranked_hits in (hits, list(reversed(hits))):
        graph = _Graph()
        service = HybridRetrievalService(
            FakeEmbedding(), _VectorStore(ranked_hits), graph
        )
        service.search(
            repo_url,
            "Trace the execution flow of the frontend handlers",
            top_k=2,
            graph_depth=1,
        )
        observed.append(graph.seeds)

    expected = ["src/a.js::aHandler", "src/z.js::zHandler"]
    assert observed == [expected, expected]