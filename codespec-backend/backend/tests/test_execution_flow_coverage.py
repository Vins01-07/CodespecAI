"""Regression tests for execution-flow CALLS coverage and disconnected GraphBuilder labeling."""

from __future__ import annotations

from app.core.repository_identity import repository_id
from app.core.retrieval.context import (
    format_execution_flow_report,
    format_verified_execution_flow_explanation,
)
from app.core.retrieval.filtering import (
    is_graph_construction_query,
    is_non_production_path,
)
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import GraphEvidence, RetrievalGraphPath

REPO_URL = "https://github.com/Vins01-07/CodespecAI"

LOCKED_FN = "app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
PARSE_FN = "app/core/parser/registry.py::ParserRegistry::parse_file"
CHUNK_FN = "app/core/chunking/service.py::CodeChunker::chunk_source_file"
INDEX_FILE_FN = "app/core/vectors/indexer.py::SemanticIndexer::index_file"
EMBED_FN = "app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
UPSERT_FN = "app/core/vectors/store.py::QdrantVectorStore::upsert"

INGEST_GRAPH_FN = "app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
LINK_CALLS_FN = "app/core/graph/builder.py::GraphBuilder::_link_calls"
RESOLVE_FN = "app/core/graph/builder.py::RepoSymbolTable::resolve_function"
ITER_FN = "app/core/graph/builder.py::_iter_all_functions_with_parent"

GRAPH_BUILDER_DIRECT_CALLEES = [
    "app/core/graph/builder.py::GraphBuilder::_merge_repository",
    "app/core/graph/builder.py::GraphBuilder::_merge_file",
    "app/core/graph/builder.py::GraphBuilder::_merge_functions",
    "app/core/graph/builder.py::GraphBuilder::_merge_classes",
    "app/core/graph/builder.py::GraphBuilder::_link_imports",
    "app/core/graph/builder.py::GraphBuilder::_link_extends",
    "app/core/graph/builder.py::GraphBuilder::_link_instantiates",
    "app/core/graph/builder.py::GraphBuilder::_link_uses",
    LINK_CALLS_FN,
]


