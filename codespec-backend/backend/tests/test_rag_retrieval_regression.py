"""Regression tests for exact-symbol retrieval, cross-file CALLS traversal, and call-chain grounding."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.core.chunking.service import CodeChunker
from app.core.graph.builder import RepoSymbolTable
from app.core.llm.ollama import OllamaGenerationResult
from app.core.llm.prompts import CODESPEC_SYSTEM_PROMPT
from app.core.parser.python_parser import PythonParser
from app.core.repository_identity import repository_id
from app.core.retrieval.context import build_rag_context_with_evidence
from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    filter_graph_evidence,
    is_call_chain_query,
)
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.retrieval.symbols import extract_query_symbols
from app.core.vectors.store import QdrantVectorStore, VectorHit
from app.main import app
from app.models.retrieval import GraphEvidence, RetrievalGraphPath


def _write_sample_repo(root: Path) -> list[Path]:
    (root / "backend" / "services").mkdir(parents=True, exist_ok=True)
    files = {
        "backend/services/pipeline.py": (
            "from backend.services.cleaner import clean_article\n"
            "from backend.services.bias_engine import analyze_bias\n\n"
            "def analyze_article(raw_text: str) -> dict:\n"
            "    cleaned = clean_article(raw_text)\n"
            "    return analyze_bias(cleaned)\n"
        ),
        "backend/services/cleaner.py": (
            "def clean_article(raw_text: str) -> str:\n"
            "    return raw_text.strip()\n"
        ),
        "backend/services/bias_engine.py": (
            "from backend.services.bias_score import combine_scores\n\n"
            "def analyze_bias(text: str) -> dict:\n"
            "    def calculate_aggregation(values: list[float]) -> float:\n"
            "        return sum(values) / max(len(values), 1)\n\n"
            "    agg = calculate_aggregation([0.4, 0.6])\n"
            "    final = combine_scores(agg, 0.8)\n"
            "    return {'score': final}\n"
        ),
        "backend/services/bias_score.py": (
            "def combine_scores(lexical: float, semantic: float) -> float:\n"
            "    return round((lexical * 0.5) + (semantic * 0.5), 4)\n"
        ),
    }
    created: list[Path] = []
    for rel, content in files.items():
        path = root / rel
        path.write_text(content, encoding="utf-8")
        created.append(path)
    return created


def test_python_parser_extracts_imports_and_distinguishes_nested_functions(tmp_path: Path):
    _write_sample_repo(tmp_path)
    parser = PythonParser()
    engine_summary = parser.parse(tmp_path / "backend/services/bias_engine.py", base_dir=tmp_path)

    assert len(engine_summary.imports) == 1
    assert engine_summary.imports[0].module == "backend.services.bias_score"
    assert engine_summary.imports[0].names == ["combine_scores"]
    assert [fn.name for fn in engine_summary.functions] == ["analyze_bias"]
    assert "combine_scores" in engine_summary.functions[0].calls


def test_symbol_table_resolves_cross_file_calls_and_aliases(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    summaries = [parser.parse(p, base_dir=tmp_path) for p in paths]
    table = RepoSymbolTable(summaries)

    analyze_bias_fn = table.top_level_funcs_by_file["backend/services/bias_engine.py"]["analyze_bias"]
    resolved = table.resolve_function(analyze_bias_fn, "combine_scores")

    assert resolved is not None
    assert resolved.id == "backend/services/bias_score.py::combine_scores"
    assert resolved.file_path == "backend/services/bias_score.py"


def test_graph_retriever_prioritizes_outgoing_calls_over_alphabetical_noise():
    class PrioritizedSession:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def run(self, query, **kwargs):
            self.last_query = query
            return [
                {
                    "source_id": "backend/services/bias_engine.py::analyze_bias",
                    "entity_id": "backend/models/article.py::Article",
                    "entity_kind": "Class",
                    "entity_name": "Article",
                    "file_path": "backend/models/article.py",
                    "line_start": 1,
                    "line_end": 10,
                    "rel_type": "USES",
                    "direction": "outgoing",
                },
                {
                    "source_id": "backend/services/bias_engine.py::analyze_bias",
                    "entity_id": "backend/services/bias_score.py::combine_scores",
                    "entity_kind": "Function",
                    "entity_name": "combine_scores",
                    "file_path": "backend/services/bias_score.py",
                    "line_start": 1,
                    "line_end": 2,
                    "rel_type": "CALLS",
                    "direction": "outgoing",
                },
            ]

    session = PrioritizedSession()
    evidence = Neo4jGraphRetriever(lambda: session).expand(
        "repo-url",
        ["backend/services/bias_engine.py::analyze_bias"],
        depth=1,
        limit=10,
    )

    assert [e.entity_name for e in evidence] == ["combine_scores", "Article"]
    assert evidence[0].rank == 1
    assert evidence[0].path.relationships == ["CALLS"]
    assert evidence[0].path.directions == ["outgoing"]
    assert "MATCH (source)-[rel]-(neighbor)" in session.last_query
    assert "WHERE type(rel) IN $relationship_types" in session.last_query
    assert "type(rel) AS rel_type" in session.last_query
    assert "startNode(rel) = source" in session.last_query
    assert "type(rel) = 'CALLS' AND startNode(rel) = source" in session.last_query
    assert "entity_id, source_id, rel_type" in session.last_query
    assert "-[relationship]-" not in session.last_query
    assert "type(relationship)" not in session.last_query
    assert "startNode(relationship)" not in session.last_query
    assert "AS relationship" not in session.last_query


def test_qdrant_vector_store_exact_symbol_lookup_scopes_by_repository():
    mock_client = MagicMock()
    point = MagicMock()
    point.id = "pt-1"
    point.payload = {
        "repository_id": "repo-1",
        "file_path": "backend/services/bias_score.py",
        "entity_id": "backend/services/bias_score.py::combine_scores",
        "entity_name": "combine_scores",
        "entity_type": "function",
        "text": "def combine_scores(lexical: float, semantic: float) -> float:\n    return 0.0",
    }
    mock_client.scroll.return_value = ([point], None)

    store = QdrantVectorStore(client=mock_client, collection_name="test_col", vector_size=4)
    hits = store.get_chunks_for_entity_names("repo-1", ["combine_scores"], limit=10)

    assert len(hits) == 1
    assert hits[0].payload["entity_name"] == "combine_scores"
    scroll_filter = mock_client.scroll.call_args.kwargs["scroll_filter"]
    assert [c.key for c in scroll_filter.must] == ["repository_id", "entity_name"]


def test_query_symbol_extraction_and_call_chain_filtering():
    query = "Trace analyze_article -> clean_article -> analyze_bias -> combine_scores"
    symbols = extract_query_symbols(query)
    assert symbols == ["analyze_article", "clean_article", "analyze_bias", "combine_scores"]
    assert is_call_chain_query(query)

    raw_evidence = [
        GraphEvidence(
            entity_id="backend/services/bias_score.py::combine_scores",
            entity_kind="Function",
            entity_name="combine_scores",
            file_path="backend/services/bias_score.py",
            line_start=1,
            line_end=2,
            rank=1,
            path=RetrievalGraphPath(
                entity_ids=[
                    "backend/services/bias_engine.py::analyze_bias",
                    "backend/services/bias_score.py::combine_scores",
                ],
                relationships=["CALLS"],
                directions=["outgoing"],
                depth=1,
            ),
        ),
        GraphEvidence(
            entity_id="backend/services/bias_score.py",
            entity_kind="File",
            entity_name="bias_score.py",
            file_path="backend/services/bias_score.py",
            rank=2,
            path=RetrievalGraphPath(
                entity_ids=["backend/services/bias_engine.py", "backend/services/bias_score.py"],
                relationships=["IMPORTS"],
                directions=["outgoing"],
                depth=1,
            ),
        ),
    ]

    filtered = filter_graph_evidence(raw_evidence, query)
    assert len(filtered) == 1
    assert filtered[0].entity_name == "combine_scores"


def test_hybrid_retrieval_and_api_endpoints_retrieve_combine_scores_from_source(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    repo_key = repository_id(repo_url)

    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))

    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class RegressionVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            # Simulate dense vector search returning pipeline + bias_engine, omitting combine_scores
            return [
                to_hit(chunks_by_entity["backend/services/pipeline.py::analyze_article"], 0.92),
                to_hit(chunks_by_entity["backend/services/bias_engine.py::analyze_bias"], 0.88),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    class RegressionGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [c.entity_id for c in all_chunks if c.entity_name in entity_names][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            assert depth >= 2  # call-chain query expands depth >= 2
            return [
                GraphEvidence(
                    entity_id="backend/services/cleaner.py::clean_article",
                    entity_kind="Function",
                    entity_name="clean_article",
                    file_path="backend/services/cleaner.py",
                    line_start=1,
                    line_end=2,
                    rank=1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/pipeline.py::analyze_article",
                            "backend/services/cleaner.py::clean_article",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
                GraphEvidence(
                    entity_id="backend/services/bias_score.py::combine_scores",
                    entity_kind="Function",
                    entity_name="combine_scores",
                    file_path="backend/services/bias_score.py",
                    line_start=1,
                    line_end=2,
                    rank=2,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/bias_engine.py::analyze_bias",
                            "backend/services/bias_score.py::combine_scores",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
                GraphEvidence(
                    entity_id="backend/services/bias_score.py",
                    entity_kind="File",
                    entity_name="bias_score.py",
                    file_path="backend/services/bias_score.py",
                    rank=3,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/bias_engine.py",
                            "backend/services/bias_score.py",
                        ],
                        relationships=["IMPORTS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
            ]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    class FakeOllama:
        def __init__(self):
            self.last_system_prompt = ""
            self.last_user_prompt = ""

        async def generate_result(self, system_prompt: str, user_prompt: str):
            self.last_system_prompt = system_prompt
            self.last_user_prompt = user_prompt
            return OllamaGenerationResult(
                answer=(
                    "analyze_article calls clean_article and analyze_bias. "
                    "calculate_aggregation is a nested function inside analyze_bias. "
                    "analyze_bias calls combine_scores defined in backend/services/bias_score.py."
                ),
                complete=True,
                completion_reason="stop",
                eval_count=48,
            )

    service = HybridRetrievalService(FakeEmbedding(), RegressionVectorStore(), RegressionGraph())
    fake_ollama = FakeOllama()
    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: service
    app.dependency_overrides[get_ollama_provider] = lambda: fake_ollama
    client = TestClient(app)
    query = "Trace analyze_article -> clean_article -> analyze_bias -> combine_scores"
    try:
        rag_res = client.post(
            "/api/v1/rag/context",
            json={"repo_url": repo_url, "query": query, "top_k": 6, "graph_depth": 1},
        )
        chat_res = client.post(
            "/api/v1/chat/ask",
            json={"repository_url": repo_url, "question": query, "top_k": 6, "graph_depth": 1},
        )
    finally:
        client.close()
        app.dependency_overrides.clear()

    assert rag_res.status_code == 200
    rag_data = rag_res.json()
    retrieved_symbols = {item["entity_name"] for item in rag_data["items"]}
    assert {"analyze_article", "clean_article", "analyze_bias", "combine_scores"} <= retrieved_symbols
    assert "calculate_aggregation" not in retrieved_symbols  # nested, not module-level
    # Irrelevant IMPORTS edge was filtered out
    assert all(
        all(rel == "CALLS" for rel in ev["path"]["relationships"])
        for ev in rag_data["graph_evidence"]
    )

    assert chat_res.status_code == 200
    chat_data = chat_res.json()
    assert "combine_scores" in chat_data["answer"]
    assert "backend/services/bias_score.py" in chat_data["answer"]
    assert "def combine_scores" in fake_ollama.last_user_prompt
    assert "nonexistent" in CODESPEC_SYSTEM_PROMPT.lower()
    assert "nested" in CODESPEC_SYSTEM_PROMPT.lower()

    built = build_rag_context_with_evidence(
        service.search(repo_url, query, top_k=6, graph_depth=1),
        query,
        10000,
    )
    assert "def combine_scores" in built.text


def test_hybrid_retrieval_includes_caller_and_callee_and_deduplicates_sources(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def make_hit(chunk, point_id_override=None, score=0.0):
        return VectorHit(
            point_id=point_id_override or chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    analyze_bias_chunk = chunks_by_entity["backend/services/bias_engine.py::analyze_bias"]
    combine_scores_chunk = chunks_by_entity["backend/services/bias_score.py::combine_scores"]

    class DedupeVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            # Return duplicate point_ids for the exact same file/symbol/line range
            return [
                make_hit(analyze_bias_chunk, point_id_override="dup-1", score=0.95),
                make_hit(analyze_bias_chunk, point_id_override="dup-2", score=0.90),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return []

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            assert "backend/services/bias_score.py::combine_scores" in entity_ids
            return [
                make_hit(analyze_bias_chunk, point_id_override="dup-3"),
                make_hit(combine_scores_chunk),
            ][:limit]

    class DirectCallGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return ["backend/services/bias_engine.py::analyze_bias"]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            call_edge = GraphEvidence(
                entity_id="backend/services/bias_score.py::combine_scores",
                entity_kind="Function",
                entity_name="combine_scores",
                file_path="backend/services/bias_score.py",
                line_start=combine_scores_chunk.start_line,
                line_end=combine_scores_chunk.end_line,
                rank=1,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "backend/services/bias_engine.py::analyze_bias",
                        "backend/services/bias_score.py::combine_scores",
                    ],
                    relationships=["CALLS"],
                    directions=["outgoing"],
                    depth=1,
                ),
            )
            imports_noise = GraphEvidence(
                entity_id="backend/services/bias_score.py",
                entity_kind="File",
                entity_name="bias_score.py",
                file_path="backend/services/bias_score.py",
                rank=2,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "backend/services/bias_engine.py",
                        "backend/services/bias_score.py",
                    ],
                    relationships=["IMPORTS"],
                    directions=["outgoing"],
                    depth=1,
                ),
            )
            # Include a duplicate CALLS edge and an IMPORTS noise edge
            return [call_edge, call_edge.model_copy(), imports_noise]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    service = HybridRetrievalService(FakeEmbedding(), DedupeVectorStore(), DirectCallGraph())
    result = service.search(repo_url, "How does analyze_bias compute the score?", top_k=4, graph_depth=1)

    # Duplicate source chunks were removed before returning items
    assert len(result.items) == 2
    assert [item.entity_name for item in result.items] == ["analyze_bias", "combine_scores"]

    # Irrelevant IMPORTS edge and duplicate CALLS edge were filtered out
    assert len(result.graph_evidence) == 1
    assert result.graph_evidence[0].path.relationships == ["CALLS"]

    # Nested function is preserved inside analyze_bias source, not as a separate module-level item
    bias_item = next(item for item in result.items if item.entity_name == "analyze_bias")
    assert bias_item.file_path == "backend/services/bias_engine.py"
    assert bias_item.start_line == analyze_bias_chunk.start_line
    assert bias_item.end_line == analyze_bias_chunk.end_line
    assert "def calculate_aggregation" in bias_item.text

    callee_item = next(item for item in result.items if item.entity_name == "combine_scores")
    assert callee_item.file_path == "backend/services/bias_score.py"
    assert callee_item.start_line == combine_scores_chunk.start_line
    assert callee_item.end_line == combine_scores_chunk.end_line


def test_call_chain_retrieval_prioritizes_calls_over_semantic_noise_with_small_top_k(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    (tmp_path / "backend" / "services" / "noise.py").write_text(
        "def noise_one():\n    return 1\n\n"
        "def noise_two():\n    return 2\n\n"
        "def noise_three():\n    return 3\n",
        encoding="utf-8",
    )
    paths.append(tmp_path / "backend" / "services" / "noise.py")

    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class NoisyVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            return [
                to_hit(chunks_by_entity["backend/services/noise.py::noise_one"], 0.99),
                to_hit(chunks_by_entity["backend/services/noise.py::noise_two"], 0.98),
                to_hit(chunks_by_entity["backend/services/noise.py::noise_three"], 0.97),
                to_hit(chunks_by_entity["backend/services/pipeline.py::analyze_article"], 0.90),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    class ChainGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [c.entity_id for c in all_chunks if c.entity_name in entity_names][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            if "backend/services/pipeline.py::analyze_article" not in seed_entity_ids:
                return []
            return [
                GraphEvidence(
                    entity_id="backend/services/bias_engine.py::analyze_bias",
                    entity_kind="Function",
                    entity_name="analyze_bias",
                    file_path="backend/services/bias_engine.py",
                    line_start=3,
                    line_end=8,
                    rank=1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/pipeline.py::analyze_article",
                            "backend/services/bias_engine.py::analyze_bias",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
                GraphEvidence(
                    entity_id="backend/services/bias_score.py::combine_scores",
                    entity_kind="Function",
                    entity_name="combine_scores",
                    file_path="backend/services/bias_score.py",
                    line_start=1,
                    line_end=2,
                    rank=2,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/pipeline.py::analyze_article",
                            "backend/services/bias_engine.py::analyze_bias",
                            "backend/services/bias_score.py::combine_scores",
                        ],
                        relationships=["CALLS", "CALLS"],
                        directions=["outgoing", "outgoing"],
                        depth=2,
                    ),
                ),
            ]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    service = HybridRetrievalService(FakeEmbedding(), NoisyVectorStore(), ChainGraph())

    # With small top_k=4 on a call-chain query, semantic noise must not crowd out
    # direct or transitive outgoing CALLS results, while preserving useful semantic context.
    call_chain_res = service.search(
        repo_url,
        "Trace the execution flow of analyze_article",
        top_k=4,
        graph_depth=2,
    )
    retrieved = [item.entity_name for item in call_chain_res.items]
    assert {"analyze_article", "analyze_bias", "combine_scores"} <= set(retrieved)
    assert "noise_one" in retrieved  # semantic context preserved in remaining slot

    # Normal (non-call-chain) query preserves existing RRF behavior.
    normal_res = service.search(
        repo_url,
        "What does noise_one do?",
        top_k=3,
        graph_depth=1,
    )
    assert [item.entity_name for item in normal_res.items][:2] == ["noise_one", "noise_two"]


def test_direct_vs_transitive_calls_classification_in_multi_hop_chain(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    (tmp_path / "backend" / "services" / "caller.py").write_text(
        "from backend.services.pipeline import analyze_article\n\n"
        "def run_pipeline(raw_text: str) -> dict:\n"
        "    return analyze_article(raw_text)\n",
        encoding="utf-8",
    )
    paths.append(tmp_path / "backend" / "services" / "caller.py")

    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class MultiHopVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            return [
                to_hit(chunks_by_entity["backend/services/pipeline.py::analyze_article"], 0.95),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    class MultiHopGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return ["backend/services/pipeline.py::analyze_article"]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            if "backend/services/pipeline.py::analyze_article" not in seed_entity_ids:
                return []
            return [
                # Incoming CALLS edge (depth=1, direction=incoming) -> NOT a direct outgoing call
                GraphEvidence(
                    entity_id="backend/services/caller.py::run_pipeline",
                    entity_kind="Function",
                    entity_name="run_pipeline",
                    file_path="backend/services/caller.py",
                    line_start=3,
                    line_end=4,
                    rank=1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/pipeline.py::analyze_article",
                            "backend/services/caller.py::run_pipeline",
                        ],
                        relationships=["CALLS"],
                        directions=["incoming"],
                        depth=1,
                    ),
                ),
                # Deeper CALLS path A -> B -> C -> D where B is direct (hop 1),
                # C is transitive (hop 2, only in path.entity_ids), and D is transitive (hop 3),
                # without a separate depth-1 GraphEvidence for B or C.
                GraphEvidence(
                    entity_id="backend/services/cleaner.py::clean_article",
                    entity_kind="Function",
                    entity_name="clean_article",
                    file_path="backend/services/cleaner.py",
                    line_start=1,
                    line_end=2,
                    rank=2,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/pipeline.py::analyze_article",
                            "backend/services/bias_engine.py::analyze_bias",
                            "backend/services/bias_score.py::combine_scores",
                            "backend/services/cleaner.py::clean_article",
                        ],
                        relationships=["CALLS", "CALLS", "CALLS"],
                        directions=["outgoing", "outgoing", "outgoing"],
                        depth=3,
                    ),
                ),
            ]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    service = HybridRetrievalService(FakeEmbedding(), MultiHopVectorStore(), MultiHopGraph())
    # Non-call-chain query so filter_graph_evidence keeps both incoming and depth-2 paths,
    # allowing us to inspect direct vs transitive/incoming fusion_score weighting directly.
    res = service.search(
        repo_url,
        "How does analyze_article work?",
        top_k=6,
        graph_depth=2,
    )
    items_by_name = {item.entity_name: item for item in res.items}

    # analyze_bias is at hop 1 (outgoing CALLS) -> has_direct_calls=True -> weight 1.0 / (60 + 2)
    assert abs(items_by_name["analyze_bias"].fusion_score - (1.0 / 62)) < 1e-9
    # combine_scores is at hop 2 (transitive, only in path.entity_ids) -> has_direct_calls=False -> weight 0.5 / (60 + 2)
    assert abs(items_by_name["combine_scores"].fusion_score - (0.5 / 62)) < 1e-9
    # clean_article is at hop 3 (transitive) -> has_direct_calls=False -> weight 0.5 / (60 + 2)
    assert abs(items_by_name["clean_article"].fusion_score - (0.5 / 62)) < 1e-9
    # run_pipeline is incoming CALLS -> has_direct_calls=False -> weight 0.5 / (60 + 1)
    assert abs(items_by_name["run_pipeline"].fusion_score - (0.5 / 61)) < 1e-9


def test_call_chain_uses_authoritative_seeds_and_blocks_unrelated_calls_paths(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    (tmp_path / "backend" / "services" / "unrelated.py").write_text(
        "def unrelated_entry():\n    return unrelated_helper()\n\n"
        "def unrelated_helper():\n    return 42\n",
        encoding="utf-8",
    )
    paths.append(tmp_path / "backend" / "services" / "unrelated.py")

    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class UnrelatedSemanticVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            return [
                to_hit(chunks_by_entity["backend/services/unrelated.py::unrelated_entry"], 0.99),
                to_hit(chunks_by_entity["backend/services/unrelated.py::unrelated_helper"], 0.98),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    class AdversarialGraph:
        def __init__(self):
            self.expand_calls: list[list[str]] = []

        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [c.entity_id for c in all_chunks if c.entity_name in entity_names][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            self.expand_calls.append(list(seed_entity_ids))
            # Even if expand returns many unrelated CALLS paths ahead of the valid path,
            # they must not consume max_graph_evidence or enter priority tier 0.
            noise_paths = [
                GraphEvidence(
                    entity_id=f"backend/services/unrelated.py::noise_{i}",
                    entity_kind="Function",
                    entity_name="unrelated_helper",
                    file_path="backend/services/unrelated.py",
                    line_start=4,
                    line_end=5,
                    rank=i + 1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/unrelated.py::unrelated_entry",
                            "backend/services/unrelated.py::unrelated_helper",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                )
                for i in range(15)
            ]
            # Also include an incoming CALLS path on the authoritative seed, which must not
            # be promoted on a normal outgoing call-chain query.
            incoming_path = GraphEvidence(
                entity_id="backend/services/cleaner.py::clean_article",
                entity_kind="Function",
                entity_name="clean_article",
                file_path="backend/services/cleaner.py",
                line_start=1,
                line_end=2,
                rank=16,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "backend/services/pipeline.py::analyze_article",
                        "backend/services/cleaner.py::clean_article",
                    ],
                    relationships=["CALLS"],
                    directions=["incoming"],
                    depth=1,
                ),
            )
            direct_outgoing = GraphEvidence(
                entity_id="backend/services/bias_engine.py::analyze_bias",
                entity_kind="Function",
                entity_name="analyze_bias",
                file_path="backend/services/bias_engine.py",
                line_start=3,
                line_end=8,
                rank=17,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "backend/services/pipeline.py::analyze_article",
                        "backend/services/bias_engine.py::analyze_bias",
                    ],
                    relationships=["CALLS"],
                    directions=["outgoing"],
                    depth=1,
                ),
            )
            multihop_outgoing = GraphEvidence(
                entity_id="backend/services/bias_score.py::combine_scores",
                entity_kind="Function",
                entity_name="combine_scores",
                file_path="backend/services/bias_score.py",
                line_start=1,
                line_end=2,
                rank=18,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "backend/services/pipeline.py::analyze_article",
                        "backend/services/bias_engine.py::analyze_bias",
                        "backend/services/bias_score.py::combine_scores",
                    ],
                    relationships=["CALLS", "CALLS"],
                    directions=["outgoing", "outgoing"],
                    depth=2,
                ),
            )
            return [*noise_paths, incoming_path, direct_outgoing, multihop_outgoing]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    graph = AdversarialGraph()
    service = HybridRetrievalService(FakeEmbedding(), UnrelatedSemanticVectorStore(), graph)

    res = service.search(
        repo_url,
        "Trace the call chain of analyze_article",
        top_k=4,
        graph_depth=2,
    )

    assert graph.expand_calls == [["backend/services/pipeline.py::analyze_article"]]
    assert [item.entity_name for item in res.items[:3]] == [
        "analyze_article",
        "analyze_bias",
        "combine_scores",
    ]
    assert all(
        ev.path.entity_ids[0] == "backend/services/pipeline.py::analyze_article"
        and all(direction == "outgoing" for direction in ev.path.directions)
        for ev in res.graph_evidence
    )


def test_caller_query_prioritizes_incoming_calls_paths(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class CallerVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            return [
                to_hit(chunks_by_entity["backend/services/cleaner.py::clean_article"], 0.99),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    class CallerGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [c.entity_id for c in all_chunks if c.entity_name in entity_names][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            assert depth >= 2
            assert seed_entity_ids == ["backend/services/bias_engine.py::analyze_bias"]
            return [
                GraphEvidence(
                    entity_id="backend/services/bias_score.py::combine_scores",
                    entity_kind="Function",
                    entity_name="combine_scores",
                    file_path="backend/services/bias_score.py",
                    line_start=1,
                    line_end=2,
                    rank=1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/bias_engine.py::analyze_bias",
                            "backend/services/bias_score.py::combine_scores",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                ),
                GraphEvidence(
                    entity_id="backend/services/pipeline.py::analyze_article",
                    entity_kind="Function",
                    entity_name="analyze_article",
                    file_path="backend/services/pipeline.py",
                    line_start=4,
                    line_end=6,
                    rank=2,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/bias_engine.py::analyze_bias",
                            "backend/services/pipeline.py::analyze_article",
                        ],
                        relationships=["CALLS"],
                        directions=["incoming"],
                        depth=1,
                    ),
                ),
            ]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    query = "Who calls analyze_bias?"
    assert is_call_chain_query(query)

    service = HybridRetrievalService(FakeEmbedding(), CallerVectorStore(), CallerGraph())
    res = service.search(repo_url, query, top_k=3, graph_depth=1)

    assert [item.entity_name for item in res.items[:2]] == ["analyze_bias", "analyze_article"]
    assert len(res.graph_evidence) == 1
    assert res.graph_evidence[0].path.directions == ["incoming"]
    assert res.graph_evidence[0].entity_name == "analyze_article"
    assert res.graph_evidence[0].path.entity_ids == [
        "backend/services/bias_engine.py::analyze_bias",
        "backend/services/pipeline.py::analyze_article",
    ]


def test_call_chain_falls_back_to_semantic_seeds_and_semantic_results_when_no_exact_seed(
    tmp_path: Path,
):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class SemanticOnlyVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            return [
                to_hit(chunks_by_entity["backend/services/pipeline.py::analyze_article"], 0.95),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return []

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    class FallbackGraph:
        def __init__(self, return_evidence: bool):
            self.return_evidence = return_evidence
            self.expand_calls: list[list[str]] = []

        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return []

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            self.expand_calls.append(list(seed_entity_ids))
            if not self.return_evidence:
                return []
            return [
                GraphEvidence(
                    entity_id="backend/services/bias_engine.py::analyze_bias",
                    entity_kind="Function",
                    entity_name="analyze_bias",
                    file_path="backend/services/bias_engine.py",
                    line_start=3,
                    line_end=8,
                    rank=1,
                    path=RetrievalGraphPath(
                        entity_ids=[
                            "backend/services/pipeline.py::analyze_article",
                            "backend/services/bias_engine.py::analyze_bias",
                        ],
                        relationships=["CALLS"],
                        directions=["outgoing"],
                        depth=1,
                    ),
                )
            ]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    # 1. No exact/name seed -> semantic seed used for expansion
    graph_with_evidence = FallbackGraph(return_evidence=True)
    service_with_evidence = HybridRetrievalService(
        FakeEmbedding(), SemanticOnlyVectorStore(), graph_with_evidence
    )
    res_with_evidence = service_with_evidence.search(
        repo_url,
        "Trace the execution flow",
        top_k=3,
        graph_depth=2,
    )
    assert graph_with_evidence.expand_calls == [["backend/services/pipeline.py::analyze_article"]]
    assert [item.entity_name for item in res_with_evidence.items[:2]] == [
        "analyze_article",
        "analyze_bias",
    ]

    # 2. No graph evidence available -> semantic results still returned
    graph_empty = FallbackGraph(return_evidence=False)
    service_empty = HybridRetrievalService(FakeEmbedding(), SemanticOnlyVectorStore(), graph_empty)
    res_empty = service_empty.search(
        repo_url,
        "Trace the execution flow",
        top_k=3,
        graph_depth=2,
    )
    assert [item.entity_name for item in res_empty.items] == ["analyze_article"]
    assert res_empty.graph_evidence == []


def test_caller_query_with_only_outgoing_calls_returns_no_graph_evidence():
    outgoing_only = [
        GraphEvidence(
            entity_id="backend/services/bias_score.py::combine_scores",
            entity_kind="Function",
            entity_name="combine_scores",
            file_path="backend/services/bias_score.py",
            line_start=1,
            line_end=2,
            rank=1,
            path=RetrievalGraphPath(
                entity_ids=[
                    "backend/services/bias_engine.py::analyze_bias",
                    "backend/services/bias_score.py::combine_scores",
                ],
                relationships=["CALLS"],
                directions=["outgoing"],
                depth=1,
            ),
        )
    ]

    assert filter_graph_evidence(outgoing_only, "Who calls analyze_bias?") == []


def test_caller_query_retains_multi_hop_incoming_path_and_blocks_leak_to_outgoing(
    tmp_path: Path,
):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class MultiHopVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            return [
                to_hit(chunks_by_entity["backend/services/cleaner.py::clean_article"], 0.99),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    incoming_multi_hop = GraphEvidence(
        entity_id="backend/services/compare.py::compare_two_articles",
        entity_kind="Function",
        entity_name="compare_two_articles",
        file_path="backend/services/compare.py",
        line_start=10,
        line_end=15,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=[
                "backend/services/bias_engine.py::analyze_bias",
                "backend/services/compare.py::compare_articles",
                "backend/services/compare.py::compare_two_articles",
            ],
            relationships=["CALLS", "CALLS"],
            directions=["incoming", "incoming"],
            depth=2,
        ),
    )
    empty_path_evidence = GraphEvidence(
        entity_id="backend/services/bias_engine.py::analyze_bias",
        entity_kind="Function",
        entity_name="analyze_bias",
        file_path="backend/services/bias_engine.py",
        line_start=3,
        line_end=8,
        rank=2,
        path=RetrievalGraphPath(
            entity_ids=[],
            relationships=[],
            directions=[],
            depth=1,
        ),
    )

    outgoing_evidence = GraphEvidence(
        entity_id="backend/services/bias_score.py::combine_scores",
        entity_kind="Function",
        entity_name="combine_scores",
        file_path="backend/services/bias_score.py",
        line_start=1,
        line_end=2,
        rank=3,
        path=RetrievalGraphPath(
            entity_ids=[
                "backend/services/bias_engine.py::analyze_bias",
                "backend/services/bias_score.py::combine_scores",
            ],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )

    class MultiHopGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [c.entity_id for c in all_chunks if c.entity_name in entity_names][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            return [incoming_multi_hop, empty_path_evidence, outgoing_evidence]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    service = HybridRetrievalService(FakeEmbedding(), MultiHopVectorStore(), MultiHopGraph())

    caller_res = service.search(repo_url, "Who calls analyze_bias?", top_k=3, graph_depth=2)
    assert len(caller_res.graph_evidence) == 1
    assert caller_res.graph_evidence[0].path.entity_ids == [
        "backend/services/bias_engine.py::analyze_bias",
        "backend/services/compare.py::compare_articles",
        "backend/services/compare.py::compare_two_articles",
    ]
    assert caller_res.graph_evidence[0].path.relationships == ["CALLS", "CALLS"]
    assert caller_res.graph_evidence[0].path.directions == ["incoming", "incoming"]

    outgoing_res = service.search(repo_url, "Trace analyze_bias execution flow", top_k=3, graph_depth=2)
    assert len(outgoing_res.graph_evidence) == 1
    assert outgoing_res.graph_evidence[0].path.directions == ["outgoing"]
    assert outgoing_res.graph_evidence[0].entity_id == "backend/services/bias_score.py::combine_scores"


@pytest.mark.parametrize(
    "query",
    [
        "Who calls analyze_bias?",
        "Who directly calls analyze_bias?",
        "Who directly and indirectly calls analyze_bias?",
        "Who directly and indirectly calls analyze_bias? Show complete CALLS paths.",
        "What calls this function?",
        "Who are the callers of this function?",
        "What is this function called by?",
    ],
)
def test_caller_query_detection_with_intervening_modifiers(query: str):
    assert _CALLERS_QUERY_RE.search(query) is not None
    assert is_call_chain_query(query) is True


def test_modified_caller_query_excludes_semantic_seeds_and_outgoing_paths(tmp_path: Path):
    paths = _write_sample_repo(tmp_path)
    parser = PythonParser()
    chunker = CodeChunker()
    repo_url = "https://example.com/org/sample-repo.git"
    all_chunks = []
    for path in paths:
        summary = parser.parse(path, base_dir=tmp_path)
        all_chunks.extend(chunker.chunk_source_file(repo_url, tmp_path, summary))
    chunks_by_entity = {c.entity_id: c for c in all_chunks}

    def to_hit(chunk, score=0.0):
        return VectorHit(
            point_id=chunk.chunk_id,
            score=score,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )

    class ModifiedCallerVectorStore:
        def search(self, repository_key, vector, top_k, score_threshold):
            # Semantic search returns analyze_article, which must not leak into caller seed_ids
            return [
                to_hit(chunks_by_entity["backend/services/pipeline.py::analyze_article"], 0.99),
            ][:top_k]

        def get_chunks_for_entity_names(self, repository_key, entity_names, limit=100):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_name in entity_names
            ][:limit]

        def get_chunks_for_entities(self, repository_key, entity_ids, limit=500):
            return [
                to_hit(c)
                for c in all_chunks
                if c.repository_id == repository_key and c.entity_id in entity_ids
            ][:limit]

    outgoing_paths = [
        GraphEvidence(
            entity_id=f"backend/services/out_{idx}.py::helper_{idx}",
            entity_kind="Function",
            entity_name=f"helper_{idx}",
            file_path=f"backend/services/out_{idx}.py",
            line_start=1,
            line_end=2,
            rank=idx + 1,
            path=RetrievalGraphPath(
                entity_ids=[
                    "backend/services/bias_engine.py::analyze_bias",
                    f"backend/services/out_{idx}.py::helper_{idx}",
                ],
                relationships=["CALLS"],
                directions=["outgoing"],
                depth=1,
            ),
        )
        for idx in range(13)
    ]
    incoming_direct = GraphEvidence(
        entity_id="backend/services/pipeline.py::analyze_article",
        entity_kind="Function",
        entity_name="analyze_article",
        file_path="backend/services/pipeline.py",
        line_start=4,
        line_end=6,
        rank=14,
        path=RetrievalGraphPath(
            entity_ids=[
                "backend/services/bias_engine.py::analyze_bias",
                "backend/services/pipeline.py::analyze_article",
            ],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    incoming_multi_hop = GraphEvidence(
        entity_id="backend/services/compare.py::compare_two_articles",
        entity_kind="Function",
        entity_name="compare_two_articles",
        file_path="backend/services/compare.py",
        line_start=10,
        line_end=15,
        rank=15,
        path=RetrievalGraphPath(
            entity_ids=[
                "backend/services/bias_engine.py::analyze_bias",
                "backend/services/compare.py::compare_articles",
                "backend/services/compare.py::compare_two_articles",
            ],
            relationships=["CALLS", "CALLS"],
            directions=["incoming", "incoming"],
            depth=2,
        ),
    )

    class ModifiedCallerGraph:
        def __init__(self):
            self.expand_seeds: list[list[str]] = []

        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [c.entity_id for c in all_chunks if c.entity_name in entity_names][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            self.expand_seeds.append(list(seed_entity_ids))
            return [*outgoing_paths, incoming_direct, incoming_multi_hop]

    class FakeEmbedding:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    graph = ModifiedCallerGraph()
    service = HybridRetrievalService(FakeEmbedding(), ModifiedCallerVectorStore(), graph)

    query = "Who directly and indirectly calls analyze_bias? Show complete CALLS paths."
    res = service.search(repo_url, query, top_k=6, graph_depth=2)

    assert graph.expand_seeds == [["backend/services/bias_engine.py::analyze_bias"]]
    assert len(res.graph_evidence) == 2
    assert all(
        ev.path.directions and all(d == "incoming" for d in ev.path.directions)
        for ev in res.graph_evidence
    )
    assert [ev.path.entity_ids for ev in res.graph_evidence] == [
        [
            "backend/services/bias_engine.py::analyze_bias",
            "backend/services/pipeline.py::analyze_article",
        ],
        [
            "backend/services/bias_engine.py::analyze_bias",
            "backend/services/compare.py::compare_articles",
            "backend/services/compare.py::compare_two_articles",
        ],
    ]

    outgoing_res = service.search(repo_url, "Trace analyze_bias execution flow", top_k=6, graph_depth=2)
    assert len(outgoing_res.graph_evidence) == 13
    assert all(
        ev.path.directions == ["outgoing"] for ev in outgoing_res.graph_evidence
    )
