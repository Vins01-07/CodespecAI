"""Regression tests for production-only execution-flow retrieval, downstream CALLS, and storage separation."""

from __future__ import annotations

from app.core.llm.prompts import (
    CODESPEC_SYSTEM_PROMPT,
    EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT,
)
from app.core.repository_identity import repository_id
from app.core.retrieval.context import (
    build_rag_context_with_evidence,
    format_execution_flow_report,
)
from app.core.retrieval.filtering import (
    filter_graph_evidence,
    is_non_production_path,
    should_filter_non_production,
)
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import GraphEvidence, RetrievalGraphPath


REPO_URL = "https://github.com/Vins01-07/CodespecAI"


def _hit(file_path: str, name: str, text: str = "", score: float = 0.85) -> VectorHit:
    return VectorHit(
        point_id=f"{file_path}::{name}",
        score=score,
        payload={
            "repository_id": repository_id(REPO_URL),
            "file_path": file_path,
            "entity_id": f"{file_path}::{name}",
            "entity_name": name,
            "entity_type": "function",
            "language": "python",
            "start_line": 1,
            "end_line": 15,
            "text": text or f"def {name}(): pass",
        },
    )


def _edge(
    source_id: str,
    entity_id: str,
    rel_type: str = "CALLS",
    direction: str = "outgoing",
) -> dict:
    return {
        "source_id": source_id,
        "entity_id": entity_id,
        "entity_kind": "Function",
        "entity_name": entity_id.rsplit("::", 1)[-1],
        "file_path": entity_id.split("::", 1)[0],
        "line_start": 1,
        "line_end": 10,
        "rel_type": rel_type,
        "direction": direction,
    }


class _FakeEmbedding:
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class _FakeVectorStore:
    def __init__(self, hits: list[VectorHit]) -> None:
        self._hits = hits

    def search(self, repo_key: str, vector, top_k: int, score_threshold: float):
        return self._hits[:top_k]

    def get_chunks_for_entity_names(self, repo_key: str, entity_names: list[str], limit: int = 100):
        wanted = set(entity_names)
        return [h for h in self._hits if h.payload.get("entity_name") in wanted][:limit]

    def get_chunks_for_entities(self, repo_key: str, entity_ids: list[str], limit: int = 500):
        wanted = set(entity_ids)
        return [h for h in self._hits if h.payload.get("entity_id") in wanted][:limit]