def _hit(file_path: str, entity_id: str, name: str, score: float = 0.8) -> VectorHit:
    return VectorHit(
        point_id=entity_id,
        score=score,
        payload={
            "repository_id": repository_id(REPO_URL),
            "file_path": file_path,
            "entity_id": entity_id,
            "entity_name": name,
            "entity_type": "method" if entity_id.count("::") >= 2 else "function",
            "language": "python",
            "start_line": 1,
            "end_line": 20,
            "text": f"def {name}(): pass",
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
        if "AND startNode(rel) = source" in query:
            matched = [e for e in matched if e["direction"] == "outgoing"]
        elif "AND endNode(rel) = source" in query:
            matched = [e for e in matched if e["direction"] == "incoming"]
        return matched[: kwargs["limit"]]


def test_is_non_production_path_excludes_test_reports_and_docs():
    assert is_non_production_path("codespec-rag-test.json") is True
    assert is_non_production_path("eval/latest_report.json") is True
    assert is_non_production_path("reports/junit-report.xml") is True
    assert is_non_production_path("clean_test_output.txt") is True
    assert is_non_production_path("README.md") is True
    assert is_non_production_path("tests/test_indexing.py::test_run") is True
    # Production code must not be excluded
    assert is_non_production_path("app/core/indexing/service.py") is False
    assert is_non_production_path("app/core/graph/builder.py") is False
    assert is_non_production_path("app/core/vectors/store.py") is False
    assert is_non_production_path("app/core/reporting/usage_report.py") is False


def test_is_graph_construction_query():
    assert is_graph_construction_query("Explain indexing and graph construction flow") is True
    assert is_graph_construction_query("Trace GraphBuilder ingest_full_repo execution flow") is True
    assert is_graph_construction_query("How does Neo4j graph building work?") is True
    assert is_graph_construction_query("Trace the execution flow of repository indexing") is False


def test_broad_execution_flow_retains_downstream_indexing_and_graph_builder_paths():
    # Put 6 unrelated/doc hits ahead of the real indexing service seed (rank 7),
    # simulating top_k=6 cutting off _index_repository_locked in the old pipeline.
    leading_noise = [
        _hit(f"docs/guide_{i}.md", f"docs/guide_{i}.md::doc_{i}", f"doc_{i}", score=0.99 - i * 0.01)
        for i in range(6)
    ]
    worker_noise = [
        _hit(f"app/workers/helper_{i}.py", f"app/workers/helper_{i}.py::helper_{i}", f"helper_{i}", score=0.90 - i * 0.005)
        for i in range(6)
    ]
    indexing_seed_hit = _hit(
        "app/core/indexing/service.py",
        LOCKED_FN,
        "_index_repository_locked",
        score=0.75,
    )
    test_hit = _hit(
        "tests/test_repository_indexing.py",
        "tests/test_repository_indexing.py::test_locked",
        "test_locked",
        score=0.98,
    )
    report_hit = _hit(
        "eval/latest_report.json",
        "eval/latest_report.json::summary",
        "summary",
        score=0.97,
    )

    extra_helpers = [f"app/core/indexing/helpers.py::_helper_{i}" for i in range(43)]
    edges = [
        _edge(LOCKED_FN, PARSE_FN),
        _edge(LOCKED_FN, CHUNK_FN),
        _edge(LOCKED_FN, INDEX_FILE_FN),
        _edge(INDEX_FILE_FN, EMBED_FN),
        _edge(INDEX_FILE_FN, UPSERT_FN),
        # Non-CALLS relationship must never appear in execution flow
        _edge(LOCKED_FN, "app/core/vectors/store.py::QdrantVectorStore", rel_type="USES"),
        # Test contamination edge must be excluded
        _edge(LOCKED_FN, "tests/test_indexing.py::test_index_repository"),
        # Additional production edges to verify >50 total paths are retained (48 indexing paths)
        *[_edge(LOCKED_FN, h) for h in extra_helpers],
        # Separately verified GraphBuilder component (no incoming caller from indexing pipeline)
        *[_edge(INGEST_GRAPH_FN, callee) for callee in GRAPH_BUILDER_DIRECT_CALLEES],
        _edge(LINK_CALLS_FN, RESOLVE_FN),
        _edge(LINK_CALLS_FN, ITER_FN),
    ]
    entities = [
        LOCKED_FN,
        PARSE_FN,
        CHUNK_FN,
        INDEX_FILE_FN,
        EMBED_FN,
        UPSERT_FN,
        *extra_helpers,
        INGEST_GRAPH_FN,
        *GRAPH_BUILDER_DIRECT_CALLEES,
        RESOLVE_FN,
        ITER_FN,
    ]
    session = _FakeSession(entities, edges)
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore([*leading_noise, test_hit, report_hit, *worker_noise, indexing_seed_hit]),
        Neo4jGraphRetriever(lambda: session),
    )

    query = "Explain the execution-flow of repository indexing and graph construction"
    result = service.search(REPO_URL, query, top_k=6, graph_depth=1)

    path_tuples = [tuple(ev.path.entity_ids) for ev in result.graph_evidence]

    # Must exceed the old 10-path bottleneck and the old 50-path cap
    assert len(path_tuples) == 48 + 11  # 48 indexing + 11 graph-builder paths

    # Verified downstream indexing CALLS paths (exact caller -> callee direction)
    assert (LOCKED_FN, PARSE_FN) in path_tuples
    assert (LOCKED_FN, CHUNK_FN) in path_tuples
    assert (LOCKED_FN, INDEX_FILE_FN) in path_tuples
    assert (LOCKED_FN, INDEX_FILE_FN, EMBED_FN) in path_tuples
    assert (LOCKED_FN, INDEX_FILE_FN, UPSERT_FN) in path_tuples

    # Verified GraphBuilder CALLS paths
    for callee in GRAPH_BUILDER_DIRECT_CALLEES:
        assert (INGEST_GRAPH_FN, callee) in path_tuples
    assert (INGEST_GRAPH_FN, LINK_CALLS_FN, RESOLVE_FN) in path_tuples
    assert (INGEST_GRAPH_FN, LINK_CALLS_FN, ITER_FN) in path_tuples

    # CALLS-only and zero test/doc/report contamination
    assert all(ev.path.relationships == ["CALLS"] * ev.path.depth for ev in result.graph_evidence)
    assert all(ev.path.directions == ["outgoing"] * ev.path.depth for ev in result.graph_evidence)
    assert all(
        not is_non_production_path(eid)
        for ev in result.graph_evidence
        for eid in ev.path.entity_ids
    )
    assert all(not is_non_production_path(item.file_path) for item in result.items)

    # Deterministic report keeps primary counts strictly for indexing pipeline paths
    # and lists disconnected GraphBuilder paths in a separate section with separate counts.
    report = format_execution_flow_report(query, result.graph_evidence, truncated=False)
    assert "- Hop 1: 46" in report  # 46 indexing hop-1 (9 GraphBuilder hop-1 excluded)
    assert "- Hop 2: 2" in report   # 2 indexing hop-2 (2 GraphBuilder hop-2 excluded)
    assert "- Hop 3+: 0" in report
    assert "- Total: 48" in report
    assert "GRAPH-CONSTRUCTION COMPONENT (SEPARATELY VERIFIED)" in report
    assert "Disconnected component counts: Hop 1: 9, Hop 2: 2, Hop 3+: 0, Total: 11" in report
    assert "no incoming production calls caller" in report.lower()

    # Deterministic fallback explanation matches primary & disconnected counts separately
    explanation = format_verified_execution_flow_explanation(query, result.graph_evidence)
    assert "Exact retrieved CALLS path counts: Hop 1: 46, Hop 2: 2, Hop 3+: 0, Total: 48." in explanation
    assert "Separately verified graph-construction component (excluded from primary counts above): Hop 1: 9, Hop 2: 2, Hop 3+: 0, Total: 11;" in explanation
    assert "no incoming production CALLS caller" in explanation


def test_graph_builder_not_injected_when_query_does_not_reference_graph_construction():
    indexing_seed = _hit("app/core/indexing/service.py", LOCKED_FN, "_index_repository_locked", score=0.9)
    edges = [
        _edge(LOCKED_FN, PARSE_FN),
        _edge(INGEST_GRAPH_FN, LINK_CALLS_FN),
    ]
    session = _FakeSession([LOCKED_FN, PARSE_FN, INGEST_GRAPH_FN, LINK_CALLS_FN], edges)
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore([indexing_seed]),
        Neo4jGraphRetriever(lambda: session),
    )

    result = service.search(
        REPO_URL,
        "Explain the execution-flow of repository indexing",
        top_k=6,
        graph_depth=1,
    )

    all_eids = {eid for ev in result.graph_evidence for eid in ev.path.entity_ids}
    assert LOCKED_FN in all_eids
    assert PARSE_FN in all_eids
    assert INGEST_GRAPH_FN not in all_eids

    report = format_execution_flow_report(
        "Explain the execution-flow of repository indexing",
        result.graph_evidence,
    )
    assert "GRAPH-CONSTRUCTION COMPONENT" not in report


