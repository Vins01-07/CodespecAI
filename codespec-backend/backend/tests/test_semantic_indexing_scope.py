"""Regression tests for scope-aware semantic indexing execution-flow retrieval and coverage."""

from __future__ import annotations

from app.core.repository_identity import repository_id
from app.core.retrieval.cache import RedisContextCache
from app.core.retrieval.context import (
    classify_semantic_indexing_path,
    compute_execution_flow_coverage,
    format_execution_flow_report,
)
from app.core.retrieval.filtering import (
    detect_execution_flow_scope,
    filter_graph_evidence,
    filter_readme_evidence,
    is_excluded_for_execution_scope,
)
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import ContextItem, GraphEvidence, HybridRetrievalResponse, RetrievalGraphPath

REPO_URL = "https://github.com/Vins01-07/CodespecAI.git"

API_INDEX = "codespec-backend/backend/app/api/routes/repos.py::index_repository"
API_GIT = "codespec-backend/backend/app/api/routes/repos.py::ingest_git"
API_ZIP = "codespec-backend/backend/app/api/routes/repos.py::ingest_zip"
TASK_INDEX = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
TASK_GIT = "codespec-backend/backend/app/workers/tasks.py::ingest_git_repo"
TASK_ZIP = "codespec-backend/backend/app/workers/tasks.py::ingest_zip_repo"
TASK_RUN_PIPELINE = "codespec-backend/backend/app/workers/tasks.py::_run_pipeline"
SVC_INDEX = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::index_repository"
SVC_LOCKED = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
SVC_DISCOVER = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::_discover_files"
SCAN_FN = "codespec-backend/backend/app/core/ingestion/scanner.py::RepoScanner::scan"
PARSE_FN = "codespec-backend/backend/app/core/parser/registry.py::ParserRegistry::parse_file"
CHUNK_FN = "codespec-backend/backend/app/core/chunking/service.py::CodeChunker::chunk_source_file"
INDEX_FILE_FN = "codespec-backend/backend/app/core/vectors/indexer.py::SemanticIndexer::index_file"
EMBED_FN = "codespec-backend/backend/app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
UPSERT_FN = "codespec-backend/backend/app/core/vectors/store.py::QdrantVectorStore::upsert"
GB_INGEST = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
GB_LINK_IMPORTS = "codespec-backend/backend/app/core/graph/builder.py::GraphBuilder::_link_imports"


def _edge(source_id: str, entity_id: str, rel_type: str = "CALLS") -> dict:
    return {
        "source_id": source_id,
        "entity_id": entity_id,
        "entity_kind": "Function",
        "entity_name": entity_id.rsplit("::", 1)[-1],
        "file_path": entity_id.split("::", 1)[0],
        "line_start": 1,
        "line_end": 10,
        "rel_type": rel_type,
        "direction": "outgoing",
    }


def _hit(entity_id: str, score: float = 0.8) -> VectorHit:
    file_path, _, name = entity_id.partition("::")
    return VectorHit(
        point_id=entity_id,
        score=score,
        payload={
            "repository_id": repository_id(REPO_URL),
            "file_path": file_path,
            "entity_id": entity_id,
            "entity_name": name.rsplit("::", 1)[-1],
            "entity_type": "method" if entity_id.count("::") >= 2 else "function",
            "language": "python",
            "start_line": 1,
            "end_line": 20,
            "text": f"def {name.rsplit('::', 1)[-1]}(): pass",
        },
    )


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

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query: str, **kwargs):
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
        return matched[: kwargs["limit"]]


def test_detect_execution_flow_scope_separates_pipelines():
    assert (
        detect_execution_flow_scope(
            "Trace the execution flow of semantic indexing through embeddings and Qdrant writes"
        )
        == "semantic_indexing"
    )
    assert (
        detect_execution_flow_scope("Trace the execution flow of ingest_git")
        == "git_ingestion"
    )
    assert (
        detect_execution_flow_scope("Trace the execution flow of ingest_zip")
        == "zip_ingestion"
    )
    assert (
        detect_execution_flow_scope("Trace GraphBuilder ingest_full_repo execution flow")
        == "graph_construction"
    )


