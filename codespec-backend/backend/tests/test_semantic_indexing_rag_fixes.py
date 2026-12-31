"""Regression tests for semantic indexing RAG grounding, deduplication, and implementation retrieval."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.api.routes.chat import (
    _strip_duplicate_execution_flow_sections,
    router as chat_router,
)
from app.core.llm.ollama import OllamaGenerationResult
from app.core.repository_identity import repository_id
from app.core.retrieval.context import (
    build_rag_context_with_evidence,
    format_concise_execution_flow_fallback,
    format_execution_flow_report,
    is_semantic_indexing_flow_only_query,
    validate_execution_flow_explanation,
)
from app.core.retrieval.filtering import (
    extract_implementation_lookup_symbols,
    is_implementation_detail_query,
    is_semantic_indexing_query,
)
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import (
    ContextItem,
    GraphEvidence,
    HybridRetrievalResponse,
    RetrievalGraphPath,
)

REPO_URL = "https://github.com/Vins01-07/CodespecAI.git"
SEMANTIC_QUESTION = (
    "Explain the semantic indexing pipeline, including how code chunks are embedded "
    "using TEI and persisted in Qdrant. Give the actual source file paths and execution sequence."
)
FLOW_ONLY_QUESTION = (
    "Trace the semantic indexing execution sequence from API entry to Qdrant persistence."
)

API_INDEX = "app/api/routes/repos.py::index_repository"
TASK_INDEX = "app/workers/tasks.py::index_repository_task"
BUILD_PROVIDER = "app/workers/tasks.py::_build_embedding_provider"
SVC_INDEX = "app/core/indexing/service.py::RepositoryIndexingService::index_repository"
SVC_LOCKED = "app/core/indexing/service.py::RepositoryIndexingService::_index_repository_locked"
CHUNK_FN = "app/core/chunking/service.py::CodeChunker::chunk_source_file"
INDEX_FILE = "app/core/vectors/indexer.py::SemanticIndexer::index_file"
FORMAT_CHUNK = "app/core/vectors/indexer.py::format_chunk_for_embedding"
PROTO_EMBED = "app/core/embeddings/service.py::EmbeddingProvider::embed_texts"
DUAL_MODE_EMBED = "app/core/embeddings/service.py::DualModeEmbeddingProvider::embed_texts"
TEI_CLASS = "app/core/embeddings/service.py::TEIEmbeddingProvider"
TEI_EMBED = "app/core/embeddings/service.py::TEIEmbeddingProvider::embed_texts"
NORMALIZE = "app/core/embeddings/service.py::normalize_vector"
QDRANT_UPSERT = "app/core/vectors/store.py::QdrantVectorStore::upsert"
QDRANT_ENSURE = "app/core/vectors/store.py::QdrantVectorStore::ensure_collection"


def _calls_ev(entity_ids: list[str], rank: int = 1) -> GraphEvidence:
    hops = len(entity_ids) - 1
    dst = entity_ids[-1]
    return GraphEvidence(
        entity_id=dst,
        entity_kind="Function",
        entity_name=dst.rsplit("::", 1)[-1],
        file_path=dst.split("::", 1)[0],
        line_start=1,
        line_end=10,
        rank=rank,
        path=RetrievalGraphPath(
            entity_ids=entity_ids,
            relationships=["CALLS"] * hops,
            directions=["outgoing"] * hops,
            depth=hops,
        ),
    )


def _hit(entity_id: str, text: str, score: float = 0.5) -> VectorHit:
    file_path, _, rest = entity_id.partition("::")
    name = rest.rsplit("::", 1)[-1]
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
            "start_line": 10,
            "end_line": 40,
            "text": text,
        },
    )


def _ctx_item(entity_id: str, text: str) -> ContextItem:
    file_path, _, rest = entity_id.partition("::")
    name = rest.rsplit("::", 1)[-1]
    return ContextItem(
        chunk_id=entity_id,
        repository_id=repository_id(REPO_URL),
        file_path=file_path,
        entity_id=entity_id,
        entity_name=name,
        entity_type="method" if entity_id.count("::") >= 2 else "function",
        language="python",
        start_line=10,
        end_line=40,
        text=text,
        fusion_score=0.5,
        fusion_rank=1,
    )


def _post_ask(
    retrieval: HybridRetrievalResponse,
    llm_answer: str,
    llm_calls: list[None] | None = None,
    question: str = SEMANTIC_QUESTION,
) -> dict:
    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            if llm_calls is not None:
                llm_calls.append(None)
            return OllamaGenerationResult(
                answer=llm_answer,
                complete=True,
                completion_reason="stop",
                eval_count=64,
            )

    app = FastAPI()
    app.include_router(chat_router, prefix="/api/v1")
    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _FakeRetrieval()
    app.dependency_overrides[get_ollama_provider] = lambda: _FakeOllama()
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/chat/ask",
                json={"repository_url": REPO_URL, "question": question},
            )
            assert resp.status_code == 200
            return resp.json()
    finally:
        app.dependency_overrides.clear()


def test_implementation_query_retrieves_tei_and_qdrant_snippets_with_small_top_k():
    assert is_implementation_detail_query(SEMANTIC_QUESTION) is True
    lookup_syms = extract_implementation_lookup_symbols(SEMANTIC_QUESTION)
    assert "_build_embedding_provider" in lookup_syms
    assert "TEIEmbeddingProvider" in lookup_syms
    assert "embed_texts" in lookup_syms
    assert "QdrantVectorStore" in lookup_syms
    assert "upsert" in lookup_syms

    shallow_hits = [
        _hit(API_INDEX, "def index_repository(): index_repository_task.delay()", 0.9),
        _hit(TASK_INDEX, "def index_repository_task(): pass", 0.88),
        _hit(SVC_INDEX, "def index_repository(): self._index_repository_locked()", 0.85),
        _hit(SVC_LOCKED, "def _index_repository_locked(): pass", 0.82),
        _hit(CHUNK_FN, "def chunk_source_file(): pass", 0.80),
        _hit(INDEX_FILE, "def index_file(): self.embedding_provider.embed_texts()", 0.78),
    ]
    impl_only_hits = [
        _hit(BUILD_PROVIDER, "def _build_embedding_provider(): return DualModeEmbeddingProvider()", 0.2),
        _hit(TEI_CLASS, "class TEIEmbeddingProvider: endpoint = settings.TEI_ENDPOINT", 0.2),
        _hit(TEI_EMBED, "def embed_texts(self, texts): client.post(url, json=payload)", 0.2),
        _hit(FORMAT_CHUNK, "def format_chunk_for_embedding(chunk): return header + chunk.text", 0.2),
        _hit(NORMALIZE, "def normalize_vector(raw_vector, expected_size): pass", 0.2),
        _hit(QDRANT_UPSERT, "def upsert(self, chunks, vectors): self.client.upsert(points=batch)", 0.2),
        _hit(QDRANT_ENSURE, "def ensure_collection(self): self.client.create_collection()", 0.2),
        # Protocol definition must not crowd out concrete TEIEmbeddingProvider.embed_texts
        _hit(PROTO_EMBED, "class EmbeddingProvider(Protocol): def embed_texts(self, texts): ...", 0.95),
    ]
    all_hits = shallow_hits + impl_only_hits

    graph_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=3),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED], rank=4),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=5),
    ]

    class _FakeEmbedding:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    class _FakeVectorStore:
        def search(self, repo_key, vector, top_k, score_threshold):
            return shallow_hits[:top_k]

        def get_chunks_for_entity_names(self, repo_key, entity_names, limit=100):
            wanted = set(entity_names)
            return [h for h in all_hits if h.payload.get("entity_name") in wanted][:limit]

        def get_chunks_for_entities(self, repo_key, entity_ids, limit=500):
            wanted = set(entity_ids)
            return [h for h in all_hits if h.payload.get("entity_id") in wanted][:limit]

    class _FakeGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            if "index_repository" in entity_names:
                return [API_INDEX]
            return []

        def expand(self, repo_url, seed_ids, depth=1, limit=100, **kwargs):
            return graph_evidence

    svc = HybridRetrievalService(_FakeEmbedding(), _FakeVectorStore(), _FakeGraph())
    result = svc.search(REPO_URL, SEMANTIC_QUESTION, top_k=6, graph_depth=4, max_context_chars=12000)

    retrieved_ids = {item.entity_id for item in result.items}
    assert BUILD_PROVIDER in retrieved_ids
    assert TEI_EMBED in retrieved_ids
    assert CHUNK_FN in retrieved_ids
    assert INDEX_FILE in retrieved_ids
    assert QDRANT_UPSERT in retrieved_ids
    assert QDRANT_ENSURE in retrieved_ids
    assert len(result.items) == 6
    assert result.truncated is True
    # Exact paths preserved verbatim
    retrieved_paths = {item.file_path for item in result.items}
    assert "app/workers/tasks.py" in retrieved_paths
    assert "app/core/embeddings/service.py" in retrieved_paths
    assert "app/core/vectors/indexer.py" in retrieved_paths
    assert "app/core/vectors/store.py" in retrieved_paths


def test_implementation_detail_classifier_separates_flow_from_mechanism_queries():
    positive = (
        "How are semantic indexing chunks embedded and persisted in Qdrant?",
        "Explain the implementation details of TEI embedding and Qdrant upsert.",
        "Trace the semantic indexing sequence and explain how chunks are embedded.",
    )
    negative = (
        "Trace the semantic indexing execution flow from API to Qdrant.",
        "Trace the semantic indexing pipeline through chunking and upsert.",
        "What is Qdrant?",
        "Explain the semantic indexing pipeline.",
    )

    assert all(is_implementation_detail_query(query) for query in positive)
    assert all(not is_implementation_detail_query(query) for query in negative)
    assert is_semantic_indexing_flow_only_query(FLOW_ONLY_QUESTION)
    assert not is_semantic_indexing_flow_only_query(
        "Trace the execution flow of index_repository"
    )
    assert is_semantic_indexing_query(positive[0])


def test_implementation_lookup_runs_for_semantic_details_without_execution_trace():
    query = "How are semantic indexing chunks embedded and persisted in Qdrant?"
    hits = [
        _hit(BUILD_PROVIDER, "def _build_embedding_provider(): pass"),
        _hit(TEI_EMBED, "def embed_texts(self, texts): pass"),
        _hit(CHUNK_FN, "def chunk_source_file(): pass"),
        _hit(INDEX_FILE, "def index_file(): pass"),
        _hit(QDRANT_UPSERT, "def upsert(self, chunks, vectors): pass"),
        _hit(QDRANT_ENSURE, "def ensure_collection(self): pass"),
    ]

    result = _run_impl_retrieval(hits, top_k=10, query=query)

    assert {item.entity_id for item in result.items} >= {
        BUILD_PROVIDER,
        TEI_EMBED,
        CHUNK_FN,
        INDEX_FILE,
        QDRANT_UPSERT,
        QDRANT_ENSURE,
    }


def test_overlapping_exact_and_implementation_hits_receive_one_ranking_boost():
    query = "How does QdrantVectorStore upsert vectors in semantic indexing?"
    hit = _hit(QDRANT_UPSERT, "def upsert(self, chunks, vectors): pass")

    class _FakeEmbedding:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    class _OverlappingVectorStore:
        def __init__(self) -> None:
            self.lookup_calls = 0

        def search(self, repo_key, vector, top_k, score_threshold):
            return []

        def get_chunks_for_entity_names(self, repo_key, entity_names, limit=100):
            self.lookup_calls += 1
            return [hit]

        def get_chunks_for_entities(self, repo_key, entity_ids, limit=500):
            return []

    class _EmptyGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return []

        def expand(self, repo_url, seed_ids, depth=1, limit=100, **kwargs):
            return []

    vector_store = _OverlappingVectorStore()
    service = HybridRetrievalService(_FakeEmbedding(), vector_store, _EmptyGraph())
    result = service.search(REPO_URL, query, top_k=6, graph_depth=0)

    assert vector_store.lookup_calls == 2
    assert len(result.items) == 1
    assert round(result.items[0].fusion_score, 8) == round(1.5 / 61, 8)


def test_chat_ask_renders_authoritative_execution_flow_once_without_classification_duplication():
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-dedup",
        items=[
            _ctx_item(BUILD_PROVIDER, "def _build_embedding_provider(): pass"),
            _ctx_item(TEI_EMBED, "def embed_texts(self, texts): pass"),
            _ctx_item(QDRANT_UPSERT, "def upsert(self, chunks, vectors): pass"),
        ],
        graph_evidence=[
            _calls_ev([API_INDEX, TASK_INDEX], rank=1),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=3),
        ],
        truncated=False,
    )
    llm_answer = (
        "**EXACT PATH COUNTS**\n"
        "- Hop 1: 1\n- Total: 3\n\n"
        "**PATH CLASSIFICATION**\n"
        "- Core execution: 3\n\n"
        "**OVERVIEW**\n"
        "Semantic indexing converts repository code chunks into dense vectors and persists them.\n\n"
        "**IMPLEMENTATION DETAILS**\n"
        "- Retrieved source snippets cover `_build_embedding_provider`, `embed_texts`, and `upsert`.\n\n"
        "**EVIDENCE LIMITATIONS**\n"
        "- Deeper call paths beyond the retrieved CALLS evidence were not retrieved."
    )
    llm_calls: list[None] = []
    body = _post_ask(retrieval, llm_answer, llm_calls)
    answer = body["answer"]

    # Deterministic edge-first report is authoritative; no legacy A/B/C/D or hop counts.
    assert llm_calls == []
    assert answer.count("**Verified execution path**") == 1
    assert "**Other verified outgoing calls (execution order not established)**" in answer
    assert "**Implementation details**" in answer
    assert "**A. STAGE-BY-STAGE CALLS EVIDENCE**" not in answer
    assert "**A. VERIFIED EXECUTION SEQUENCE**" not in answer
    assert "**B. RELEVANT CALLS EVIDENCE" not in answer
    assert "**C. IMPLEMENTATION DETAILS**" not in answer
    assert "**D. EVIDENCE LIMITATIONS**" not in answer
    assert "**EXACT PATH COUNTS**" not in answer
    assert "Hop 1:" not in answer
    assert "Hop 2:" not in answer
    assert "Hop 3+:" not in answer
    assert "**PATH CLASSIFICATION (EXACT BREAKDOWN)**" not in answer
    # Direction preserved verbatim
    assert f"`{API_INDEX}` -> `{TASK_INDEX}`" in answer
    assert f"`{TASK_INDEX}` -> `{API_INDEX}`" not in answer
    assert f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`" in answer
    main_path = answer.split(
        "**Other verified outgoing calls (execution order not established)**", 1
    )[0]
    assert f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`" not in main_path
    # Response schema compatibility preserved
    assert {"answer", "sources", "retrieval", "model", "complete", "completion_reason", "eval_count"} <= set(body.keys())
    assert body["complete"] is True
    assert body["completion_reason"] is None


def test_flow_only_semantic_indexing_uses_edge_first_report_and_filters_source_branches():
    workspace_fn = "app/core/indexing/workspace.py::resolve_repository_workspace"
    task_history_fn = "app/core/task_history.py::TaskHistoryRepository::record_submitted"
    graph_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, workspace_fn], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=3),
        _calls_ev([API_INDEX, TASK_INDEX, task_history_fn, SVC_LOCKED], rank=4),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED], rank=5),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=6),
        _calls_ev(
            [API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED],
            rank=7,
        ),
        _calls_ev(
            [API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT],
            rank=8,
        ),
        _calls_ev([DUAL_MODE_EMBED, TEI_EMBED], rank=9),
    ]
    index_source_one = _ctx_item(INDEX_FILE, "def index_file(): return None").model_copy(
        update={"start_line": 10, "end_line": 20}
    )
    index_source_two = _ctx_item(INDEX_FILE, "def index_file(): return None").model_copy(
        update={"start_line": 22, "end_line": 30}
    )
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-flow-only",
        items=[
            index_source_one,
            index_source_two,
            _ctx_item(workspace_fn, "def resolve_repository_workspace(): pass"),
            _ctx_item(task_history_fn, "def record_submitted(): pass"),
        ],
        graph_evidence=graph_evidence,
        truncated=False,
    )
    llm_calls: list[None] = []

    body = _post_ask(
        retrieval,
        "This unconstrained answer should not be used.",
        llm_calls,
        question=FLOW_ONLY_QUESTION,
    )
    answer = body["answer"]

    assert llm_calls == []
    assert "**Verified execution path**" in answer
    assert "**Implementation details**" not in answer
    assert "**C. IMPLEMENTATION DETAILS**" not in answer
    assert "**Evidence limitations**" in answer
    assert "does not verify its transition to concrete" in answer
    assert f"`{API_INDEX}` -> `{TASK_INDEX}`" in answer
    assert f"`{INDEX_FILE}` -> `{PROTO_EMBED}` (protocol)" in answer
    assert f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`" in answer
    assert f"`{TASK_INDEX}` -> `{task_history_fn}`" in answer
    assert f"`{task_history_fn}` -> `{SVC_LOCKED}`" in answer

    main_path = answer.split(
        "**Other verified outgoing calls (execution order not established)**", 1
    )[0]
    assert workspace_fn not in main_path
    assert f"`{API_INDEX}` -> `{workspace_fn}`" in answer

    source_ids = {source["entity_id"] for source in body["sources"] if source["entity_id"]}
    assert workspace_fn not in source_ids
    assert task_history_fn not in source_ids
    index_sources = [
        source
        for source in body["sources"]
        if source["entity_id"] == INDEX_FILE
        and (source["start_line"], source["end_line"]) in {(1, 20), (22, 30)}
    ]
    assert {(source["start_line"], source["end_line"]) for source in index_sources} == {
        (1, 20),
        (22, 30),
    }
    for source in index_sources:
        assert {"qdrant", "neo4j"} <= set(source["origins"])
        assert any(
            provenance["origin"] == "qdrant" and provenance["rank"] == 1
            for provenance in source["provenance"]
        )
        assert any(
            provenance["origin"] == "neo4j" and provenance["rank"] == 6
            for provenance in source["provenance"]
        )


def test_flow_only_validation_fallback_omits_implementation_details():
    graph_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev(
            [API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED],
            rank=2,
        ),
    ]
    fallback = format_concise_execution_flow_fallback(
        FLOW_ONLY_QUESTION,
        graph_evidence,
        [_ctx_item(TEI_EMBED, "client.post('/embed', json=payload)")],
    )

    assert "**C. IMPLEMENTATION DETAILS**" not in fallback
    assert "**Implementation details**" not in fallback
    assert "**Evidence limitations**" in fallback
    assert "not directly to `TEIEmbeddingProvider::embed_texts`" in fallback


def test_strip_duplicate_headings_removes_repeated_sequence_and_stage_sections():
    raw = (
        "**VERIFIED EXECUTION SEQUENCE**\n"
        f"- {API_INDEX} -> {TASK_INDEX}\n\n"
        "**STAGE COVERAGE (3/9 VERIFIED)**\n"
        "- API: VERIFIED\n\n"
        "**OVERVIEW**\n"
        "Pipeline overview."
    )
    cleaned = _strip_duplicate_execution_flow_sections(raw)
    assert "VERIFIED EXECUTION SEQUENCE" not in cleaned
    assert "STAGE COVERAGE" not in cleaned
    assert f"{API_INDEX} -> {TASK_INDEX}" not in cleaned
    assert "Pipeline overview." in cleaned


def test_validator_rejects_placeholder_logic_and_unsupported_deeper_call():
    graph_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
    ]
    source_items = [_ctx_item(TEI_EMBED, "def embed_texts(self, texts): pass")]

    ok_placeholder, v_placeholder = validate_execution_flow_explanation(
        "The rest is unretrieved deeper logic inside the worker.",
        graph_evidence,
        source_items,
    )
    assert ok_placeholder is False
    assert "placeholder_unretrieved_logic" in v_placeholder

    ok_deep, v_deep = validate_execution_flow_explanation(
        "index_repository directly calls index_repository_task and index_repository calls unverified_deep_step.",
        graph_evidence,
        source_items,
    )
    assert ok_deep is False
    assert "invented_symbol:unverified_deep_step" in v_deep


def test_semantic_indexing_fallback_does_not_repeat_paths_and_separates_evidence():
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-fallback",
        items=[_ctx_item(TEI_EMBED, "def embed_texts(self, texts): client.post(url, json=payload)")],
        graph_evidence=[
            _calls_ev([API_INDEX, TASK_INDEX], rank=1),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
        ],
        truncated=False,
    )
    # Model-generated placeholders are bypassed for the deterministic semantic-indexing report.
    body = _post_ask(retrieval, "This step delegates to unretrieved deeper logic.")
    answer = body["answer"]

    assert answer.count("**Verified execution path**") == 1
    assert f"`{API_INDEX}` -> `{TASK_INDEX}`" in answer
    assert f"`{TASK_INDEX}` -> `{SVC_INDEX}`" in answer
    assert "**A. STAGE-BY-STAGE CALLS EVIDENCE**" not in answer
    assert "**B. RELEVANT CALLS EVIDENCE" not in answer
    assert "**C. IMPLEMENTATION DETAILS**" not in answer
    assert "**D. EVIDENCE LIMITATIONS**" not in answer
    assert "**EXACT PATH COUNTS**" not in answer
    assert "**Evidence limitations**" in answer
    assert "unretrieved deeper logic" not in answer.lower()

    # Standalone helper reports missing source snippets cleanly when none retrieved
    empty_src_fallback = format_concise_execution_flow_fallback(
        SEMANTIC_QUESTION,
        retrieval.graph_evidence,
        [],
        truncated=True,
        source_truncated=True,
    )
    assert "No source-code snippets were retrieved within the context limit." in empty_src_fallback
    assert "CALLS graph evidence was truncated" in empty_src_fallback
    assert "source snippets were omitted or truncated" in empty_src_fallback


def test_context_builder_separates_implementation_and_execution_flow_evidence():
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-ctx",
        items=[_ctx_item(QDRANT_UPSERT, "def upsert(self, chunks, vectors): pass")],
        graph_evidence=[_calls_ev([API_INDEX, TASK_INDEX], rank=1)],
        truncated=False,
    )
    built = build_rag_context_with_evidence(retrieval, SEMANTIC_QUESTION, max_chars=10000)
    assert "Implementation evidence" in built.text
    assert "NOT caller relationships" in built.text
    assert "Execution-flow evidence" in built.text
    assert "Retrieved Neo4j relationships" in built.text

    report = format_execution_flow_report(
        SEMANTIC_QUESTION,
        retrieval.graph_evidence,
        include_classification=False,
    )
    assert "**EXACT PATH COUNTS**" in report
    assert "**PATH CLASSIFICATION (EXACT BREAKDOWN)**" not in report


def test_five_implementation_areas_balanced_despite_repeated_embed_texts_and_multichunk_symbols():
    """Reproduces the live imbalance where 3 embed_texts classes + multi-chunk symbols starved Qdrant & chunking."""
    dual_embed = "app/core/embeddings/service.py::DualModeEmbeddingProvider::embed_texts"
    bge_embed = "app/core/embeddings/service.py::BGEM3EmbeddingProvider::embed_texts"
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"

    def _chunk_hit(entity_id: str, start_line: int, end_line: int, text: str, score: float = 0.3) -> VectorHit:
        file_path, _, rest = entity_id.partition("::")
        name = rest.rsplit("::", 1)[-1]
        return VectorHit(
            point_id=f"{entity_id}:{start_line}",
            score=score,
            payload={
                "repository_id": repository_id(REPO_URL),
                "file_path": file_path,
                "entity_id": entity_id,
                "entity_name": name,
                "entity_type": "method" if entity_id.count("::") >= 2 else "function",
                "language": "python",
                "start_line": start_line,
                "end_line": end_line,
                "text": text,
            },
        )

    all_hits = [
        _chunk_hit(BUILD_PROVIDER, 132, 165, "def _build_embedding_provider():\n    TEIEmbeddingProvider()\n    return DualModeEmbeddingProvider()"),
        # Repeated embed_texts across 4 classes + 2 chunks of TEIEmbeddingProvider::embed_texts
        _chunk_hit(TEI_EMBED, 77, 105, "def embed_texts(self, texts):\n    client.post(f'{self.endpoint}/embed', json=payload)"),
        _chunk_hit(TEI_EMBED, 104, 128, "return [normalize_vector(vec, self.vector_size) for vec in raw_vectors]"),
        _chunk_hit(dual_embed, 260, 283, "def embed_texts(self, texts):\n    return self.tei_provider.embed_texts(texts)", 0.9),
        _chunk_hit(bge_embed, 166, 197, "def embed_texts(self, texts):\n    model.encode(batch)", 0.85),
        _chunk_hit(PROTO_EMBED, 34, 36, "def embed_texts(self, texts): ...", 0.95),
        # Chunking + metadata
        _chunk_hit(CHUNK_FN, 34, 117, "def chunk_source_file(self, repo_url, repository_root, summary): pass"),
        _chunk_hit(chunks_for_text, 226, 267, "CodeChunk(chunk_id=str(uuid5(NAMESPACE_URL, identity)), content_hash=content_hash)"),
        # SemanticIndexer
        _chunk_hit(INDEX_FILE, 37, 68, "def index_file(self, repository_key, file_path, file_revision, chunks):\n    for batch_start in range(0, len(chunks), self.batch_size): self.embedding_provider.embed_texts(...)"),
        _chunk_hit(FORMAT_CHUNK, 10, 21, "def format_chunk_for_embedding(chunk): return header"),
        # Qdrant multi-chunk upsert + ensure_collection
        _chunk_hit(QDRANT_UPSERT, 107, 138, "models.PointStruct(id=chunk.chunk_id, vector={'dense': vector}, payload=validated_payload)"),
        _chunk_hit(QDRANT_UPSERT, 137, 155, "self.client.upsert(collection_name=self.collection_name, points=batch, wait=True)"),
        _chunk_hit(QDRANT_ENSURE, 73, 105, "self.client.create_collection(collection_name=self.collection_name, vectors_config={'dense': models.VectorParams(size=self.vector_size, distance=models.Distance.COSINE)})"),
        _chunk_hit(TEI_CLASS, 51, 75, "class TEIEmbeddingProvider: pass"),
        _chunk_hit(NORMALIZE, 38, 48, "def normalize_vector(raw_vector, expected_size): pass"),
    ]

    graph_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=3),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED], rank=4),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=5),
    ]

    class _FakeEmbedding:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    class _FakeVectorStore:
        def search(self, repo_key, vector, top_k, score_threshold):
            return all_hits[:top_k]

        def get_chunks_for_entity_names(self, repo_key, entity_names, limit=100):
            wanted = set(entity_names)
            return [h for h in all_hits if h.payload.get("entity_name") in wanted][:limit]

        def get_chunks_for_entities(self, repo_key, entity_ids, limit=500):
            wanted = set(entity_ids)
            return [h for h in all_hits if h.payload.get("entity_id") in wanted][:limit]

    class _FakeGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [API_INDEX] if "index_repository" in entity_names else []

        def expand(self, repo_url, seed_ids, depth=1, limit=100, **kwargs):
            return graph_evidence

    svc = HybridRetrievalService(_FakeEmbedding(), _FakeVectorStore(), _FakeGraph())
    result = svc.search(REPO_URL, SEMANTIC_QUESTION, top_k=6, graph_depth=4, max_context_chars=12000)

    retrieved_ids = [item.entity_id for item in result.items]
    # All 5 core implementation areas are represented in the final retrieved context:
    assert BUILD_PROVIDER in retrieved_ids          # 1. Provider construction
    assert TEI_EMBED in retrieved_ids               # 2. TEI embedding generation
    assert CHUNK_FN in retrieved_ids                # 3. Chunk creation and metadata
    assert INDEX_FILE in retrieved_ids              # 4. SemanticIndexer indexing
    assert QDRANT_UPSERT in retrieved_ids           # 5a. Qdrant persistence/upsert
    assert QDRANT_ENSURE in retrieved_ids           # 5b. Qdrant collection setup

    # Repeated embed_texts from DualMode/BGEM3/Protocol must NOT crowd out primary slots:
    assert retrieved_ids.count(TEI_EMBED) == 1
    assert dual_embed not in retrieved_ids
    assert bge_embed not in retrieved_ids
    assert PROTO_EMBED not in retrieved_ids
    # Multi-chunk upsert is deduplicated to 1 chunk in the primary pass:
    assert retrieved_ids.count(QDRANT_UPSERT) == 1


def test_compact_context_budget_preserves_all_five_implementation_areas():
    long_pad = "\n" + ("# padding line to simulate full method body\n" * 40)
    items = [
        _ctx_item(BUILD_PROVIDER, "def _build_embedding_provider():\n    TEIEmbeddingProvider()\n    return DualModeEmbeddingProvider()" + long_pad),
        _ctx_item(TEI_EMBED, "def embed_texts(self, texts):\n    client.post(f'{self.endpoint}/embed', json=payload)" + long_pad),
        _ctx_item(CHUNK_FN, "def chunk_source_file(self, repo_url, repository_root, summary):\n    CodeChunk(chunk_id=str(uuid5(NAMESPACE_URL, identity)))" + long_pad),
        _ctx_item(INDEX_FILE, "def index_file(self, repository_key, file_path, file_revision, chunks):\n    for batch_start in range(0, len(chunks), self.batch_size): self.embedding_provider.embed_texts()" + long_pad),
        _ctx_item(QDRANT_UPSERT, "def upsert(self, chunks, vectors):\n    models.PointStruct(id=chunk.chunk_id, vector={'dense': vector})\n    self.client.upsert(points=batch, wait=True)" + long_pad),
        _ctx_item(QDRANT_ENSURE, "def ensure_collection(self):\n    self.client.create_collection(COSINE)" + long_pad),
    ]
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-budget",
        items=items,
        graph_evidence=[
            _calls_ev([API_INDEX, TASK_INDEX], rank=1),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
        ],
        truncated=False,
    )
    built = build_rag_context_with_evidence(
        retrieval,
        SEMANTIC_QUESTION,
        max_chars=6000,
        compact_execution_flow=True,
    )
    included_ids = {item.entity_id for item in built.items}
    assert BUILD_PROVIDER in included_ids
    assert TEI_EMBED in included_ids
    assert CHUNK_FN in included_ids
    assert INDEX_FILE in included_ids
    assert QDRANT_UPSERT in included_ids
    assert QDRANT_ENSURE in included_ids


def test_fallback_explains_concrete_behavior_from_retrieved_snippets():
    items = [
        _ctx_item(BUILD_PROVIDER, '"""Construct the configured embedding provider."""\nTEIEmbeddingProvider()\nDualModeEmbeddingProvider()'),
        _ctx_item(TEI_EMBED, "client.post(f'{self.endpoint}/embed', json=payload)\nnormalize_vector(vec, self.vector_size)"),
        _ctx_item(QDRANT_UPSERT, "models.PointStruct(id=chunk.chunk_id, vector={'dense': vector}, payload=validated_payload)\nself.client.upsert(collection_name=self.collection_name, points=batch, wait=True)"),
    ]
    fallback = format_concise_execution_flow_fallback(
        SEMANTIC_QUESTION,
        [_calls_ev([API_INDEX, TASK_INDEX], rank=1)],
        items,
    )
    assert "/embed" in fallback
    assert "normalize_vector" in fallback
    assert "PointStruct" in fallback
    assert "client.upsert" in fallback
    assert "do not establish caller relationships" in fallback


def test_semantic_indexing_filters_noise_neo4j_evidence_and_preserves_provenance():
    task_history = "app/core/task_history.py::TaskHistoryRepository::record_progress"
    retry_helper = "app/workers/tasks.py::_record_retry_or_failure"
    retryable_check = "app/workers/tasks.py::_is_retryable_index_error"
    err_msg = "app/workers/tasks.py::_task_error_message"
    del_missing = "app/core/vectors/store.py::QdrantVectorStore::delete_missing_files"
    del_stale = "app/core/vectors/store.py::QdrantVectorStore::delete_stale_file_revision"
    models_helper = "app/core/vectors/store.py::QdrantVectorStore::_models"
    scan_fn = "app/core/ingestion/scanner.py::RepoScanner::scan"

    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-noise",
        items=[
            _ctx_item(BUILD_PROVIDER, "def _build_embedding_provider(): TEIEmbeddingProvider()"),
            _ctx_item(TEI_EMBED, "def embed_texts(self, texts): client.post(url, json=payload)"),
            _ctx_item(QDRANT_UPSERT, "def upsert(self, chunks, vectors): self.client.upsert(points=batch)"),
        ],
        graph_evidence=[
            # Relevant core/setup pipeline paths (must be retained)
            _calls_ev([API_INDEX, TASK_INDEX], rank=1),
            _calls_ev([API_INDEX, TASK_INDEX, BUILD_PROVIDER], rank=2),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=3),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, scan_fn], rank=4),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN], rank=5),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=6),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED], rank=7),
            _calls_ev([API_INDEX, TASK_INDEX, QDRANT_ENSURE], rank=8),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=9),
            # Unrelated task-history, retry/failure, and cleanup paths (must be excluded)
            _calls_ev([API_INDEX, task_history], rank=10),
            _calls_ev([API_INDEX, TASK_INDEX, retry_helper], rank=11),
            _calls_ev([API_INDEX, TASK_INDEX, retryable_check], rank=12),
            _calls_ev([API_INDEX, TASK_INDEX, err_msg], rank=13),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, del_missing], rank=14),
            _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, del_stale], rank=15),
            _calls_ev([API_INDEX, TASK_INDEX, QDRANT_ENSURE, models_helper], rank=16),
        ],
        truncated=False,
    )

    body = _post_ask(
        retrieval,
        "**OVERVIEW**\nSemantic indexing embeds code chunks and persists them in Qdrant.\n\n"
        "**IMPLEMENTATION DETAILS**\nRetrieved snippets show `_build_embedding_provider`, `embed_texts`, and `upsert`.\n\n"
        "**EVIDENCE LIMITATIONS**\nNo additional evidence gaps.",
    )
    answer = body["answer"]
    sources = body["sources"]
    entity_ids = {s["entity_id"] for s in sources}

    # Relevant pipeline stages remain in answer and sources
    assert body["retrieval"]["neo4j_results"] == 9
    assert body["retrieval"]["qdrant_results"] == 3
    assert API_INDEX in answer
    assert TASK_INDEX in answer
    assert SVC_INDEX in answer
    assert scan_fn in answer
    assert CHUNK_FN in answer
    assert INDEX_FILE in answer
    assert QDRANT_ENSURE in answer
    assert QDRANT_UPSERT in answer

    # Noise helpers are excluded from both answer and sources
    for noisy in (task_history, retry_helper, retryable_check, err_msg, del_missing, del_stale, models_helper):
        assert noisy not in answer
        assert noisy not in entity_ids

    # Qdrant implementation evidence & provenance fields remain intact
    by_entity = {s["entity_id"]: s for s in sources if s["entity_id"]}
    assert by_entity[TEI_EMBED]["origins"] == ["qdrant"]
    build_provider_sources = [
        source for source in sources if source["entity_id"] == BUILD_PROVIDER
    ]
    assert any("qdrant" in source["origins"] for source in build_provider_sources)
    assert any("neo4j" in source["origins"] for source in build_provider_sources)
    upsert_sources = [source for source in sources if source["entity_id"] == QDRANT_UPSERT]
    assert any("qdrant" in source["origins"] for source in upsert_sources)
    assert any("neo4j" in source["origins"] for source in upsert_sources)
    assert by_entity[API_INDEX]["origins"] == ["neo4j"]


def test_semantic_indexing_keeps_retry_and_cleanup_when_explicitly_requested():
    from app.core.retrieval.filtering import filter_semantic_indexing_noise_evidence

    retry_helper = "app/workers/tasks.py::_record_retry_or_failure"
    del_missing = "app/core/vectors/store.py::QdrantVectorStore::delete_missing_files"
    evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, retry_helper], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, del_missing], rank=3),
    ]

    kept_retry = filter_semantic_indexing_noise_evidence(
        evidence, "Explain semantic indexing retry and failure handling"
    )
    assert any(ev.entity_id == retry_helper for ev in kept_retry)
    assert all(ev.entity_id != del_missing for ev in kept_retry)

    kept_cleanup = filter_semantic_indexing_noise_evidence(
        evidence, "Explain semantic indexing stale file cleanup and deletion"
    )
    assert any(ev.entity_id == del_missing for ev in kept_cleanup)
    assert all(ev.entity_id != retry_helper for ev in kept_cleanup)


def test_semantic_indexing_filter_returns_empty_when_all_paths_are_noise():
    from app.core.retrieval.filtering import filter_semantic_indexing_noise_evidence

    task_history = "app/core/task_history.py::TaskHistoryRepository::record_progress"
    retry_helper = "app/workers/tasks.py::_record_retry_or_failure"
    del_missing = "app/core/vectors/store.py::QdrantVectorStore::delete_missing_files"
    noise_only = [
        _calls_ev([API_INDEX, task_history], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, retry_helper], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, del_missing], rank=3),
    ]

    assert filter_semantic_indexing_noise_evidence(noise_only, SEMANTIC_QUESTION) == []

    kept_retry = filter_semantic_indexing_noise_evidence(
        noise_only, "Explain semantic indexing retry and failure handling"
    )
    assert [ev.entity_id for ev in kept_retry] == [task_history, retry_helper]

    kept_cleanup = filter_semantic_indexing_noise_evidence(
        noise_only, "Explain semantic indexing stale file cleanup and deletion"
    )
    assert [ev.entity_id for ev in kept_cleanup] == [del_missing]


def test_semantic_indexing_filter_keeps_production_path_through_noise_intermediate():
    from app.core.retrieval.filtering import filter_semantic_indexing_noise_evidence

    task_history = "app/core/task_history.py::TaskHistoryRepository::record_progress"
    production_endpoint = SVC_LOCKED
    evidence = _calls_ev(
        [API_INDEX, TASK_INDEX, task_history, production_endpoint],
        rank=4,
    )

    kept = filter_semantic_indexing_noise_evidence([evidence], SEMANTIC_QUESTION)

    assert kept == [evidence]
    assert kept[0].path.entity_ids == [
        API_INDEX,
        TASK_INDEX,
        task_history,
        production_endpoint,
    ]


def test_semantic_indexing_report_separates_connected_path_branches_and_snippets():
    from app.core.retrieval.context import format_semantic_indexing_execution_report

    sha_fn = "app/core/chunking/service.py::CodeChunker::_sha256"
    split_fn = "app/core/chunking/service.py::CodeChunker::_split_text"
    finish_fn = "app/core/chunking/service.py::CodeChunker::_markdown_sections::finish"
    val_vec = "app/core/vectors/store.py::QdrantVectorStore::_validate_vector"
    scan_fn = "app/core/ingestion/scanner.py::RepoScanner::scan"
    chunk_markdown = "app/core/chunking/service.py::CodeChunker::chunk_markdown_file"
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"
    workspace_fn = "app/core/indexing/workspace.py::resolve_repository_workspace"

    evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, BUILD_PROVIDER], rank=2),
        _calls_ev([API_INDEX, workspace_fn], rank=3),
        _calls_ev([API_INDEX, TASK_INDEX, QDRANT_ENSURE], rank=4),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=5),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED], rank=6),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, scan_fn], rank=7),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN], rank=8),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN, sha_fn], rank=9),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN, split_fn], rank=10),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN, finish_fn], rank=11),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, chunk_markdown], rank=12),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=13),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED], rank=14),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=15),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT, val_vec], rank=16),
        _calls_ev([DUAL_MODE_EMBED, TEI_EMBED], rank=17),
    ]
    sources = [
        _ctx_item(BUILD_PROVIDER, "def _build_embedding_provider(): TEIEmbeddingProvider()"),
        _ctx_item(
            TEI_EMBED,
            "client.post(f'{self.endpoint}/embed', json=payload)\nreturn [normalize_vector(vector) for vector in response]",
        ),
        _ctx_item(QDRANT_UPSERT, "models.PointStruct(id=chunk.chunk_id, vector={'dense': vector})\nself.client.upsert(points=batch, wait=True)"),
        _ctx_item(
            chunks_for_text,
            "def _chunks_for_text(text, start_line):\n"
            "pieces = self._split_text(text, start_line)\n"
            "chunks.append(CodeChunk(chunk_id=str(uuid5(NAMESPACE_URL, identity)), "
            "start_line=piece_start, end_line=piece_end))",
        ),
    ]

    report = format_semantic_indexing_execution_report(SEMANTIC_QUESTION, evidence, sources)

    # Number only the connected trunk; each other verified edge is its own bullet.
    other_calls_heading = "**Other verified outgoing calls (execution order not established)**"
    path_section = report.split(other_calls_heading, 1)[0]
    other_calls_section = report.split(other_calls_heading, 1)[1].split(
        "**Implementation details**", 1
    )[0]
    assert [
        line for line in path_section.splitlines() if line[:1].isdigit()
    ] == [
        f"1. `{API_INDEX}` -> `{TASK_INDEX}`",
        f"2. `{TASK_INDEX}` -> `{SVC_INDEX}`",
        f"3. `{SVC_INDEX}` -> `{SVC_LOCKED}`",
    ]
    assert f"`{API_INDEX}` -> `{workspace_fn}`" in report
    assert f"- `{TASK_INDEX}` -> `{BUILD_PROVIDER}`" in other_calls_section
    assert f"- `{TASK_INDEX}` -> `{QDRANT_ENSURE}`" in other_calls_section
    assert f"- `{SVC_LOCKED}` -> `{scan_fn}`" in other_calls_section
    assert f"- `{SVC_LOCKED}` -> `{CHUNK_FN}`" in other_calls_section
    assert f"- `{SVC_LOCKED}` -> `{chunk_markdown}`" in other_calls_section
    assert f"- `{SVC_LOCKED}` -> `{INDEX_FILE}`" in other_calls_section
    assert f"- `{INDEX_FILE}` -> `{PROTO_EMBED}` (protocol)" in other_calls_section
    assert f"- `{INDEX_FILE}` -> `{QDRANT_UPSERT}`" in other_calls_section
    assert f"`{TASK_INDEX}` -> `{QDRANT_ENSURE}`" not in path_section
    assert f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`" not in path_section
    assert "**Verified execution path**" in report
    assert other_calls_heading in report
    assert "**Implementation details**" in report
    assert "**A. STAGE-BY-STAGE CALLS EVIDENCE**" not in report
    assert "**B. RELEVANT CALLS EVIDENCE" not in report
    assert "**EXACT PATH COUNTS**" not in report
    assert "VERIFIED EXECUTION SEQUENCE" not in report
    # Chunking and semantic indexing are separate calls from the orchestrator.
    assert f"`{CHUNK_FN}` -> `{chunk_markdown}`" not in report
    assert f"`{CHUNK_FN}` -> `{INDEX_FILE}`" not in report
    assert report.count(f"`{INDEX_FILE}` -> `{PROTO_EMBED}`") == 1
    assert report.count(f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`") == 1
    assert f"`{DUAL_MODE_EMBED}` -> `{TEI_EMBED}`" in report
    for src, dst in (
        (API_INDEX, TASK_INDEX),
        (TASK_INDEX, SVC_INDEX),
        (SVC_INDEX, SVC_LOCKED),
        (TASK_INDEX, BUILD_PROVIDER),
        (TASK_INDEX, QDRANT_ENSURE),
        (SVC_LOCKED, CHUNK_FN),
        (SVC_LOCKED, INDEX_FILE),
    ):
        assert report.count(f"`{src}` -> `{dst}`") == 1
    # Low-level graph helpers are hidden; `_split_text` appears only as snippet behavior.
    assert "_sha256" not in report
    assert "_split_text" not in path_section and "_split_text" not in other_calls_section
    assert "::finish" not in report
    assert "_validate_vector" not in report
    # Snippet-only implementation evidence is explicitly not presented as a graph relationship.
    assert "`_chunks_for_text` (snippet only; no verified CALLS edge)" in report
    assert "app/core/chunking/service.py:10-40" in report
    assert "splits text into pieces via `_split_text`" in report
    # Concrete TEI vs protocol CALLS distinction clearly stated
    assert "protocol" in report.lower()
    assert "does not verify its transition to concrete" in report
    assert report.count("sends HTTP POST to `/embed`") == 1
    assert report.count("persists points via `client.upsert`") == 1
    assert "â" not in report and "—" not in report
    assert "**Evidence limitations**" in report


def test_stage_report_uses_actual_edges_reports_missing_stages_and_handles_unicode_bullets():
    from app.core.retrieval.context import format_semantic_indexing_execution_report

    # Disconnected / partial graph with an unrelated helper under /core/parser/
    unrelated_parser_helper = "app/core/parser/helpers.py::_helper_util"
    evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([INDEX_FILE, unrelated_parser_helper], rank=2),
        _calls_ev([INDEX_FILE, QDRANT_UPSERT], rank=3),
    ]
    report = format_semantic_indexing_execution_report(SEMANTIC_QUESTION, evidence, [])

    # Disconnected evidence is kept explicit and never promoted into the verified path.
    assert (
        f"`{INDEX_FILE}` -> `{unrelated_parser_helper}` "
        "(disconnected from the main execution path)"
    ) in report
    assert "**Evidence limitations**" in report
    # Exact supplied edges appear verbatim; disconnected transition is explicitly flagged
    assert f"`{API_INDEX}` -> `{TASK_INDEX}`" in report
    assert f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`" in report
    assert "intermediate transitions are not verified" in report
    assert "**EXACT PATH COUNTS**" not in report
    # Must never synthesize an edge connecting disconnected stages
    assert f"{TASK_INDEX} -> {INDEX_FILE}" not in report

    # Duplicate report section with real Unicode bullet (•) is stripped without deleting prose below
    raw = (
        "**A. STAGE-BY-STAGE CALLS EVIDENCE**\n"
        f"\u2022 {API_INDEX} -> {TASK_INDEX}\n"
        "\u2022 Hop 1: 1\n"
        "\u2022 Total: 1\n\n"
        "**B. RELEVANT CALLS EVIDENCE (REPRESENTATIVE)**\n"
        "\u2022 Showing 1 separate representative sample path(s) of 1 filtered CALLS path(s).\n"
        f"\u2022 {INDEX_FILE} -> {QDRANT_UPSERT}\n"
        "TEI sends HTTP POST requests to `/embed` with `inputs` and `truncate=True`.\n\n"
        "**C. IMPLEMENTATION DETAILS**\n"
        "Qdrant persists `PointStruct` batches via `client.upsert(..., wait=True)`."
    )
    cleaned = _strip_duplicate_execution_flow_sections(raw)
    assert "STAGE-BY-STAGE CALLS EVIDENCE" not in cleaned
    assert "RELEVANT CALLS EVIDENCE" not in cleaned
    assert f"{API_INDEX} -> {TASK_INDEX}" not in cleaned
    assert f"{INDEX_FILE} -> {QDRANT_UPSERT}" not in cleaned
    assert "Hop 1: 1" not in cleaned
    assert "TEI sends HTTP POST requests to `/embed`" in cleaned
    assert "Qdrant persists `PointStruct` batches" in cleaned


def test_semantic_indexing_without_api_chain_marks_edges_disconnected():
    from app.core.retrieval.context import format_semantic_indexing_execution_report

    unrelated_edges = [
        _calls_ev([INDEX_FILE, QDRANT_UPSERT], rank=1),
        _calls_ev([SVC_LOCKED, CHUNK_FN], rank=2),
    ]

    report = format_semantic_indexing_execution_report(
        SEMANTIC_QUESTION, unrelated_edges, []
    )

    assert "No single connected chain from an API entry point" in report
    assert "**Other verified outgoing calls (execution order not established)**" not in report
    assert "**Disconnected graph evidence**" in report
    assert (
        f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}` "
        "(disconnected from the verified API entry point)"
    ) in report
    assert (
        f"`{SVC_LOCKED}` -> `{CHUNK_FN}` "
        "(disconnected from the verified API entry point)"
    ) in report
    assert f"`{SVC_LOCKED}` -> `{INDEX_FILE}`" not in report
    assert "**Evidence limitations**" in report


def test_summarize_snippet_behavior_never_overclaims_from_isolated_markers_or_incomplete_snippets():
    from app.core.retrieval.context import _summarize_snippet_behavior

    # Incomplete/bare snippet must not fabricate details
    assert "cannot be established" in _summarize_snippet_behavior("def helper():\n    pass").lower()
    assert "cannot be established" in _summarize_snippet_behavior("").lower()

    # Bare call site referencing format_chunk_for_embedding must not claim header format
    bare_call = _summarize_snippet_behavior("texts = [format_chunk_for_embedding(c) for c in batch]")
    assert "File:" not in bare_call and "Language:" not in bare_call

    # PointStruct without payload/vector must not claim validated payload or dense vector
    bare_pt = _summarize_snippet_behavior("p = PointStruct(id=x)")
    assert "PointStruct" in bare_pt
    assert "`payload`" not in bare_pt
    assert "`vector`" not in bare_pt

    # upsert without wait=True must not claim wait=True
    bare_upsert = _summarize_snippet_behavior("self.client.upsert(collection_name=c, points=batch)")
    assert "client.upsert" in bare_upsert
    assert "wait=True" not in bare_upsert

    # create_collection without create_payload_index must not claim payload indexes
    bare_col = _summarize_snippet_behavior("self.client.create_collection(COSINE)")
    assert "create_collection" in bare_col
    assert "payload indexes" not in bare_col

    # Truncated snippet explicitly notes truncation
    trunc = _summarize_snippet_behavior("self.client.upsert(points=batch)", content_truncated=True)
    assert "truncated" in trunc.lower()


def test_context_budget_never_exceeds_max_chars_for_small_and_compact_modes():
    items = [
        _ctx_item(f"app/mod_{i}.py::fn_{i}", "x = 1\n" * 80)
        for i in range(8)
    ]
    items[0] = items[0].model_copy(update={"content_truncated": True})
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-tiny-budget",
        items=items,
        graph_evidence=[_calls_ev([API_INDEX, TASK_INDEX], rank=1)],
        truncated=True,
    )
    for max_chars in (500, 1200, 2500, 6000):
        built = build_rag_context_with_evidence(
            retrieval,
            SEMANTIC_QUESTION,
            max_chars=max_chars,
            compact_execution_flow=True,
        )
        assert len(built.text) <= max_chars
    # With a reasonable budget (2500 chars), multiple snippets are preserved rather than all dropped
    built_2500 = build_rag_context_with_evidence(
        retrieval,
        SEMANTIC_QUESTION,
        max_chars=2500,
        compact_execution_flow=True,
    )
    assert len(built_2500.items) >= 2
    assert len(built_2500.text) <= 2500


def test_other_outgoing_calls_are_separate_edges_without_implying_order():
    from app.core.retrieval.context import format_semantic_indexing_execution_report

    parse_fn = "app/core/parser/registry.py::ParserRegistry::parse_file"
    chunk_md_fn = "app/core/chunking/service.py::CodeChunker::chunk_markdown_file"
    evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN], rank=3),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, chunk_md_fn], rank=4),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, parse_fn], rank=5),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=6),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=7),
    ]
    report = format_semantic_indexing_execution_report(SEMANTIC_QUESTION, evidence, [])

    # Distinct outgoing calls stay separate from the numbered trunk and each other.
    assert report.count("**Verified execution path**") == 1
    heading = "**Other verified outgoing calls (execution order not established)**"
    assert heading in report
    main_path = report.split(heading, 1)[0]
    other_calls = report.split(heading, 1)[1]
    assert f"`{SVC_LOCKED}` -> `{INDEX_FILE}`" not in main_path
    assert f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`" not in main_path
    assert f"- `{SVC_LOCKED}` -> `{CHUNK_FN}`" in other_calls
    assert f"- `{SVC_LOCKED}` -> `{chunk_md_fn}`" in other_calls
    assert f"- `{SVC_LOCKED}` -> `{parse_fn}`" in other_calls
    assert f"- `{SVC_LOCKED}` -> `{INDEX_FILE}`" in other_calls
    assert f"`{CHUNK_FN}` -> `{INDEX_FILE}`" not in report
    assert report.count(f"`{API_INDEX}` -> `{TASK_INDEX}`") == 1
    assert report.count(f"`{INDEX_FILE}` -> `{QDRANT_UPSERT}`") == 1
    assert "Hop 1:" not in report
    assert "Total: 7" not in report


def test_summarize_chunk_source_file_describes_actual_chunking_code_and_uses_ascii_separator():
    from app.core.retrieval.context import _summarize_snippet_behavior

    snippet = (
        "file_path, text = self._read_repository_file(repository_root, summary.path)\n"
        "file_revision = self._sha256(text)\n"
        "for nested in fn.nested_functions:\n"
        "    _register_function(nested)\n"
        "for function in summary.functions:\n"
        "    pass\n"
        "chunks.extend(self._chunks_for_segment(repository_key, file_path, lines))\n"
    )
    summary = _summarize_snippet_behavior(snippet)
    assert "_read_repository_file" in summary
    assert "_sha256" in summary
    assert "nested_functions" in summary
    assert "_chunks_for_segment" in summary
    assert "cannot be established" not in summary.lower()

    # Fallback bullet uses ASCII '-' separator (prevents PowerShell 5.1 ISO-8859-1 mojibake)
    fallback = format_concise_execution_flow_fallback(
        SEMANTIC_QUESTION,
        [_calls_ev([API_INDEX, TASK_INDEX], rank=1)],
        [_ctx_item(CHUNK_FN, snippet)],
    )
    assert "` - `" in fallback
    assert "\u2014" not in fallback
    assert "\u00e2" not in fallback


def _run_impl_retrieval(
    all_hits: list[VectorHit],
    max_context_chars: int = 10000,
    top_k: int = 6,
    query: str = SEMANTIC_QUESTION,
) -> HybridRetrievalResponse:
    graph_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=3),
    ]

    class _FakeEmbedding:
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    class _FakeVectorStore:
        def search(self, repo_key, vector, top_k, score_threshold):
            return []

        def get_chunks_for_entity_names(self, repo_key, entity_names, limit=100):
            wanted = set(entity_names)
            return [h for h in all_hits if h.payload.get("entity_name") in wanted][:limit]

        def get_chunks_for_entities(self, repo_key, entity_ids, limit=500):
            wanted = set(entity_ids)
            return [h for h in all_hits if h.payload.get("entity_id") in wanted][:limit]

    class _FakeGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [API_INDEX] if "index_repository" in entity_names else []

        def expand(self, repo_url, seed_ids, depth=1, limit=100, **kwargs):
            return graph_evidence

    svc = HybridRetrievalService(_FakeEmbedding(), _FakeVectorStore(), _FakeGraph())
    return svc.search(
        REPO_URL,
        query,
        top_k=top_k,
        graph_depth=4,
        max_context_chars=max_context_chars,
    )


def test_fair_allocation_prevents_large_first_chunk_from_starving_later_chunks():
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"
    all_hits = [
        _hit(BUILD_PROVIDER, "A" * 9000),
        _hit(TEI_EMBED, "B" * 800),
        _hit(CHUNK_FN, "C" * 800),
        _hit(INDEX_FILE, "D" * 800),
        _hit(QDRANT_UPSERT, "E" * 800),
        _hit(QDRANT_ENSURE, "F" * 800),
        _hit(chunks_for_text, "G" * 800),
    ]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=10)

    assert len(result.items) == 7
    assert sum(len(item.text) for item in result.items) == 10000
    assert result.truncated is True

    by_id = {item.entity_id: item for item in result.items}
    # All six smaller later chunks fit completely without truncation.
    for eid in (TEI_EMBED, CHUNK_FN, INDEX_FILE, QDRANT_UPSERT, QDRANT_ENSURE, chunks_for_text):
        assert len(by_id[eid].text) == 800
        assert by_id[eid].content_truncated is False

    # The oversized first chunk absorbs the reduction (10000 - 6*800 = 5200).
    assert len(by_id[BUILD_PROVIDER].text) == 5200
    assert by_id[BUILD_PROVIDER].content_truncated is True


def test_context_budget_allocator_handles_empty_zero_negative_and_tiny_budgets():
    allocate = HybridRetrievalService._allocate_context_budgets

    assert allocate([], 10) == []
    assert allocate([2, 4], 0) == [0, 0]
    assert allocate([2, 4], -5) == [0, 0]
    assert allocate([5, 5, 5], 1) == [1, 0, 0]
    assert allocate([2, 4], 20) == [2, 4]


def test_fair_allocation_distributes_budget_across_seven_implementation_chunks():
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"
    ordered_ids = [
        BUILD_PROVIDER,
        TEI_EMBED,
        CHUNK_FN,
        INDEX_FILE,
        QDRANT_UPSERT,
        QDRANT_ENSURE,
        chunks_for_text,
    ]
    all_hits = [_hit(eid, f"{chr(65 + idx)}" * 2000) for idx, eid in enumerate(ordered_ids)]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=7)

    assert len(result.items) == 7
    assert [item.entity_id for item in result.items] == ordered_ids
    lengths = [len(item.text) for item in result.items]
    assert sum(lengths) == 10000
    assert max(lengths) - min(lengths) <= 1
    assert lengths == [1429, 1429, 1429, 1429, 1428, 1428, 1428]
    assert all(item.content_truncated is True for item in result.items)
    assert result.truncated is True


def test_fair_allocation_all_chunks_fit_preserves_existing_untruncated_behavior():
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"
    ordered_ids = [
        BUILD_PROVIDER,
        TEI_EMBED,
        CHUNK_FN,
        INDEX_FILE,
        QDRANT_UPSERT,
        QDRANT_ENSURE,
        chunks_for_text,
    ]
    texts = {eid: f"def fn_{idx}():\n    return {idx}\n" + ("# ok\n" * 10) for idx, eid in enumerate(ordered_ids)}
    all_hits = [_hit(eid, texts[eid]) for eid in ordered_ids]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=7)

    assert len(result.items) == 7
    assert [item.entity_id for item in result.items] == ordered_ids
    assert sum(len(item.text) for item in result.items) <= 10000
    assert result.truncated is False
    for item in result.items:
        assert item.text == texts[item.entity_id]
        assert item.content_truncated is False


def test_fair_allocation_mixed_sizes_never_exceeds_budget_and_flags_accurately():
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"
    all_hits = [
        _hit(BUILD_PROVIDER, "A" * 8000),
        _hit(TEI_EMBED, "B" * 500),
        _hit(CHUNK_FN, "C" * 3000),
        _hit(INDEX_FILE, "D" * 800),
        _hit(QDRANT_UPSERT, "E" * 3000),
        _hit(QDRANT_ENSURE, "F" * 1200),
        _hit(chunks_for_text, "G" * 3000),
    ]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=7)

    assert len(result.items) == 7
    assert sum(len(item.text) for item in result.items) <= 10000
    assert result.truncated is True

    by_id = {item.entity_id: item for item in result.items}
    # Short chunks fit completely (500 + 800 + 1200 = 2500).
    for eid, expected_len in ((TEI_EMBED, 500), (INDEX_FILE, 800), (QDRANT_ENSURE, 1200)):
        assert len(by_id[eid].text) == expected_len
        assert by_id[eid].content_truncated is False
    # Remaining 7500 chars are split evenly across the 4 larger chunks (1875 each).
    for eid in (BUILD_PROVIDER, CHUNK_FN, QDRANT_UPSERT, chunks_for_text):
        assert len(by_id[eid].text) == 1875
        assert by_id[eid].content_truncated is True


def test_two_tier_allocation_prioritizes_seven_core_chunks_with_live_sizes():
    """Reproduces the live 10-chunk sizes (12,679 chars) under the 10,000-char budget."""
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"

    def _pad_to(prefix: str, total: int, suffix: str = "") -> str:
        pad_len = total - len(prefix) - len(suffix)
        assert pad_len >= 0
        return prefix + ("#" * pad_len) + suffix

    upsert_text = _pad_to(
        "def upsert(self, chunks, vectors):\n",
        1736,
        "\nmodels.PointStruct(id=chunk.chunk_id, vector={'dense': vector})\n"
        "self.client.upsert(collection_name=self.collection_name, points=batch, wait=True)\n",
    )
    tei_embed_text = _pad_to(
        "def embed_texts(self, texts):\n    client.post(f'{self.endpoint}/embed', json=payload)\n",
        1420,
        "\nexcept Exception as exc: raise EmbeddingError('TEI embedding failed') from exc",
    )

    all_hits = [
        _hit(BUILD_PROVIDER, _pad_to("def _build_embedding_provider():\n", 1037)),
        _hit(TEI_EMBED, tei_embed_text),
        _hit(CHUNK_FN, _pad_to("def chunk_source_file():\n", 1772)),
        _hit(INDEX_FILE, _pad_to("def index_file():\n", 1059)),
        _hit(QDRANT_UPSERT, upsert_text),
        _hit(QDRANT_ENSURE, _pad_to("def ensure_collection():\n", 1633)),
        _hit(chunks_for_text, _pad_to("def _chunks_for_text():\n", 1502)),
        # Supplemental chunks (total 2,520 chars) must not squeeze the 7 primary chunks.
        _hit(TEI_CLASS, _pad_to("class TEIEmbeddingProvider:\n", 95)),
        _hit(NORMALIZE, _pad_to("def normalize_vector():\n", 626)),
        _hit(SVC_LOCKED, _pad_to("def _index_repository_locked():\n", 1799)),
    ]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=7)

    assert len(result.items) == 7
    assert sum(len(item.text) for item in result.items) == 10000
    assert result.truncated is True

    by_id = {item.entity_id: item for item in result.items}
    # All 7 core implementation chunks are present; supplemental chunks are deferred.
    assert set(by_id.keys()) == {
        BUILD_PROVIDER,
        TEI_EMBED,
        CHUNK_FN,
        INDEX_FILE,
        QDRANT_UPSERT,
        QDRANT_ENSURE,
        chunks_for_text,
    }
    # Concrete TEI embed_texts and 4 other primary chunks fit completely.
    assert by_id[TEI_EMBED].text == tei_embed_text
    assert by_id[TEI_EMBED].content_truncated is False
    for eid, expected_len in (
        (BUILD_PROVIDER, 1037),
        (INDEX_FILE, 1059),
        (chunks_for_text, 1502),
        (QDRANT_ENSURE, 1633),
    ):
        assert len(by_id[eid].text) == expected_len
        assert by_id[eid].content_truncated is False

    # The remaining two largest chunks split the leftover 3,349 chars (1,675 and 1,674).
    assert len(by_id[CHUNK_FN].text) == 1675
    assert by_id[CHUNK_FN].content_truncated is True
    assert len(by_id[QDRANT_UPSERT].text) == 1674
    assert by_id[QDRANT_UPSERT].content_truncated is True
    # Key Qdrant persistence lines remain present in the upsert snippet.
    assert "models.PointStruct" in by_id[QDRANT_UPSERT].text
    assert "self.client.upsert" in by_id[QDRANT_UPSERT].text


def test_two_tier_allocation_gives_remaining_budget_to_supplemental_chunks():
    """When primary chunks fit within the budget, leftover chars go to supplemental chunks."""
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"
    all_hits = [
        _hit(BUILD_PROVIDER, "A" * 500),
        _hit(TEI_EMBED, "B" * 500),
        _hit(CHUNK_FN, "C" * 500),
        _hit(INDEX_FILE, "D" * 500),
        _hit(QDRANT_UPSERT, "E" * 500),
        _hit(QDRANT_ENSURE, "F" * 500),
        _hit(chunks_for_text, "G" * 500),
        _hit(TEI_CLASS, "H" * 100),
        _hit(NORMALIZE, "I" * 200),
        _hit(SVC_LOCKED, "J" * 300),
    ]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=10)

    assert len(result.items) == 10
    assert sum(len(item.text) for item in result.items) == 4100
    assert result.truncated is False
    assert all(item.content_truncated is False for item in result.items)


def test_upsert_continuation_chunk_merged_and_rebalanced_within_budget():
    """Reproduces the exact live multi-chunk QdrantVectorStore::upsert split (107-151 + 150-155)."""
    chunks_for_text = "app/core/chunking/service.py::CodeChunker::_chunks_for_text"

    def _chunk_hit(entity_id: str, start_line: int, end_line: int, text: str) -> VectorHit:
        file_path, _, rest = entity_id.partition("::")
        name = rest.rsplit("::", 1)[-1]
        return VectorHit(
            point_id=f"{entity_id}:{start_line}",
            score=0.5,
            payload={
                "repository_id": repository_id(REPO_URL),
                "file_path": file_path,
                "entity_id": entity_id,
                "entity_name": name,
                "entity_type": "method" if entity_id.count("::") >= 2 else "function",
                "language": "python",
                "start_line": start_line,
                "end_line": end_line,
                "text": text,
            },
        )

    def _pad_to(prefix: str, total: int, suffix: str = "") -> str:
        pad_len = total - len(prefix) - len(suffix)
        assert pad_len >= 0
        return prefix + ("#" * pad_len) + suffix

    overlap_lines = (
        "                batch = points[i : i + batch_limit]\n"
        "                self.client.upsert(\n"
    )
    upsert_chunk_1 = _pad_to(
        "def upsert(self, chunks, vectors):\n",
        1736,
        "\nmodels.PointStruct(id=chunk.chunk_id, vector={'dense': vector})\n"
        + overlap_lines,
    )
    upsert_chunk_2 = (
        overlap_lines
        + "                    collection_name=self.collection_name, points=batch, wait=True\n"
        + "                )\n"
        + "        except Exception as exc:\n"
        + '            raise VectorStoreError("Qdrant upsert failed") from exc\n'
    )
    assert len(upsert_chunk_2) == 289

    all_hits = [
        _chunk_hit(BUILD_PROVIDER, 125, 158, _pad_to("def _build_embedding_provider():\n", 1037)),
        _chunk_hit(TEI_EMBED, 65, 93, _pad_to("def embed_texts(self, texts):\n", 1420)),
        _chunk_hit(CHUNK_FN, 34, 75, _pad_to("def chunk_source_file():\n", 1772)),
        _chunk_hit(INDEX_FILE, 23, 50, _pad_to("def index_file():\n", 1059)),
        _chunk_hit(QDRANT_UPSERT, 107, 151, upsert_chunk_1),
        _chunk_hit(QDRANT_UPSERT, 150, 155, upsert_chunk_2),
        _chunk_hit(QDRANT_ENSURE, 73, 105, _pad_to("def ensure_collection():\n", 1633)),
        _chunk_hit(chunks_for_text, 193, 234, _pad_to("def _chunks_for_text():\n", 1502)),
        _chunk_hit(TEI_CLASS, 43, 45, _pad_to("class TEIEmbeddingProvider:\n", 95)),
        _chunk_hit(NORMALIZE, 30, 40, _pad_to("def normalize_vector():\n", 626)),
        _chunk_hit(SVC_LOCKED, 58, 103, _pad_to("def _index_repository_locked():\n", 1799)),
    ]

    result = _run_impl_retrieval(all_hits, max_context_chars=10000, top_k=10)

    assert len(result.items) == 7
    assert sum(len(item.text) for item in result.items) == 10000
    assert result.truncated is True

    by_id = {item.entity_id: item for item in result.items}
    assert len(by_id[BUILD_PROVIDER].text) == 1037
    assert by_id[BUILD_PROVIDER].content_truncated is False
    assert len(by_id[TEI_EMBED].text) == 1420
    assert by_id[TEI_EMBED].content_truncated is False
    assert len(by_id[CHUNK_FN].text) == 1523
    assert by_id[CHUNK_FN].content_truncated is True
    assert len(by_id[INDEX_FILE].text) == 1059
    assert by_id[INDEX_FILE].content_truncated is False
    assert len(by_id[QDRANT_ENSURE].text) == 1522
    assert by_id[QDRANT_ENSURE].content_truncated is True
    assert len(by_id[chunks_for_text].text) == 1502
    assert by_id[chunks_for_text].content_truncated is False

    upsert_item = by_id[QDRANT_UPSERT]
    assert upsert_item.start_line == 107
    assert upsert_item.end_line == 155
    assert len(upsert_item.text) == 1937
    assert upsert_item.content_truncated is False
    assert upsert_item.text.count("self.client.upsert(") == 1
    assert "models.PointStruct" in upsert_item.text
    assert "collection_name=self.collection_name, points=batch, wait=True" in upsert_item.text


def test_upsert_continuations_merge_iteratively_without_gaps_or_crossing_entities():
    other_upsert = "app/core/vectors/store.py::OtherVectorStore::upsert"

    def _chunk_hit(entity_id: str, start: int, end: int, text: str) -> VectorHit:
        file_path, _, rest = entity_id.partition("::")
        return VectorHit(
            point_id=f"{entity_id}:{start}",
            score=0.5,
            payload={
                "repository_id": repository_id(REPO_URL),
                "file_path": file_path,
                "entity_id": entity_id,
                "entity_name": rest.rsplit("::", 1)[-1],
                "entity_type": "method",
                "language": "python",
                "start_line": start,
                "end_line": end,
                "text": text,
            },
        )

    all_hits = [
        _chunk_hit(QDRANT_UPSERT, 100, 110, "def upsert():\nA\n"),
        _chunk_hit(QDRANT_UPSERT, 109, 115, "A\nB\n"),
        _chunk_hit(QDRANT_UPSERT, 115, 120, "B\nC\n"),
        _chunk_hit(QDRANT_UPSERT, 122, 126, "GAP\n"),
        _chunk_hit(other_upsert, 120, 125, "OTHER ENTITY\n"),
    ]

    result = _run_impl_retrieval(all_hits, top_k=10)

    qdrant_upserts = [item for item in result.items if item.entity_id == QDRANT_UPSERT]
    assert len(qdrant_upserts) == 2
    merged = next(item for item in qdrant_upserts if item.start_line == 100)
    gap_chunk = next(item for item in qdrant_upserts if item.start_line == 122)
    assert merged.end_line == 120
    assert "C" in merged.text
    assert "GAP" not in merged.text
    assert (gap_chunk.start_line, gap_chunk.end_line) == (122, 126)

    other_item = next(item for item in result.items if item.entity_id == other_upsert)
    assert (other_item.start_line, other_item.end_line) == (120, 125)
    assert other_item.text == "OTHER ENTITY\n"


def test_semantic_indexing_prompt_and_format_enforce_concise_grounded_execution_sequence():
    from app.core.llm.prompts import SEMANTIC_INDEXING_SYSTEM_PROMPT
    from app.core.retrieval.context import format_semantic_indexing_execution_report

    # Prompt enforces all grounding and conciseness rules.
    for required in (
        "**Verified execution path**",
        "**Other verified outgoing calls (execution order not established)**",
        "protocol-to-concrete TEI transition",
        "**Evidence limitations**",
        "Neo4j `CALLS`",
        "never to infer a `CALLS` relationship",
        "Never connect disconnected graph paths",
        "stop the numbered path at a branch point",
        "protocol",
        "Omit this section completely",
        "A/B/C/D",
        "Hop 1",
    ):
        assert required in SEMANTIC_INDEXING_SYSTEM_PROMPT

    # The concrete TEI edge is separate from the protocol call, so state the missing bridge.
    workspace_fn = "app/core/indexing/workspace.py::resolve_repository_workspace"
    scan_fn = "app/core/ingestion/scanner.py::RepoScanner::scan"
    complete_evidence = [
        _calls_ev([API_INDEX, TASK_INDEX], rank=1),
        _calls_ev([API_INDEX, workspace_fn], rank=2),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX], rank=3),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, scan_fn], rank=4),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, CHUNK_FN], rank=5),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE], rank=6),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, PROTO_EMBED], rank=7),
        _calls_ev([API_INDEX, TASK_INDEX, SVC_INDEX, SVC_LOCKED, INDEX_FILE, QDRANT_UPSERT], rank=8),
        _calls_ev([DUAL_MODE_EMBED, TEI_EMBED], rank=9),
    ]
    complete_report = format_semantic_indexing_execution_report(
        SEMANTIC_QUESTION, complete_evidence, [], truncated=False, source_truncated=False
    )
    assert "**Verified execution path**" in complete_report
    other_calls_heading = "**Other verified outgoing calls (execution order not established)**"
    assert other_calls_heading in complete_report
    main_path = complete_report.split(other_calls_heading, 1)[0]
    assert f"`{API_INDEX}` -> `{workspace_fn}`" not in main_path
    assert f"`{API_INDEX}` -> `{workspace_fn}`" in complete_report
    assert "**Evidence limitations**" in complete_report
    assert "does not verify its transition to concrete" in complete_report
    assert f"`{DUAL_MODE_EMBED}` -> `{TEI_EMBED}`" in complete_report
    assert "**A." not in complete_report and "**B." not in complete_report
    assert "Hop 1:" not in complete_report

    # Semantic indexing reports are deterministic and do not accept model-generated sequencing.
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-concise",
        items=[_ctx_item(TEI_EMBED, "client.post(f'{self.endpoint}/embed', json=payload)")],
        graph_evidence=[
            _calls_ev([API_INDEX, TASK_INDEX], rank=1),
            _calls_ev([INDEX_FILE, PROTO_EMBED], rank=2),
        ],
        truncated=False,
    )
    llm_calls: list[None] = []
    body = _post_ask(retrieval, "invented sequencing must be ignored", llm_calls)
    assert "**Verified execution path**" in body["answer"]
    assert f"`{API_INDEX}` -> `{TASK_INDEX}`" in body["answer"]
    assert f"`{INDEX_FILE}` -> `{PROTO_EMBED}`" in body["answer"]
    assert "invented sequencing must be ignored" not in body["answer"]
    assert llm_calls == []

    # Missing graph evidence returns a deterministic limitation, never a generated sequence.
    for items in ([], [_ctx_item(TEI_EMBED, "def embed_texts(texts): pass")]):
        no_graph_retrieval = HybridRetrievalResponse(
            repository_id=repository_id(REPO_URL),
            query_id="q-no-verified-path",
            items=items,
            graph_evidence=[],
            truncated=False,
        )
        llm_calls = []
        no_path_body = _post_ask(
            no_graph_retrieval,
            "invented sequence must not be used",
            llm_calls,
        )
        assert (
            "No sufficiently connected, verified execution path could be established "
            "from the retrieved CALLS evidence."
        ) in no_path_body["answer"]
        assert "invented sequence must not be used" not in no_path_body["answer"]
        assert llm_calls == []