class _FakeSession:
    def __init__(self, entities: list[str], edges: list[dict]) -> None:
        self._entities = entities
        self._edges = edges
        self.queries: list[tuple[str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query: str, **kwargs):
        self.queries.append((query, kwargs))
        if "entity_names" in kwargs:
            wanted = set(kwargs["entity_names"])
            return [
                {"entity_id": eid}
                for eid in self._entities
                if eid.rsplit("::", 1)[-1] in wanted
            ][: kwargs["limit"]]
        source_ids = set(kwargs["source_ids"])
        rel_types = set(kwargs["relationship_types"])
        matched = [
            e
            for e in self._edges
            if e["source_id"] in source_ids and e["rel_type"] in rel_types
        ]
        if "startNode(rel) = source" in query and "AND startNode(rel) = source" in query:
            matched = [e for e in matched if e["direction"] == "outgoing"]
        elif "AND endNode(rel) = source" in query:
            matched = [e for e in matched if e["direction"] == "incoming"]
        return matched[: kwargs["limit"]]


def test_non_production_path_detection():
    assert is_non_production_path("tests/test_repos.py::test_ingest") is True
    assert is_non_production_path("backend/tests/conftest.py") is True
    assert is_non_production_path("fixtures/sample_repo/main.py") is True
    assert is_non_production_path("examples/quickstart.py") is True
    assert is_non_production_path("README.md") is True
    assert is_non_production_path("docs/architecture.rst") is True
    assert is_non_production_path("app/api/routes/repos.py::ingest_repo") is False
    assert is_non_production_path("app/core/vectors/store.py::upsert_chunks") is False
    assert is_non_production_path("app/core/embeddings/service.py::embed_texts") is False


def test_should_filter_non_production_only_for_execution_flow_unless_requested():
    assert should_filter_non_production("Trace the execution flow of ingest_repo") is True
    assert should_filter_non_production("How does ingest_repo call upsert_chunks?") is True
    assert should_filter_non_production("Trace ingest_repo including tests") is False
    assert should_filter_non_production("Explain the execution flow from the README") is False
    assert should_filter_non_production("What does the README say?") is False


def test_execution_flow_excludes_tests_and_docs_and_keeps_api_entrypoint():
    api_id = "app/api/routes/repos.py::ingest_repo"
    task_id = "app/tasks/indexing.py::index_repository"
    embed_id = "app/core/embeddings/service.py::embed_texts"
    qdrant_id = "app/core/vectors/store.py::upsert_chunks"
    test_id = "tests/test_ingestion.py::test_ingest_repo"

    hits = [
        _hit("README.md", "overview", "README describes ingestion calling magic_fn()", score=0.99),
        _hit("tests/test_ingestion.py", "test_ingest_repo", "def test_ingest_repo(): pass", score=0.97),
        _hit("app/api/routes/repos.py", "ingest_repo", "def ingest_repo(): return index_repository()", score=0.92),
        _hit("app/tasks/indexing.py", "index_repository", "def index_repository(): embed_texts(); upsert_chunks()", score=0.88),
        _hit("app/core/embeddings/service.py", "embed_texts", "def embed_texts(texts): pass", score=0.82),
        _hit("app/core/vectors/store.py", "upsert_chunks", "def upsert_chunks(chunks): pass", score=0.80),
    ]
    entities = [api_id, task_id, embed_id, qdrant_id, test_id]
    edges = [
        _edge(test_id, api_id, "CALLS", "outgoing"),
        _edge(api_id, test_id, "CALLS", "incoming"),
        _edge(api_id, task_id, "CALLS", "outgoing"),
        _edge(task_id, embed_id, "CALLS", "outgoing"),
        _edge(task_id, qdrant_id, "CALLS", "outgoing"),
    ]
    session = _FakeSession(entities, edges)
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore(hits),
        Neo4jGraphRetriever(lambda: session),
    )

    result = service.search(
        REPO_URL,
        "Trace the execution flow of ingest_repo through embeddings and Qdrant storage",
        top_k=6,
        graph_depth=2,
    )

    item_files = {item.file_path for item in result.items}
    assert "README.md" not in item_files
    assert "tests/test_ingestion.py" not in item_files
    assert "app/api/routes/repos.py" in item_files
    assert "app/tasks/indexing.py" in item_files
    assert "app/core/embeddings/service.py" in item_files
    assert "app/core/vectors/store.py" in item_files

    paths = [ev.path.entity_ids for ev in result.graph_evidence]
    assert [api_id, task_id] in paths
    assert [api_id, task_id, embed_id] in paths
    assert [api_id, task_id, qdrant_id] in paths
    assert all("tests/" not in eid and "README" not in eid for path in paths for eid in path)

    # Downstream outgoing expansion must pass direction clause so incoming edges do not pollute visited/limit
    expand_queries = [q for q, kw in session.queries if "source_ids" in kw]
    assert expand_queries
    assert all("AND startNode(rel) = source" in q for q in expand_queries)

    report = format_execution_flow_report(
        "Trace the execution flow of ingest_repo through embeddings and Qdrant storage",
        result.graph_evidence,
    )
    assert "- Hop 1: 1" in report
    assert "- Hop 2: 2" in report
    assert "- Total: 3" in report


def test_filter_graph_evidence_excludes_non_calls_even_when_no_calls_exist():
    non_calls = [
        GraphEvidence(
            entity_id="app/core/vectors/store.py",
            entity_kind="File",
            entity_name="store.py",
            file_path="app/core/vectors/store.py",
            rank=1,
            path=RetrievalGraphPath(
                entity_ids=["app/api/routes/repos.py", "app/core/vectors/store.py"],
                relationships=["IMPORTS"],
                directions=["outgoing"],
                depth=1,
            ),
        ),
        GraphEvidence(
            entity_id="app/core/vectors/store.py::QdrantVectorStore",
            entity_kind="Class",
            entity_name="QdrantVectorStore",
            file_path="app/core/vectors/store.py",
            rank=2,
            path=RetrievalGraphPath(
                entity_ids=["app/tasks/indexing.py::index_repository", "app/core/vectors/store.py::QdrantVectorStore"],
                relationships=["USES"],
                directions=["outgoing"],
                depth=1,
            ),
        ),
    ]

    filtered = filter_graph_evidence(non_calls, "Trace the execution flow of index_repository")
    assert filtered == []


