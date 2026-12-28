"""Regression tests for explicit missing-symbol detection and anti-hallucination context."""

from __future__ import annotations

import pytest

from app.core.repository_identity import repository_id
from app.core.retrieval.context import build_rag_context_with_evidence
from app.core.retrieval.service import HybridRetrievalService
from app.core.retrieval.symbols import extract_explicit_code_symbols
from app.core.vectors.store import VectorHit


def _hit(repo_url: str, file_path: str, entity_name: str, text: str, score: float = 0.8) -> VectorHit:
    return VectorHit(
        point_id=f"{repo_url}:{file_path}::{entity_name}",
        score=score,
        payload={
            "repository_id": repository_id(repo_url),
            "file_path": file_path,
            "entity_id": f"{file_path}::{entity_name}",
            "entity_name": entity_name,
            "entity_type": "function",
            "language": "python",
            "start_line": 10,
            "end_line": 25,
            "text": text,
        },
    )


class _ScopedVectorStore:
    def __init__(self, hits_by_repo: dict[str, list[VectorHit]]) -> None:
        self.hits_by_repo = hits_by_repo

    def search(self, repo_key: str, vector, top_k: int, score_threshold: float):
        return self.hits_by_repo.get(repo_key, [])[:top_k]

    def get_chunks_for_entity_names(self, repo_key: str, entity_names: list[str], limit: int = 100):
        name_set = set(entity_names)
        return [
            hit
            for hit in self.hits_by_repo.get(repo_key, [])
            if hit.payload.get("entity_name") in name_set
        ][:limit]

    def get_chunks_for_entities(self, repo_key: str, entity_ids: list[str], limit: int = 500):
        id_set = set(entity_ids)
        return [
            hit
            for hit in self.hits_by_repo.get(repo_key, [])
            if hit.payload.get("entity_id") in id_set
        ][:limit]


class _ScopedGraph:
    def __init__(self, entities_by_repo: dict[str, list[str]]) -> None:
        self.entities_by_repo = entities_by_repo

    def find_entities_by_name(self, repo_url: str, entity_names: list[str], limit: int = 50):
        name_set = set(entity_names)
        return [
            eid
            for eid in self.entities_by_repo.get(repo_url, [])
            if eid.rsplit("::", 1)[-1] in name_set
        ][:limit]

    def expand(self, repo_url: str, seed_entity_ids: list[str], depth: int = 1, limit: int = 100):
        return []


class _FakeEmbedding:
    def embed_texts(self, texts: list[str]):
        return [[1.0, 0.0] for _ in texts]


def _make_service() -> tuple[HybridRetrievalService, str, str]:
    repo_a = "https://example.com/org/repo-a.git"
    repo_b = "https://example.com/org/repo-b.git"
    hits = {
        repository_id(repo_a): [
            _hit(repo_a, "backend/services/bias_engine.py", "analyze_bias", "def analyze_bias(): pass"),
            _hit(repo_a, "backend/models/hf_client.py", "_infer_with_pipeline", "def _infer_with_pipeline(): pass"),
        ],
        repository_id(repo_b): [
            _hit(repo_b, "other/service.py", "remote_only_fn", "def remote_only_fn(): pass"),
        ],
    }
    entities = {
        repo_a: [
            "backend/services/bias_engine.py::analyze_bias",
            "backend/models/hf_client.py::_infer_with_pipeline",
        ],
        repo_b: ["other/service.py::remote_only_fn"],
    }
    return (
        HybridRetrievalService(_FakeEmbedding(), _ScopedVectorStore(hits), _ScopedGraph(entities)),
        repo_a,
        repo_b,
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("How does authentication work?", []),
        ("Explain the caching strategy in this repository.", []),
        ("Trace what missing_score_fn calls", ["missing_score_fn"]),
        ("Explain `StripeWebhookHandler` in billing.py", ["StripeWebhookHandler"]),
        ("Compare analyze_bias and unknown_helper", ["analyze_bias", "unknown_helper"]),
        ("What does my_mod.custom_eval() return?", ["custom_eval"]),
    ],
)
def test_extract_explicit_code_symbols(query: str, expected: list[str]):
    assert extract_explicit_code_symbols(query) == expected


def test_nonexistent_symbol_sets_missing_symbols_and_context_notice():
    service, repo_a, _ = _make_service()
    query = "Trace what phantom_score_engine calls and explain its caching TTL."
    res = service.search(repo_a, query, top_k=4, graph_depth=2)

    assert res.missing_symbols == ["phantom_score_engine"]
    built = build_rag_context_with_evidence(res, query, max_chars=8000)
    assert "Missing exact symbol notice" in built.text
    assert "- phantom_score_engine" in built.text
    assert "Do NOT substitute" in built.text


def test_existing_symbol_has_no_missing_symbols():
    service, repo_a, _ = _make_service()
    query = "Explain analyze_bias"
    res = service.search(repo_a, query, top_k=4, graph_depth=1)

    assert res.missing_symbols == []
    built = build_rag_context_with_evidence(res, query, max_chars=8000)
    assert "Missing exact symbol notice" not in built.text


def test_similar_and_case_mismatched_names_are_flagged_missing():
    service, repo_a, _ = _make_service()

    typo_res = service.search(repo_a, "Explain analyze_biass", top_k=4, graph_depth=1)
    assert typo_res.missing_symbols == ["analyze_biass"]

    case_res = service.search(repo_a, "Explain Analyze_Bias", top_k=4, graph_depth=1)
    assert case_res.missing_symbols == ["Analyze_Bias"]


def test_conceptual_question_preserves_semantic_retrieval_without_notice():
    service, repo_a, _ = _make_service()
    query = "How does bias scoring work in this codebase?"
    res = service.search(repo_a, query, top_k=4, graph_depth=1)

    assert res.missing_symbols == []
    assert len(res.items) >= 1
    built = build_rag_context_with_evidence(res, query, max_chars=8000)
    assert "Missing exact symbol notice" not in built.text


def test_missing_symbol_check_respects_repository_isolation():
    service, repo_a, repo_b = _make_service()
    query = "Explain remote_only_fn"

    res_a = service.search(repo_a, query, top_k=4, graph_depth=1)
    assert res_a.missing_symbols == ["remote_only_fn"]

    res_b = service.search(repo_b, query, top_k=4, graph_depth=1)
    assert res_b.missing_symbols == []


def test_multiple_symbol_query_reports_only_missing_symbols():
    service, repo_a, _ = _make_service()
    query = "Compare analyze_bias and nonexistent_aggregator"
    res = service.search(repo_a, query, top_k=4, graph_depth=1)

    assert res.missing_symbols == ["nonexistent_aggregator"]
    assert any(item.entity_name == "analyze_bias" for item in res.items)
    built = build_rag_context_with_evidence(res, query, max_chars=8000)
    assert "- nonexistent_aggregator" in built.text
    assert "- analyze_bias" not in built.text
