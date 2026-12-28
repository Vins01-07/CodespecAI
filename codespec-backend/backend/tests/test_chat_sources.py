"""Regression tests for complete source metadata in /api/v1/chat/ask."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.core.llm.ollama import OllamaGenerationResult
from app.core.repository_identity import repository_id
from app.main import app
from app.models.retrieval import (
    ContextItem,
    GraphEvidence,
    HybridRetrievalResponse,
    RetrievalGraphPath,
)


class _StubRetrieval:
    def __init__(self, responses: dict[str, HybridRetrievalResponse]) -> None:
        self.responses = responses

    def search(
        self,
        repo_url: str,
        query: str,
        top_k: int = 6,
        graph_depth: int = 1,
        max_context_chars: int = 10000,
    ) -> HybridRetrievalResponse:
        return self.responses[repo_url]


class _StubOllama:
    async def generate_result(self, system_prompt: str, user_prompt: str) -> OllamaGenerationResult:
        return OllamaGenerationResult(
            answer="Stub grounded answer.",
            complete=True,
            completion_reason="stop",
            eval_count=12,
        )


def _item(repo_id: str, file_path: str, name: str, start: int = 1, end: int = 10) -> ContextItem:
    return ContextItem(
        chunk_id=f"{repo_id}:{file_path}::{name}",
        repository_id=repo_id,
        file_path=file_path,
        entity_id=f"{file_path}::{name}",
        entity_name=name,
        entity_type="function",
        language="python",
        start_line=start,
        end_line=end,
        text=f"def {name}(): pass",
        fusion_score=0.5,
        fusion_rank=1,
    )


def _ask(responses: dict[str, HybridRetrievalResponse], repo_url: str, question: str) -> dict:
    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _StubRetrieval(responses)
    app.dependency_overrides[get_ollama_provider] = lambda: _StubOllama()
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/chat/ask",
            json={
                "repository_url": repo_url,
                "question": question,
                "top_k": 6,
                "graph_depth": 2,
            },
        )
        assert resp.status_code == 200
        return resp.json()
    finally:
        app.dependency_overrides.clear()


def test_chat_sources_include_intermediate_multi_hop_graph_path_files():
    repo_url = "https://example.com/org/truthlens.git"
    repo_id = repository_id(repo_url)
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q1",
        items=[_item(repo_id, "backend/services/bias_engine.py", "analyze_bias", 68, 120)],
        graph_evidence=[
            GraphEvidence(
                entity_id="backend/routers/compare.py::compare_two_articles",
                entity_kind="Function",
                entity_name="compare_two_articles",
                file_path="backend/routers/compare.py",
                line_start=90,
                line_end=130,
                rank=1,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "backend/services/bias_engine.py::analyze_bias",
                        "backend/services/comparison_engine.py::compare_articles",
                        "backend/routers/compare.py::compare_two_articles",
                    ],
                    relationships=["CALLS", "CALLS"],
                    directions=["incoming", "incoming"],
                    depth=2,
                ),
            )
        ],
        truncated=False,
    )

    body = _ask({repo_url: response}, repo_url, "How does compare_two_articles reach analyze_bias?")
    by_path = {src["file_path"]: src for src in body["sources"]}

    assert list(by_path.keys()) == [
        "backend/services/bias_engine.py",
        "backend/routers/compare.py",
        "backend/services/comparison_engine.py",
    ]
    assert by_path["backend/services/comparison_engine.py"]["symbols"] == ["compare_articles"]
    assert by_path["backend/services/comparison_engine.py"]["start_line"] is None


def test_chat_sources_deduplicate_path_files_and_merge_symbols():
    repo_url = "https://example.com/org/app.git"
    repo_id = repository_id(repo_url)
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q2",
        items=[_item(repo_id, "src/entry.py", "run", 1, 10)],
        graph_evidence=[
            GraphEvidence(
                entity_id="src/api.py::endpoint_a",
                entity_kind="Function",
                entity_name="endpoint_a",
                file_path="src/api.py",
                line_start=10,
                line_end=20,
                rank=1,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "src/entry.py::run",
                        "src/mid.py::step_one",
                        "src/api.py::endpoint_a",
                    ],
                    relationships=["CALLS", "CALLS"],
                    directions=["incoming", "incoming"],
                    depth=2,
                ),
            ),
            GraphEvidence(
                entity_id="src/api.py::endpoint_b",
                entity_kind="Function",
                entity_name="endpoint_b",
                file_path="src/api.py",
                line_start=25,
                line_end=35,
                rank=2,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "src/entry.py::run",
                        "src/mid.py::step_two",
                        "src/api.py::endpoint_b",
                    ],
                    relationships=["CALLS", "CALLS"],
                    directions=["incoming", "incoming"],
                    depth=2,
                ),
            ),
        ],
        truncated=False,
    )

    body = _ask({repo_url: response}, repo_url, "Who calls run?")
    mid_sources = [s for s in body["sources"] if s["file_path"] == "src/mid.py"]
    assert len(mid_sources) == 1
    assert mid_sources[0]["symbols"] == ["step_one", "step_two"]
    # Already-lined entry.py must not gain a duplicate path-only source
    entry_sources = [s for s in body["sources"] if s["file_path"] == "src/entry.py"]
    assert len(entry_sources) == 1
    assert entry_sources[0]["start_line"] == 1


def test_chat_sources_skip_empty_and_malformed_entity_ids():
    repo_url = "https://example.com/org/app.git"
    repo_id = repository_id(repo_url)
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q3",
        items=[],
        graph_evidence=[
            GraphEvidence(
                entity_id="src/api.py::handler",
                entity_kind="Function",
                entity_name="handler",
                file_path="src/api.py",
                line_start=1,
                line_end=5,
                rank=1,
                path=RetrievalGraphPath(
                    entity_ids=["", "   ", "::orphan_symbol", "src/api.py::handler"],
                    relationships=["CALLS"],
                    directions=["incoming"],
                    depth=1,
                ),
            )
        ],
        truncated=False,
    )

    body = _ask({repo_url: response}, repo_url, "Who calls handler?")
    assert [s["file_path"] for s in body["sources"]] == ["src/api.py"]


def test_chat_sources_preserve_repository_isolation():
    repo_a = "https://example.com/org/repo-a.git"
    repo_b = "https://example.com/org/repo-b.git"
    resp_a = HybridRetrievalResponse(
        repository_id=repository_id(repo_a),
        query_id="qa",
        items=[_item(repository_id(repo_a), "alpha/core.py", "run_a")],
        graph_evidence=[],
        truncated=False,
    )
    resp_b = HybridRetrievalResponse(
        repository_id=repository_id(repo_b),
        query_id="qb",
        items=[_item(repository_id(repo_b), "beta/core.py", "run_b")],
        graph_evidence=[],
        truncated=False,
    )

    body_a = _ask({repo_a: resp_a, repo_b: resp_b}, repo_a, "Explain run_a")
    assert [s["file_path"] for s in body_a["sources"]] == ["alpha/core.py"]
    assert "beta/core.py" not in {s["file_path"] for s in body_a["sources"]}