def test_downstream_outgoing_calls_not_blocked_by_incoming_edges():
    entry = "app/api/routes/repos.py::ingest_repo"
    mid = "app/tasks/indexing.py::index_repository"
    leaf = "app/core/vectors/store.py::upsert_chunks"
    other_caller = "tests/test_indexing.py::test_index"

    edges = [
        _edge(entry, other_caller, "CALLS", "incoming"),
        _edge(entry, mid, "CALLS", "outgoing"),
        _edge(mid, entry, "CALLS", "incoming"),
        _edge(mid, leaf, "CALLS", "outgoing"),
    ]
    session = _FakeSession([entry, mid, leaf, other_caller], edges)
    retriever = Neo4jGraphRetriever(lambda: session)

    evidence = retriever.expand(
        REPO_URL,
        [entry],
        depth=2,
        limit=20,
        relationship_types=("CALLS",),
        direction="outgoing",
    )

    assert [ev.path.entity_ids for ev in evidence] == [
        [entry, mid],
        [entry, mid, leaf],
    ]
    assert [ev.path.depth for ev in evidence] == [1, 2]


def test_prompts_and_context_separate_vector_storage_from_neo4j():
    for prompt in (CODESPEC_SYSTEM_PROMPT, EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT):
        assert "Qdrant" in prompt
        assert "Neo4j" in prompt
        assert "separate" in prompt.lower()
        assert "README" in prompt
        assert "test files" in prompt.lower()
        assert "not present in the retrieved evidence" in prompt.lower() or "not retrieved" in prompt.lower()

    api_hit = _hit("app/api/routes/repos.py", "ingest_repo", "def ingest_repo(): pass")
    ev = GraphEvidence(
        entity_id="app/tasks/indexing.py::index_repository",
        entity_kind="Function",
        entity_name="index_repository",
        file_path="app/tasks/indexing.py",
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=["app/api/routes/repos.py::ingest_repo", "app/tasks/indexing.py::index_repository"],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )
    from app.models.retrieval import ContextItem, HybridRetrievalResponse

    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q1",
        items=[
            ContextItem(
                chunk_id=api_hit.point_id,
                repository_id=repository_id(REPO_URL),
                file_path=api_hit.payload["file_path"],
                entity_id=api_hit.payload["entity_id"],
                entity_name=api_hit.payload["entity_name"],
                entity_type="function",
                language="python",
                start_line=1,
                end_line=15,
                text=api_hit.payload["text"],
                fusion_score=0.5,
                fusion_rank=1,
            )
        ],
        graph_evidence=[ev],
        truncated=False,
    )

    built = build_rag_context_with_evidence(
        retrieval,
        "Trace the execution flow of ingest_repo",
        max_chars=10000,
    )
    assert "vector-store chunk evidence; separate from Neo4j graph relationships" in built.text
    assert "Retrieved Neo4j relationships" in built.text


def test_symbol_table_resolves_celery_delay_and_self_attr_method_calls(tmp_path):
    from app.core.graph.builder import RepoSymbolTable
    from app.core.parser.python_parser import PythonParser

    files = {
        "app/api/repos.py": (
            "from app.workers.tasks import index_repository_task\n\n"
            "def index_repository(repo_dir: str, repo_url: str):\n"
            "    return index_repository_task.delay(repo_dir, repo_url)\n"
        ),
        "app/workers/tasks.py": (
            "from app.core.vectors.indexer import SemanticIndexer\n\n"
            "def _run_pipeline(repo_dir: str, repo_url: str):\n"
            "    return index_repository_task.delay(repo_dir, repo_url)\n\n"
            "def index_repository_task(repo_dir: str, repo_url: str):\n"
            "    indexer = SemanticIndexer(None, None)\n"
            "    return indexer.index_file(repo_url)\n"
        ),
        "app/core/embeddings/service.py": (
            "class EmbeddingProvider:\n"
            "    def embed_texts(self, texts: list[str]) -> list[list[float]]:\n"
            "        return []\n"
        ),
        "app/core/vectors/store.py": (
            "class QdrantVectorStore:\n"
            "    def upsert(self, chunks, vectors):\n"
            "        return None\n"
        ),
        "app/core/vectors/indexer.py": (
            "from app.core.embeddings.service import EmbeddingProvider\n"
            "from app.core.vectors.store import QdrantVectorStore\n\n"
            "class SemanticIndexer:\n"
            "    def __init__(self, embedding_provider: EmbeddingProvider, vector_store: QdrantVectorStore):\n"
            "        self.embedding_provider = embedding_provider\n"
            "        self.vector_store = vector_store\n\n"
            "    def index_file(self, repo_url: str):\n"
            "        vectors = self.embedding_provider.embed_texts(['x'])\n"
            "        self.vector_store.upsert([], vectors)\n"
        ),
    }
    parser = PythonParser()
    summaries = []
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        summaries.append(parser.parse(path, base_dir=tmp_path))

    table = RepoSymbolTable(summaries)

    api_fn = table.top_level_funcs_by_file["app/api/repos.py"]["index_repository"]
    resolved_api = table.resolve_function(api_fn, "index_repository_task.delay")
    assert resolved_api is not None
    assert resolved_api.id == "app/workers/tasks.py::index_repository_task"

    pipe_fn = table.top_level_funcs_by_file["app/workers/tasks.py"]["_run_pipeline"]
    resolved_pipe = table.resolve_function(pipe_fn, "index_repository_task.delay")
    assert resolved_pipe is not None
    assert resolved_pipe.id == "app/workers/tasks.py::index_repository_task"

    index_file_fn = table.methods_by_class[("app/core/vectors/indexer.py", "SemanticIndexer")]["index_file"]
    resolved_embed = table.resolve_function(index_file_fn, "self.embedding_provider.embed_texts")
    resolved_upsert = table.resolve_function(index_file_fn, "self.vector_store.upsert")
    assert resolved_embed is not None
    assert resolved_embed.id == "app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
    assert resolved_upsert is not None
    assert resolved_upsert.id == "app/core/vectors/store.py::QdrantVectorStore::upsert"