def test_semantic_indexing_scope_excludes_graph_builder_and_git_zip_without_confusing_link_imports():
    # _link_imports is excluded under semantic_indexing due to GraphBuilder module scope,
    # NOT because of its name containing 'import'.
    assert is_excluded_for_execution_scope(GB_LINK_IMPORTS, "semantic_indexing") is True
    assert is_excluded_for_execution_scope(GB_LINK_IMPORTS, "graph_construction") is False

    # A CALLS edge to _link_imports stays valid under graph_construction scope.
    ev = GraphEvidence(
        entity_id=GB_LINK_IMPORTS,
        entity_kind="Function",
        entity_name="_link_imports",
        file_path=GB_LINK_IMPORTS.split("::", 1)[0],
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=[GB_INGEST, GB_LINK_IMPORTS],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )
    assert len(filter_graph_evidence([ev], "Trace GraphBuilder execution flow")) == 1
    assert filter_graph_evidence([ev], "Trace semantic indexing execution flow") == []


def test_semantic_indexing_retrieves_complete_5_hop_chain_from_api_only():
    entities = [
        API_INDEX,
        API_GIT,
        API_ZIP,
        TASK_INDEX,
        TASK_GIT,
        TASK_ZIP,
        TASK_RUN_PIPELINE,
        SVC_INDEX,
        SVC_LOCKED,
        SVC_DISCOVER,
        SCAN_FN,
        PARSE_FN,
        CHUNK_FN,
        INDEX_FILE_FN,
        EMBED_FN,
        UPSERT_FN,
        GB_INGEST,
        GB_LINK_IMPORTS,
    ]
    edges = [
        # Semantic indexing chain (5 hops to scan/embed/upsert)
        _edge(API_INDEX, TASK_INDEX),
        _edge(TASK_INDEX, SVC_INDEX),
        _edge(SVC_INDEX, SVC_LOCKED),
        _edge(SVC_LOCKED, SVC_DISCOVER),
        _edge(SVC_DISCOVER, SCAN_FN),
        _edge(SVC_LOCKED, PARSE_FN),
        _edge(SVC_LOCKED, CHUNK_FN),
        _edge(SVC_LOCKED, INDEX_FILE_FN),
        _edge(INDEX_FILE_FN, EMBED_FN),
        _edge(INDEX_FILE_FN, UPSERT_FN),
        # Unrelated Git/ZIP ingestion & GraphBuilder edges that must NOT pollute semantic indexing
        _edge(API_GIT, TASK_GIT),
        _edge(API_ZIP, TASK_ZIP),
        _edge(TASK_GIT, TASK_RUN_PIPELINE),
        _edge(TASK_RUN_PIPELINE, GB_INGEST),
        _edge(GB_INGEST, GB_LINK_IMPORTS),
    ]
    hits = [_hit(API_INDEX, 0.9), _hit(API_GIT, 0.85), _hit(GB_INGEST, 0.8)]
    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore(hits),
        Neo4jGraphRetriever(lambda: _FakeSession(entities, edges)),
    )

    query = "Trace the execution flow of semantic indexing through embeddings and Qdrant writes"
    result = service.search(REPO_URL, query, top_k=6, graph_depth=3)

    paths = [tuple(ev.path.entity_ids) for ev in result.graph_evidence]
    # Zero contamination from Git/ZIP or GraphBuilder
    assert all(API_GIT not in p and API_ZIP not in p and GB_INGEST not in p for p in paths)
    assert all(p[0] == API_INDEX for p in paths)

    # Full 5-hop paths to scan, embed_texts, and Qdrant upsert are retrieved
    assert (API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, SVC_DISCOVER, SCAN_FN) in paths
    assert (API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE_FN, EMBED_FN) in paths
    assert (API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE_FN, UPSERT_FN) in paths

    report = format_execution_flow_report(query, result.graph_evidence)
    assert "- Hop 1: 1" in report
    assert "- Hop 2: 1" in report
    assert f"- Hop 3+: {len(paths) - 2}" in report
    assert f"- Total: {len(paths)}" in report
    assert "**STAGE COVERAGE (9/9 VERIFIED)**" in report
    for stage in (
        "API",
        "Celery",
        "Indexing service",
        "Discovery",
        "Parsing",
        "Chunking",
        "Semantic indexing",
        "Embedding generation",
        "Qdrant writes",
    ):
        assert f"- {stage}: VERIFIED" in report