def test_disconnected_label_omitted_when_external_production_caller_proven():
    evidence = [
        GraphEvidence(
            entity_id=INGEST_GRAPH_FN,
            entity_kind="Method",
            entity_name="ingest_full_repo",
            file_path="app/core/graph/builder.py",
            rank=1,
            path=RetrievalGraphPath(
                entity_ids=[LOCKED_FN, INGEST_GRAPH_FN],
                relationships=["CALLS"],
                directions=["outgoing"],
                depth=1,
            ),
        ),
        GraphEvidence(
            entity_id=LINK_CALLS_FN,
            entity_kind="Method",
            entity_name="_link_calls",
            file_path="app/core/graph/builder.py",
            rank=2,
            path=RetrievalGraphPath(
                entity_ids=[LOCKED_FN, INGEST_GRAPH_FN, LINK_CALLS_FN],
                relationships=["CALLS", "CALLS"],
                directions=["outgoing", "outgoing"],
                depth=2,
            ),
        ),
    ]
    report = format_execution_flow_report(
        "Explain the execution-flow of repository indexing and graph construction",
        evidence,
    )
    assert "GRAPH-CONSTRUCTION COMPONENT (SEPARATELY VERIFIED)" not in report
    assert f"{LOCKED_FN} -> {INGEST_GRAPH_FN}" in report


def test_indexing_query_excludes_chat_and_impact_seeds():
    chat_fn = "app/api/routes/chat.py::ask"
    chat_helper = "app/core/retrieval/service.py::HybridRetrievalService::search"
    impact_fn = "app/core/impact/service.py::ImpactService::analyze"
    impact_helper = "app/core/impact/service.py::ImpactService::_walk"

    hits = [
        _hit("app/api/routes/chat.py", chat_fn, "ask", score=0.95),
        _hit("app/core/impact/service.py", impact_fn, "analyze", score=0.93),
        _hit("app/core/indexing/service.py", LOCKED_FN, "_index_repository_locked", score=0.80),
    ]
    edges = [
        _edge(chat_fn, chat_helper),
        _edge(impact_fn, impact_helper),
        _edge(LOCKED_FN, PARSE_FN),
        _edge(LOCKED_FN, CHUNK_FN),
        _edge(LOCKED_FN, INDEX_FILE_FN),
        _edge(INDEX_FILE_FN, EMBED_FN),
        _edge(INDEX_FILE_FN, UPSERT_FN),
    ]
    session = _FakeSession(
        [chat_fn, chat_helper, impact_fn, impact_helper, LOCKED_FN, PARSE_FN, CHUNK_FN, INDEX_FILE_FN, EMBED_FN, UPSERT_FN],
        edges,
    )
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore(hits),
        Neo4jGraphRetriever(lambda: session),
    )

    result = service.search(
        REPO_URL,
        "Explain the execution-flow of repository indexing and ingestion",
        top_k=6,
        graph_depth=1,
    )

    all_eids = {eid for ev in result.graph_evidence for eid in ev.path.entity_ids}
    assert all("chat.py" not in eid for eid in all_eids)
    assert all("impact/service.py" not in eid for eid in all_eids)
    assert LOCKED_FN in all_eids
    assert PARSE_FN in all_eids
    assert CHUNK_FN in all_eids
    assert EMBED_FN in all_eids
    assert UPSERT_FN in all_eids


def test_validator_and_chat_ask_replace_contradicting_hop_count_narrative():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
    from app.api.routes.chat import router as chat_router
    from app.core.llm.ollama import OllamaGenerationResult
    from app.core.retrieval.context import validate_execution_flow_explanation
    from app.models.retrieval import ContextItem, HybridRetrievalResponse

    api_fn = "app/api/routes/repos.py::index_repository"
    task_fn = "app/workers/tasks.py::index_repository_task"

    def _ev(ids: list[str], rank: int) -> GraphEvidence:
        hops = len(ids) - 1
        return GraphEvidence(
            entity_id=ids[-1],
            entity_kind="Function",
            entity_name=ids[-1].rsplit("::", 1)[-1],
            file_path=ids[-1].split("::", 1)[0],
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=ids,
                relationships=["CALLS"] * hops,
                directions=["outgoing"] * hops,
                depth=hops,
            ),
        )

    evidence = [
        _ev([api_fn, task_fn], 1),
        _ev([api_fn, task_fn, LOCKED_FN], 2),
        _ev([api_fn, task_fn, LOCKED_FN, PARSE_FN], 3),
        _ev([LOCKED_FN, CHUNK_FN], 4),
        _ev([LOCKED_FN, INDEX_FILE_FN, EMBED_FN], 5),
        _ev([LOCKED_FN, INDEX_FILE_FN, UPSERT_FN], 6),
        _ev([INGEST_GRAPH_FN, LINK_CALLS_FN], 7),
    ]
    item = ContextItem(
        chunk_id=api_fn,
        repository_id=repository_id(REPO_URL),
        file_path="app/api/routes/repos.py",
        entity_id=api_fn,
        entity_name="index_repository",
        entity_type="function",
        language="python",
        start_line=1,
        end_line=10,
        text="def index_repository(): return index_repository_task.delay()",
        fusion_score=0.5,
        fusion_rank=1,
    )

    contradicting_llm = (
        "There are no second-level or deeper CALLS paths in the retrieved evidence. "
        "Only direct calls exist."
    )
    ok, violations = validate_execution_flow_explanation(contradicting_llm, evidence, [item])
    assert ok is False
    assert "contradicts_hop2_count" in violations
    assert "contradicts_hop3_plus_count" in violations

    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-consistency",
        items=[item],
        graph_evidence=evidence,
        truncated=False,
    )

    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            return OllamaGenerationResult(
                answer=contradicting_llm,
                complete=True,
                completion_reason="stop",
                eval_count=20,
            )

    test_app = FastAPI()
    test_app.include_router(chat_router, prefix="/api/v1")
    test_app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _FakeRetrieval()
    test_app.dependency_overrides[get_ollama_provider] = lambda: _FakeOllama()
    try:
        with TestClient(test_app) as client:
            resp = client.post(
                "/api/v1/chat/ask",
                json={
                    "repository_url": REPO_URL,
                    "question": "Explain the execution-flow of repository indexing and graph construction",
                },
            )
            assert resp.status_code == 200
            answer = resp.json()["answer"]
    finally:
        test_app.dependency_overrides.clear()

    assert "no second-level or deeper" not in answer.lower()
    assert "- Hop 1: 2" in answer  # 1 GraphBuilder hop-1 excluded from primary counts
    assert "- Hop 2: 3" in answer
    assert "- Hop 3+: 1" in answer
    assert "- Total: 6" in answer
    assert "Disconnected component counts: Hop 1: 1, Hop 2: 0, Hop 3+: 0, Total: 1" in answer
    assert "Exact retrieved CALLS path counts: Hop 1: 2, Hop 2: 3, Hop 3+: 1, Total: 6." in answer
    assert "Verified deeper (hop 3+) chains:" in answer
    assert f"{api_fn} -> {task_fn} -> {LOCKED_FN} -> {PARSE_FN}" in answer
    assert "Parsing:" in answer
    assert "Chunking:" in answer
    assert "Embedding:" in answer
    assert "Qdrant writes:" in answer
    assert "Separately verified graph-construction component (excluded from primary counts above): Hop 1: 1, Hop 2: 0, Hop 3+: 0, Total: 1;" in answer