def test_runtime_backend_configures_qdrant_not_neo4j_vector_store():
    from app.config import settings
    from app.core.vectors.store import QdrantVectorStore

    assert settings.QDRANT_COLLECTION
    assert settings.QDRANT_URL
    assert settings.EMBEDDING_PROVIDER in {"dual", "tei", "local"}
    assert QdrantVectorStore.__module__ == "app.core.vectors.store"


class _RecordingVectorStore(_FakeVectorStore):
    def __init__(self, hits: list[VectorHit]) -> None:
        super().__init__(hits)
        self.last_search_top_k: int | None = None

    def search(self, repo_key: str, vector, top_k: int, score_threshold: float):
        self.last_search_top_k = top_k
        return super().search(repo_key, vector, top_k, score_threshold)


def test_execution_flow_overfetches_past_leading_docs_and_caps_at_top_k():
    doc_hits = [
        _hit(f"docs/guide_{i}.md", f"section_{i}", f"Doc section {i}", score=0.99 - i * 0.01)
        for i in range(6)
    ]
    prod_hits = [
        _hit("app/workers/tasks.py", "_run_pipeline", "def _run_pipeline(): pass", score=0.80),
        _hit("app/workers/tasks.py", "index_repository_task", "def index_repository_task(): pass", score=0.79),
        _hit("app/core/vectors/indexer.py", "index_file", "def index_file(): pass", score=0.78),
        _hit("app/core/graph/builder.py", "ingest_full_repo", "def ingest_full_repo(): pass", score=0.77),
        _hit("app/core/indexing/service.py", "_index_repository_locked", "def _index_repository_locked(): pass", score=0.76),
        _hit("app/api/routes/repos.py", "index_repository", "def index_repository(): pass", score=0.75),
        _hit("app/core/vectors/store.py", "upsert", "def upsert(): pass", score=0.74),
        _hit("app/core/embeddings/service.py", "embed_texts", "def embed_texts(): pass", score=0.73),
    ]
    store = _RecordingVectorStore([*doc_hits, *prod_hits])
    edges = [
        _edge("app/api/routes/repos.py::index_repository", "app/workers/tasks.py::index_repository_task", "CALLS", "outgoing"),
    ]
    session = _FakeSession(
        ["app/api/routes/repos.py::index_repository", "app/workers/tasks.py::index_repository_task"],
        edges,
    )
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    res = service.search(
        REPO_URL,
        "Trace the execution flow of repository ingestion and indexing",
        top_k=6,
        graph_depth=2,
    )

    assert store.last_search_top_k == 50  # min(max(6 * 8, 50), 200)
    assert len(res.items) == 6
    assert all(not is_non_production_path(item.file_path) for item in res.items)
    # Original Qdrant ranks (7..12) are preserved after filtering out the 6 leading doc hits
    assert sorted(item.semantic_rank for item in res.items if item.semantic_rank is not None) == [
        7,
        8,
        9,
        10,
        11,
        12,
    ]


def test_non_execution_flow_query_does_not_overfetch_semantic_candidates():
    doc_hits = [
        _hit("README.md", "intro", "Project overview", score=0.99),
        _hit("docs/setup.md", "setup", "Setup instructions", score=0.95),
    ]
    prod_hits = [
        _hit("app/main.py", "create_app", "def create_app(): pass", score=0.80),
    ]
    store = _RecordingVectorStore([*doc_hits, *prod_hits])
    session = _FakeSession([], [])
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    res = service.search(REPO_URL, "What does the README explain?", top_k=2, graph_depth=1)

    assert store.last_search_top_k == 2
    assert [item.file_path for item in res.items] == ["README.md", "docs/setup.md"]