def test_coverage_marks_missing_stages_not_verified_and_never_invents_edges():
    partial_paths = [
        RetrievalGraphPath(
            entity_ids=[API_INDEX, TASK_INDEX],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        )
    ]
    coverage = dict((stage, status) for stage, status, _ in compute_execution_flow_coverage(partial_paths))
    assert coverage["API"] == "VERIFIED"
    assert coverage["Celery"] == "NOT VERIFIED"
    assert coverage["Indexing service"] == "NOT VERIFIED"
    assert coverage["Discovery"] == "NOT VERIFIED"
    assert coverage["Parsing"] == "NOT VERIFIED"
    assert coverage["Chunking"] == "NOT VERIFIED"
    assert coverage["Semantic indexing"] == "NOT VERIFIED"
    assert coverage["Embedding generation"] == "NOT VERIFIED"
    assert coverage["Qdrant writes"] == "NOT VERIFIED"

    ev = GraphEvidence(
        entity_id=TASK_INDEX,
        entity_kind="Function",
        entity_name="index_repository_task",
        file_path=TASK_INDEX.split("::", 1)[0],
        rank=1,
        path=partial_paths[0],
    )
    report = format_execution_flow_report(
        "Trace the execution flow of semantic indexing", [ev]
    )
    assert "**STAGE COVERAGE (1/9 VERIFIED)**" in report
    assert "Coverage is incomplete" in report
    assert "upsert" not in report
    assert "embed_texts" not in report


def test_exclusion_wording_does_not_activate_combined_scope():
    assert (
        detect_execution_flow_scope(
            "Trace semantic indexing execution flow excluding Git, ZIP, GraphBuilder, and Neo4j"
        )
        == "semantic_indexing"
    )
    assert (
        detect_execution_flow_scope(
            "Trace the execution flow of semantic indexing without GraphBuilder or Git/ZIP ingestion."
        )
        == "semantic_indexing"
    )
    assert (
        detect_execution_flow_scope(
            "Trace the execution flow of semantic indexing from API to Qdrant. Do not include ingest_git, ingest_zip, or Neo4j."
        )
        == "semantic_indexing"
    )
    assert (
        detect_execution_flow_scope(
            "How does repository indexing work end to end through Celery, parsing, chunking, embeddings, and Qdrant?"
        )
        == "semantic_indexing"
    )


def test_contaminated_cache_hit_is_filtered_by_execution_scope():
    class _DictRedis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        def get(self, key: str):
            return self.data.get(key)

        def set(self, key: str, value: str, ex: int | None = None):
            self.data[key] = value
            return True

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

    def _item(entity_id: str, rank: int) -> ContextItem:
        return ContextItem(
            chunk_id=entity_id,
            repository_id=repository_id(REPO_URL),
            file_path=entity_id.split("::", 1)[0],
            entity_id=entity_id,
            entity_name=entity_id.rsplit("::", 1)[-1],
            entity_type="function",
            language="python",
            start_line=1,
            end_line=10,
            text="def fn(): pass",
            fusion_score=1.0,
            fusion_rank=rank,
        )

    contaminated = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="cached-q",
        items=[
            _item(API_INDEX, 1),
            _item(API_GIT, 2),
            _item(API_ZIP, 3),
            _item(GB_INGEST, 4),
        ],
        graph_evidence=[
            _ev([API_INDEX, TASK_INDEX], 1),
            _ev([API_GIT, TASK_GIT], 2),
            _ev([API_ZIP, TASK_ZIP], 3),
            _ev([TASK_GIT, TASK_RUN_PIPELINE, GB_INGEST], 4),
            _ev([GB_INGEST, GB_LINK_IMPORTS], 5),
        ],
        truncated=False,
    )

    query = "Trace semantic indexing execution flow excluding Git, ZIP, GraphBuilder, and Neo4j"
    filtered = filter_readme_evidence(contaminated, query)
    assert [tuple(ev.path.entity_ids) for ev in filtered.graph_evidence] == [
        (API_INDEX, TASK_INDEX)
    ]
    assert [item.entity_id for item in filtered.items] == [API_INDEX]

    # Verify HybridRetrievalService.search() applies scope filter on Redis cache hit
    fake_redis = _DictRedis()
    cache = RedisContextCache(enabled=True, client=fake_redis)
    cache_key = cache.generate_key(
        repository_id(REPO_URL),
        query,
        top_k=6,
        graph_depth=4,
        max_context_chars=12000,
    )
    assert ":v14:" in cache_key
    cache.set(cache_key, contaminated)

    service = HybridRetrievalService(
        _FakeEmbedding(),
        _FakeVectorStore([]),
        Neo4jGraphRetriever(lambda: _FakeSession([], [])),
        cache=cache,
    )
    result = service.search(REPO_URL, query, top_k=6, graph_depth=4, max_context_chars=12000)
    assert [tuple(ev.path.entity_ids) for ev in result.graph_evidence] == [
        (API_INDEX, TASK_INDEX)
    ]
    assert [item.entity_id for item in result.items] == [API_INDEX]