def test_live_evidence_shape_excludes_chat_impact_retrieval_and_list_repositories():
    from app.core.retrieval.filtering import (
        filter_graph_evidence,
        filter_readme_evidence,
        is_unrelated_to_indexing_flow,
    )
    from app.models.retrieval import HybridRetrievalResponse

    api_fn = "codespec-backend/backend/app/api/routes/repos.py::index_repository"
    task_fn = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    locked_fn = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
    parse_fn = "codespec-backend/backend/app/core/parser/registry.py::ParserRegistry::parse_file"
    chunk_fn = "codespec-backend/backend/app/core/chunking/service.py::CodeChunker::chunk_source_file"
    index_file_fn = "codespec-backend/backend/app/core/vectors/indexer.py::SemanticIndexer::index_file"
    embed_fn = "codespec-backend/backend/app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
    upsert_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::upsert"
    ingest_graph_fn = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
    link_calls_fn = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::_link_calls"

    chat_ask = "codespec-backend/backend/app/api/routes/chat.py::ask"
    retrieval_search = "codespec-backend/backend/app/core/retrieval/service.py::HybridRetrievalService::search"
    impact_analyze = "codespec-backend/backend/app/core/impact/service.py::ImpactService::analyze"
    list_repos = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::list_repositories"
    repos_list = "codespec-backend/backend/app/api/routes/repos.py::list_repositories"

    assert is_unrelated_to_indexing_flow(chat_ask) is True
    assert is_unrelated_to_indexing_flow(retrieval_search) is True
    assert is_unrelated_to_indexing_flow(impact_analyze) is True
    assert is_unrelated_to_indexing_flow(list_repos) is True
    assert is_unrelated_to_indexing_flow(ingest_graph_fn) is False
    assert is_unrelated_to_indexing_flow(locked_fn) is False

    def _ev(ids: list[str], rank: int) -> GraphEvidence:
        hops = len(ids) - 1
        return GraphEvidence(
            entity_id=ids[-1],
            entity_kind="Function",
            entity_name=ids[-1].rsplit("::", 1)[-1],
            file_path=ids[-1].split("::", 1)[0],
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=ids,
                relationships=["CALLS"] * hops,
                directions=["outgoing"] * hops,
                depth=hops,
            ),
        )

    mixed_evidence = [
        # Contaminated paths seen in live API
        _ev([chat_ask, retrieval_search], 1),
        _ev([impact_analyze, retrieval_search], 2),
        _ev([repos_list, list_repos], 3),
        # Valid API -> Celery -> Indexing -> Parsing / Chunking / Embedding / Qdrant
        _ev([api_fn, task_fn], 4),
        _ev([api_fn, task_fn, locked_fn], 5),
        _ev([api_fn, task_fn, locked_fn, parse_fn], 6),
        _ev([locked_fn, chunk_fn], 7),
        _ev([locked_fn, index_file_fn, embed_fn], 8),
        _ev([locked_fn, index_file_fn, upsert_fn], 9),
        # Separately verified GraphBuilder component
        _ev([ingest_graph_fn, link_calls_fn], 10),
    ]

    query = "Explain the execution-flow of RepositoryIndexingService and GraphBuilder indexing"

    filtered = filter_graph_evidence(mixed_evidence, query)
    filtered_paths = [tuple(ev.path.entity_ids) for ev in filtered]
    assert (chat_ask, retrieval_search) not in filtered_paths
    assert (impact_analyze, retrieval_search) not in filtered_paths
    assert (repos_list, list_repos) not in filtered_paths
    assert (api_fn, task_fn) in filtered_paths
    assert (api_fn, task_fn, locked_fn, parse_fn) in filtered_paths
    assert (locked_fn, chunk_fn) in filtered_paths
    assert (locked_fn, index_file_fn, embed_fn) in filtered_paths
    assert (locked_fn, index_file_fn, upsert_fn) in filtered_paths
    assert (ingest_graph_fn, link_calls_fn) in filtered_paths

    # Redis cache hit path also strips contaminated evidence
    cached = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-cached",
        items=[],
        graph_evidence=mixed_evidence,
        truncated=False,
    )
    cleaned = filter_readme_evidence(cached, query)
    assert len(cleaned.graph_evidence) == 7

    # Report & deterministic explanation stay exact and consistent
    report = format_execution_flow_report(query, mixed_evidence)
    assert "chat.py" not in report
    assert "impact/service.py" not in report
    assert "retrieval/service.py" not in report
    assert "GraphBuilder::list_repositories" not in report
    assert "- Hop 1: 2" in report  # GraphBuilder::ingest_full_repo -> _link_calls excluded from primary counts
    assert "- Hop 2: 3" in report
    assert "- Hop 3+: 1" in report
    assert "- Total: 6" in report
    assert "GRAPH-CONSTRUCTION COMPONENT (SEPARATELY VERIFIED)" in report
    assert "Disconnected component counts: Hop 1: 1, Hop 2: 0, Hop 3+: 0, Total: 1" in report

    explanation = format_verified_execution_flow_explanation(query, mixed_evidence)
    assert "chat.py" not in explanation
    assert "impact/service.py" not in explanation
    assert "retrieval/service.py" not in explanation
    assert "GraphBuilder::list_repositories" not in explanation
    assert "Exact retrieved CALLS path counts: Hop 1: 2, Hop 2: 3, Hop 3+: 1, Total: 6." in explanation
    assert "Parsing:" in explanation
    assert "Chunking:" in explanation
    assert "Embedding:" in explanation
    assert "Qdrant writes:" in explanation
    assert "Separately verified graph-construction component (excluded from primary counts above): Hop 1: 1, Hop 2: 0, Hop 3+: 0, Total: 1;" in explanation


def test_indexing_query_includes_api_entrypoints_even_when_absent_from_qdrant_and_under_cap():
    api_prefix = "codespec-backend/backend/app/api/routes/repos.py"
    task_prefix = "codespec-backend/backend/app/workers/tasks.py"
    locked_fn = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
    gb_fn = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
    # Unrelated same-name symbol in another module must NOT be selected as an API seed
    fake_api_fn = "codespec-backend/backend/app/other/helper.py::ingest_git"

    ingest_git_id = f"{api_prefix}::ingest_git"
    ingest_zip_id = f"{api_prefix}::ingest_zip"
    index_repo_id = f"{api_prefix}::index_repository"
    ingest_git_task = f"{task_prefix}::ingest_git_repo"
    ingest_zip_task = f"{task_prefix}::ingest_zip_repo"
    index_task = f"{task_prefix}::index_repository_task"
    run_pipeline = f"{task_prefix}::_run_pipeline"

    # Qdrant returns only a downstream indexing hit — zero api/routes/repos.py hits.
    semantic_hits = [
        _hit(
            "codespec-backend/backend/app/core/indexing/service.py",
            locked_fn,
            "_index_repository_locked",
            score=0.9,
        )
    ]
    extra_helpers = [f"codespec-backend/backend/app/core/indexing/helpers.py::_h_{i}" for i in range(40)]
    edges = [
        # High-fan-out downstream edges that would otherwise crowd out API paths under cap
        *[_edge(locked_fn, h) for h in extra_helpers],
        # API -> Celery -> _run_pipeline -> GraphBuilder / index_repository_task
        _edge(ingest_git_id, ingest_git_task),
        _edge(ingest_zip_id, ingest_zip_task),
        _edge(index_repo_id, index_task),
        _edge(ingest_git_task, run_pipeline),
        _edge(ingest_zip_task, run_pipeline),
        _edge(run_pipeline, gb_fn),
        _edge(run_pipeline, index_task),
        _edge(fake_api_fn, "codespec-backend/backend/app/other/helper.py::noop"),
    ]
    entities = [
        ingest_git_id,
        ingest_zip_id,
        index_repo_id,
        ingest_git_task,
        ingest_zip_task,
        index_task,
        run_pipeline,
        locked_fn,
        gb_fn,
        fake_api_fn,
        *extra_helpers,
    ]
    session = _FakeSession(entities, edges)
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore(semantic_hits),
        Neo4jGraphRetriever(lambda: session),
        call_chain_max_graph_evidence=15,
    )

    query = "Explain the execution-flow of repository indexing and ingestion"
    result = service.search(REPO_URL, query, top_k=6, graph_depth=1)

    path_tuples = [tuple(ev.path.entity_ids) for ev in result.graph_evidence]
    # All three real API entry points are seeded and survive the 15-path cap
    assert (ingest_git_id, ingest_git_task) in path_tuples
    assert (ingest_zip_id, ingest_zip_task) in path_tuples
    assert (index_repo_id, index_task) in path_tuples
    assert (ingest_git_id, ingest_git_task, run_pipeline) in path_tuples
    assert (ingest_git_id, ingest_git_task, run_pipeline, gb_fn) in path_tuples
    # Wrong-file same-name function is not injected
    assert all(fake_api_fn not in p for p in path_tuples)
    # Direction stays strictly outgoing caller -> callee
    assert all(ev.path.directions == ["outgoing"] * ev.path.depth for ev in result.graph_evidence)

    # Report renders API entry-point evidence and omits disconnected disclaimer because
    # _run_pipeline -> GraphBuilder::ingest_full_repo is now proven in the path.
    explanation = format_verified_execution_flow_explanation(query, result.graph_evidence)
    assert ingest_git_id in explanation
    assert ingest_zip_id in explanation
    assert index_repo_id in explanation
    assert "API entry-point evidence: Not present" not in explanation
    assert "Separately verified graph-construction component" not in explanation


def test_non_indexing_query_does_not_inject_api_repo_seeds():
    chat_fn = "codespec-backend/backend/app/api/routes/chat.py::ask"
    chat_helper = "codespec-backend/backend/app/core/retrieval/service.py::HybridRetrievalService::search"
    ingest_git_id = "codespec-backend/backend/app/api/routes/repos.py::ingest_git"
    ingest_git_task = "codespec-backend/backend/app/workers/tasks.py::ingest_git_repo"

    session = _FakeSession(
        [chat_fn, chat_helper, ingest_git_id, ingest_git_task],
        [_edge(chat_fn, chat_helper), _edge(ingest_git_id, ingest_git_task)],
    )
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore([_hit("codespec-backend/backend/app/api/routes/chat.py", chat_fn, "ask")]),
        Neo4jGraphRetriever(lambda: session),
    )

    result = service.search(REPO_URL, "Trace the execution flow of chat ask", top_k=6, graph_depth=1)
    all_eids = {eid for ev in result.graph_evidence for eid in ev.path.entity_ids}
    assert ingest_git_id not in all_eids
    assert chat_fn in all_eids