def test_mixed_pipeline_evidence_is_never_labeled_clean_semantic_indexing():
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
        _ev([API_INDEX, TASK_INDEX], 1),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX], 2),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED], 3),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, SVC_DISCOVER, SCAN_FN], 4),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, PARSE_FN], 5),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN], 6),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE_FN, EMBED_FN], 7),
        _ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE_FN, UPSERT_FN], 8),
        _ev([API_GIT, TASK_GIT], 9),
        _ev([API_ZIP, TASK_ZIP], 10),
    ]

    report = format_execution_flow_report(
        "Trace repository indexing and Git/ZIP ingestion flow",
        mixed_evidence,
    )
    assert "**STAGE COVERAGE (9/9 VERIFIED)**" not in report
    assert "MIXED PIPELINE EVIDENCE" in report
    assert "NOT ISOLATED SEMANTIC INDEXING" in report
    assert "not a clean isolated semantic-indexing report" in report


def test_semantic_indexing_45_paths_classified_preserving_exact_counts_and_provider_note():
    prefix = "codespec-backend/backend/app"
    raw_paths = [
        # Hop 1 (3): setup=1, supporting=1, core=1
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/core/indexing/workspace.py::resolve_repository_workspace"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_submitted"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task"],
        # Hop 2 (9): core=1, supporting=6, setup=2
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_submitted", f"{prefix}/core/task_history.py::TaskHistoryRepository::_execute_write"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_started"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_success"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_submitted", f"{prefix}/core/task_history.py::_format_ts"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/vectors/store.py::QdrantVectorStore::ensure_collection"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/workers/tasks.py::_build_embedding_provider"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/workers/tasks.py::_is_retryable_index_error"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/workers/tasks.py::_record_retry_or_failure"],
        # Hop 3 (7): core=2, supporting=4, setup=1
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/repository_identity.py::repository_id"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/workers/tasks.py::_record_retry_or_failure", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_failure"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/workers/tasks.py::_record_retry_or_failure", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_retry"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/task_history.py::TaskHistoryRepository::record_success", f"{prefix}/core/task_history.py::_extract_metrics"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/vectors/store.py::QdrantVectorStore::ensure_collection", f"{prefix}/core/vectors/store.py::QdrantVectorStore::_models"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/workers/tasks.py::_record_retry_or_failure", f"{prefix}/workers/tasks.py::_task_error_message"],
        # Hop 4 (7): core=6, cleanup=1
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_source_file"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_discover_files"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_file_revision"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/parser/registry.py::ParserRegistry::parse_file"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/store.py::QdrantVectorStore::delete_missing_files"],
        # Hop 5 (14): core=11, cleanup=3
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_source_file", f"{prefix}/core/chunking/service.py::CodeChunker::_chunks_for_segment"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file", f"{prefix}/core/chunking/service.py::CodeChunker::_chunks_for_text"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file", f"{prefix}/core/chunking/service.py::CodeChunker::_markdown_sections"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file", f"{prefix}/core/chunking/service.py::CodeChunker::_read_repository_file"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file", f"{prefix}/core/chunking/service.py::CodeChunker::_sha256"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_source_file", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_source_file::_register_function"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/embeddings/service.py::EmbeddingProvider::embed_texts"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_discover_files", f"{prefix}/core/ingestion/filters.py::should_ignore"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_discover_files", f"{prefix}/core/ingestion/scanner.py::RepoScanner::scan"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/parser/registry.py::ParserRegistry::parse_file", f"{prefix}/core/parser/registry.py::ParserRegistry::get_parser"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::delete_file"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::delete_stale_file_revision"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/store.py::QdrantVectorStore::delete_missing_files", f"{prefix}/core/vectors/store.py::QdrantVectorStore::list_repository_files"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::upsert"],
        # Hop 6 (5): core=3, cleanup=2
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file", f"{prefix}/core/chunking/service.py::CodeChunker::_markdown_sections", f"{prefix}/core/chunking/service.py::CodeChunker::_markdown_sections::finish"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/chunking/service.py::CodeChunker::chunk_markdown_file", f"{prefix}/core/chunking/service.py::CodeChunker::_chunks_for_text", f"{prefix}/core/chunking/service.py::CodeChunker::_split_text"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::delete_stale_file_revision", f"{prefix}/core/vectors/store.py::QdrantVectorStore::_delete"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::delete_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::_delete_filter"],
        [f"{prefix}/api/routes/repos.py::index_repository", f"{prefix}/workers/tasks.py::index_repository_task", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::index_repository", f"{prefix}/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked", f"{prefix}/core/vectors/indexer.py::SemanticIndexer::index_file", f"{prefix}/core/vectors/store.py::QdrantVectorStore::upsert", f"{prefix}/core/vectors/store.py::QdrantVectorStore::_validate_vector"],
    ]
    assert len(raw_paths) == 45

    evidence = []
    counts = {"core": 0, "supporting": 0, "setup": 0, "cleanup": 0}
    for rank, ids in enumerate(raw_paths, start=1):
        hops = len(ids) - 1
        p = RetrievalGraphPath(
            entity_ids=ids,
            relationships=["CALLS"] * hops,
            directions=["outgoing"] * hops,
            depth=hops,
        )
        counts[classify_semantic_indexing_path(p)] += 1
        evidence.append(
            GraphEvidence(
                entity_id=ids[-1],
                entity_kind="Function",
                entity_name=ids[-1].rsplit("::", 1)[-1],
                file_path=ids[-1].split("::", 1)[0],
                rank=rank,
                path=p,
            )
        )

    assert counts == {"core": 24, "supporting": 11, "setup": 4, "cleanup": 6}

    report = format_execution_flow_report(
        "Trace the execution flow of semantic indexing through embeddings and Qdrant writes",
        evidence,
    )
    assert "- Hop 1: 3" in report
    assert "- Hop 2: 9" in report
    assert "- Hop 3+: 33" in report
    assert "- Total: 45" in report
    assert "**STAGE COVERAGE (9/9 VERIFIED)**" in report
    assert "**PATH CLASSIFICATION (EXACT BREAKDOWN)**" in report
    assert "- Core execution: 24" in report
    assert "- Supporting lifecycle/observability: 11" in report
    assert "- Setup/initialization: 4" in report
    assert "- Cleanup/maintenance: 6" in report

    # Core execution appears before supporting, setup, and cleanup sections
    idx_core = report.index("**CORE EXECUTION (24)**")
    idx_supporting = report.index("**SUPPORTING LIFECYCLE / OBSERVABILITY (11)**")
    idx_setup = report.index("**SETUP / INITIALIZATION (4)**")
    idx_cleanup = report.index("**CLEANUP / MAINTENANCE (6)**")
    assert idx_core < idx_supporting < idx_setup < idx_cleanup

    # Provider construction note is separate from CALLS and never fabricates concrete edges
    assert "**EMBEDDING PROVIDER CONSTRUCTION (NON-CALLS EVIDENCE)**" in report
    assert "INSTANTIATES" in report and "USES" in report
    assert "not a concrete provider class directly" in report
    assert "SemanticIndexer::index_file -> codespec-backend/backend/app/core/embeddings/service.py::DualModeEmbeddingProvider" not in report
    assert "SemanticIndexer::index_file -> codespec-backend/backend/app/core/embeddings/service.py::TEIEmbeddingProvider" not in report
    assert "SemanticIndexer::index_file -> codespec-backend/backend/app/core/embeddings/service.py::BGEM3EmbeddingProvider" not in report