def test_compact_execution_flow_context_keeps_all_77_paths_in_report_and_avoids_llm_omission():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
    from app.api.routes.chat import router as chat_router
    from app.core.llm.ollama import OllamaGenerationResult
    from app.models.retrieval import ContextItem, HybridRetrievalResponse

    api_prefix = "codespec-backend/backend/app/api/routes/repos.py"
    task_prefix = "codespec-backend/backend/app/workers/tasks.py"
    idx_svc = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
    scan_fn = "codespec-backend/backend/app/core/ingestion/scanner.py::RepoScanner::scan"
    parse_fn = "codespec-backend/backend/app/core/parser/registry.py::ParserRegistry::parse_file"
    chunk_fn = "codespec-backend/backend/app/core/chunking/service.py::CodeChunker::chunk_source_file"
    index_file_fn = "codespec-backend/backend/app/core/vectors/indexer.py::SemanticIndexer::index_file"
    embed_fn = "codespec-backend/backend/app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
    upsert_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::upsert"
    gb_fn = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
    ingest_git_id = f"{api_prefix}::ingest_git"
    ingest_zip_id = f"{api_prefix}::ingest_zip"
    index_repo_id = f"{api_prefix}::index_repository"
    ingest_git_task = f"{task_prefix}::ingest_git_repo"
    ingest_zip_task = f"{task_prefix}::ingest_zip_repo"
    index_task = f"{task_prefix}::index_repository_task"
    run_pipeline = f"{task_prefix}::_run_pipeline"

    def _ev(ids: list[str], rank: int) -> GraphEvidence:
        hops = len(ids) - 1
        return GraphEvidence(
            entity_id=ids[-1],
            entity_kind="Function",
            entity_name=ids[-1].rsplit("::", 1)[-1],
            file_path=ids[-1].split("::", 1)[0],
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=ids,
                relationships=["CALLS"] * hops,
                directions=["outgoing"] * hops,
                depth=hops,
            ),
        )

    evidence: list[GraphEvidence] = [
        # 3 API -> Celery (hop 1)
        _ev([ingest_git_id, ingest_git_task], 1),
        _ev([ingest_zip_id, ingest_zip_task], 2),
        _ev([index_repo_id, index_task], 3),
        # 4 core stage hop 1 edges
        _ev([idx_svc, parse_fn], 4),
        _ev([idx_svc, chunk_fn], 5),
        _ev([run_pipeline, scan_fn], 6),
        _ev([run_pipeline, gb_fn], 7),
        # 30 additional hop 1 -> total 37 hop 1
        *[
            _ev([idx_svc, f"codespec-backend/backend/app/core/indexing/helpers.py::_h1_{i}"], 8 + i)
            for i in range(30)
        ],
        # 2 core hop 2 edges + 29 additional hop 2 -> total 31 hop 2
        _ev([idx_svc, index_file_fn, embed_fn], 38),
        _ev([idx_svc, index_file_fn, upsert_fn], 39),
        *[
            _ev([ingest_git_id, ingest_git_task, f"codespec-backend/backend/app/workers/helpers.py::_h2_{i}"], 40 + i)
            for i in range(29)
        ],
        # 1 core hop 3 + 8 additional hop 3 -> total 9 hop 3+
        _ev([ingest_git_id, ingest_git_task, run_pipeline, gb_fn], 69),
        *[
            _ev([ingest_zip_id, ingest_zip_task, run_pipeline, f"codespec-backend/backend/app/workers/deep.py::_h3_{i}"], 70 + i)
            for i in range(8)
        ],
    ]
    assert len(evidence) == 77

    # 6 compact source snippets (simulating Qdrant top_k=6 with truncated=True because >6 existed)
    items = [
        ContextItem(
            chunk_id=f"c-{i}",
            repository_id=repository_id(REPO_URL),
            file_path=f"codespec-backend/backend/app/core/indexing/mod_{i}.py",
            entity_id=f"codespec-backend/backend/app/core/indexing/mod_{i}.py::fn_{i}",
            entity_name=f"fn_{i}",
            entity_type="function",
            language="python",
            start_line=1,
            end_line=20,
            text=f"def fn_{i}():\n    return {i}\n" * 10,
            fusion_score=0.5,
            fusion_rank=i + 1,
        )
        for i in range(6)
    ]
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-77",
        items=items,
        graph_evidence=evidence,
        truncated=True,  # Qdrant had >6 candidate chunks, NOT graph truncation
    )

    captured: dict = {}

    class _FakeRetrieval:
        call_chain_max_graph_evidence = 100

        def search(self, *args, **kwargs):
            return retrieval

    class _FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            captured["user_prompt"] = user_prompt
            return OllamaGenerationResult(
                answer="Concise grounded narrative.",
                complete=True,
                completion_reason="stop",
                eval_count=15,
            )

    test_app = FastAPI()
    test_app.include_router(chat_router, prefix="/api/v1")
    test_app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _FakeRetrieval()
    test_app.dependency_overrides[get_ollama_provider] = lambda: _FakeOllama()
    try:
        with TestClient(test_app) as client:
            resp = client.post(
                "/api/v1/chat/ask",
                json={
                    "repository_url": REPO_URL,
                    "question": "Explain the execution-flow of repository indexing and ingestion",
                },
            )
            assert resp.status_code == 200
            body = resp.json()
    finally:
        test_app.dependency_overrides.clear()

    answer = body["answer"]
    prompt = captured["user_prompt"]

    # Deterministic report keeps ALL 77 paths and is NOT falsely labeled partial
    assert "- Hop 1: 37" in answer
    assert "- Hop 2: 31" in answer
    assert "- Hop 3+: 9" in answer
    assert "- Total: 77" in answer
    assert "Evidence was truncated to fit context limits" not in answer

    # LLM prompt stays well within 10,000 chars, has NO omitted-paths warning, and covers all stages
    assert len(prompt) <= 11000  # built_context <= 10000 + short instruction tail
    assert "omitted to fit the context limit" not in prompt
    assert "Compact grounded CALLS execution-flow summary" in prompt
    assert "Retrieved Neo4j relationships" not in prompt
    assert ingest_git_id in prompt
    assert ingest_zip_id in prompt
    assert index_repo_id in prompt
    assert "API -> Celery transitions:" in prompt
    assert "Worker pipeline:" in prompt
    assert "Scanning & parsing:" in prompt
    assert "Chunking:" in prompt
    assert "Embeddings:" in prompt
    assert "Qdrant operations:" in prompt
    assert "Neo4j graph construction:" in prompt
    # All 6 Qdrant source snippets fit cleanly
    assert prompt.count("[SOURCE]") == 6


def test_validator_rejects_reversed_prose_embedding_and_wrong_qdrant_caller():
    from app.core.retrieval.context import validate_execution_flow_explanation

    task_fn = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    idx_svc = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
    index_file_fn = "codespec-backend/backend/app/core/vectors/indexer.py::SemanticIndexer::index_file"
    embed_fn = "codespec-backend/backend/app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
    upsert_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::upsert"

    def _ev(ids: list[str], rank: int) -> GraphEvidence:
        hops = len(ids) - 1
        return GraphEvidence(
            entity_id=ids[-1],
            entity_kind="Function",
            entity_name=ids[-1].rsplit("::", 1)[-1],
            file_path=ids[-1].split("::", 1)[0],
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=ids,
                relationships=["CALLS"] * hops,
                directions=["outgoing"] * hops,
                depth=hops,
            ),
        )

    evidence = [
        _ev([task_fn, idx_svc], 1),
        _ev([idx_svc, index_file_fn], 2),
        _ev([idx_svc, index_file_fn, embed_fn], 3),
        _ev([idx_svc, index_file_fn, upsert_fn], 4),
    ]

    # 1. Active-voice reversed embedding claim
    ok_rev, v_rev = validate_execution_flow_explanation(
        "EmbeddingProvider::embed_texts calls SemanticIndexer::index_file to store vectors.",
        evidence,
        [],
    )
    assert ok_rev is False
    assert "reversed_edge:embed_texts->index_file" in v_rev

    # 2. Passive-voice reversed embedding claim
    ok_pas, v_pas = validate_execution_flow_explanation(
        "SemanticIndexer::index_file is called by EmbeddingProvider::embed_texts.",
        evidence,
        [],
    )
    assert ok_pas is False
    assert "reversed_edge:embed_texts->index_file" in v_pas

    # 3. Wrong Qdrant caller attribution (index_repository_task does NOT directly call upsert)
    ok_qdrant, v_qdrant = validate_execution_flow_explanation(
        "index_repository_task calls QdrantVectorStore::upsert directly.",
        evidence,
        [],
    )
    assert ok_qdrant is False
    assert "unverified_edge:index_repository_task->upsert" in v_qdrant

    # 4. Deterministic explanation reports exact caller -> callee direction & marks missing stages
    explanation = format_verified_execution_flow_explanation(
        "Explain the execution-flow of repository indexing",
        evidence,
    )
    assert f"{index_file_fn} calls {embed_fn}" in explanation
    assert f"{embed_fn} calls {index_file_fn}" not in explanation
    assert f"{index_file_fn} calls {upsert_fn}" in explanation
    assert f"{task_fn} calls {upsert_fn}" not in explanation
    assert "Repository scanning: not directly verified in retrieved primary CALLS paths" in explanation
    assert "Parsing: not directly verified in retrieved primary CALLS paths" in explanation
    assert "Chunking: not directly verified in retrieved primary CALLS paths" in explanation
    assert "Neo4j graph construction: not directly verified in retrieved primary CALLS paths" in explanation


def test_validator_rejects_qdrant_misattribution_and_temporal_order_claims():
    from app.core.retrieval.context import validate_execution_flow_explanation

    task_fn = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    retry_fn = "codespec-backend/backend/app/workers/tasks.py::_record_retry_or_failure"
    idx_svc = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
    index_file_fn = "codespec-backend/backend/app/core/vectors/indexer.py::SemanticIndexer::index_file"
    embed_fn = "codespec-backend/backend/app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
    upsert_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::upsert"
    ensure_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::ensure_collection"
    delete_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::delete_missing_files"
    gb_fn = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
    run_pipeline = "codespec-backend/backend/app/workers/tasks.py::_run_pipeline"

    def _ev(ids: list[str], rank: int) -> GraphEvidence:
        hops = len(ids) - 1
        return GraphEvidence(
            entity_id=ids[-1],
            entity_kind="Function",
            entity_name=ids[-1].rsplit("::", 1)[-1],
            file_path=ids[-1].split("::", 1)[0],
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=ids,
                relationships=["CALLS"] * hops,
                directions=["outgoing"] * hops,
                depth=hops,
            ),
        )

    evidence = [
        _ev([task_fn, ensure_fn], 1),
        _ev([task_fn, retry_fn], 2),
        _ev([idx_svc, delete_fn], 3),
        _ev([idx_svc, index_file_fn], 4),
        _ev([idx_svc, index_file_fn, embed_fn], 5),
        _ev([idx_svc, index_file_fn, upsert_fn], 6),
        _ev([run_pipeline, gb_fn], 7),
    ]

    # 1. Comma-list misattribution of ensure_collection & delete_missing_files to SemanticIndexer::index_file
    ok_list, v_list = validate_execution_flow_explanation(
        "SemanticIndexer::index_file calls embed_texts, upsert, ensure_collection, and delete_missing_files.",
        evidence,
        [],
    )
    assert ok_list is False
    assert "unverified_qdrant_caller:index_file->ensure_collection" in v_list
    assert "unverified_qdrant_caller:index_file->delete_missing_files" in v_list

    # 2. Unsupported temporal ordering claim (retry before pipeline execution)
    ok_order, v_order = validate_execution_flow_explanation(
        "_record_retry_or_failure occurs before pipeline execution.",
        evidence,
        [],
    )
    assert ok_order is False
    assert "unsupported_ordering_claim" in v_order

    # 3. Unsupported parallel/following claim for graph construction
    ok_par, v_par = validate_execution_flow_explanation(
        "GraphBuilder::ingest_full_repo runs in parallel with RepositoryIndexingService::_index_repository_locked.",
        evidence,
        [],
    )
    assert ok_par is False
    assert "unsupported_ordering_claim" in v_par

    # 4. Properly negated ordering disclaimer must still pass
    ok_disclaimer, v_disclaimer = validate_execution_flow_explanation(
        "Unordered CALLS paths do not prove that GraphBuilder::ingest_full_repo runs before RepositoryIndexingService::_index_repository_locked.",
        evidence,
        [],
    )
    assert ok_disclaimer is True, v_disclaimer

    # 5. Deterministic explanation preserves exact immediate caller for every Qdrant op
    explanation = format_verified_execution_flow_explanation(
        "Explain the execution-flow of repository indexing",
        evidence,
    )
    assert f"{task_fn} calls {ensure_fn}" in explanation
    assert f"{idx_svc} calls {delete_fn}" in explanation
    assert f"{index_file_fn} calls {upsert_fn}" in explanation
    assert f"{index_file_fn} calls {ensure_fn}" not in explanation
    assert f"{index_file_fn} calls {delete_fn}" not in explanation


def test_validator_rejects_exact_live_reversals_class_qdrant_and_temporal_words():
    from app.core.retrieval.context import validate_execution_flow_explanation

    run_pipeline = "codespec-backend/backend/app/workers/tasks.py::_run_pipeline"
    task_fn = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    idx_repo_fn = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::index_repository"
    idx_locked_fn = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
    ensure_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::ensure_collection"
    delete_missing_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::delete_missing_files"
    index_file_fn = "codespec-backend/backend/app/core/vectors/indexer.py::SemanticIndexer::index_file"
    embed_fn = "codespec-backend/backend/app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
    upsert_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::upsert"
    delete_file_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::delete_file"
    delete_stale_fn = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::delete_stale_file_revision"

    def _ev(ids: list[str], rank: int) -> GraphEvidence:
        hops = len(ids) - 1
        return GraphEvidence(
            entity_id=ids[-1],
            entity_kind="Function",
            entity_name=ids[-1].rsplit("::", 1)[-1],
            file_path=ids[-1].split("::", 1)[0],
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=ids,
                relationships=["CALLS"] * hops,
                directions=["outgoing"] * hops,
                depth=hops,
            ),
        )

    evidence = [
        _ev([run_pipeline, task_fn], 1),
        _ev([task_fn, idx_repo_fn], 2),
        _ev([task_fn, ensure_fn], 3),
        _ev([idx_locked_fn, delete_missing_fn], 4),
        _ev([idx_locked_fn, index_file_fn], 5),
        _ev([index_file_fn, embed_fn], 6),
        _ev([index_file_fn, upsert_fn], 7),
        _ev([index_file_fn, delete_file_fn], 8),
        _ev([index_file_fn, delete_stale_fn], 9),
    ]

    # 1. Reversed _run_pipeline -> index_repository_task via enqueue/dispatch verb
    ok_rev, v_rev = validate_execution_flow_explanation(
        "index_repository_task dispatches _run_pipeline.",
        evidence,
        [],
    )
    assert ok_rev is False
    assert "reversed_edge:index_repository_task->_run_pipeline" in v_rev

    # 2. Bare class name SemanticIndexer misattributed to ensure_collection & delete_missing_files
    ok_cls, v_cls = validate_execution_flow_explanation(
        "SemanticIndexer handles ensure_collection and delete_missing_files.",
        evidence,
        [],
    )
    assert ok_cls is False
    assert "unverified_qdrant_caller:SemanticIndexer->ensure_collection" in v_cls
    assert "unverified_qdrant_caller:SemanticIndexer->delete_missing_files" in v_cls

    # 3. Standalone unsupported temporal/concurrency words
    for bad_sentence in (
        "Graph construction and vector indexing execute concurrently.",
        "Vector indexing runs subsequently.",
        "Graph construction is parallel to vector indexing.",
        "Qdrant writes occur following indexing.",
    ):
        ok_t, v_t = validate_execution_flow_explanation(bad_sentence, evidence, [])
        assert ok_t is False, bad_sentence
        assert "unsupported_ordering_claim" in v_t, bad_sentence

    # 4. Deterministic explanation lists every verified Qdrant op with its exact immediate caller
    explanation = format_verified_execution_flow_explanation(
        "Explain the execution-flow of repository indexing",
        evidence,
    )
    assert f"{task_fn} calls {ensure_fn}" in explanation
    assert f"{idx_locked_fn} calls {delete_missing_fn}" in explanation
    assert f"{index_file_fn} calls {upsert_fn}" in explanation
    assert f"{index_file_fn} calls {delete_file_fn}" in explanation
    assert f"{index_file_fn} calls {delete_stale_fn}" in explanation
    assert f"{index_file_fn} calls {embed_fn}" in explanation
    assert f"{run_pipeline} calls {task_fn}" in explanation
