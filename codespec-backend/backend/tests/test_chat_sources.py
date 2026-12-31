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


def test_chat_sources_deduplicate_same_entities_and_keep_distinct_path_entities():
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
    assert len(mid_sources) == 2
    assert {tuple(source["symbols"]) for source in mid_sources} == {
        ("step_one",),
        ("step_two",),
    }
    assert all(source["origins"] == ["neo4j"] for source in mid_sources)
    # The same entry entity keeps its line range and gains graph provenance.
    entry_sources = [s for s in body["sources"] if s["file_path"] == "src/entry.py"]
    assert len(entry_sources) == 1
    assert entry_sources[0]["start_line"] == 1
    assert entry_sources[0]["origins"] == ["qdrant", "neo4j"]
    assert [
        (item["origin"], item["rank"])
        for item in entry_sources[0]["provenance"]
    ] == [("qdrant", 1), ("neo4j", 1), ("neo4j", 2)]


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


def test_chat_sources_preserve_qdrant_and_neo4j_provenance():
    repo_url = "https://example.com/org/provenance.git"
    repo_id = repository_id(repo_url)
    qdrant_only = ContextItem(
        chunk_id=f"{repo_id}:app/embed.py::embed_texts",
        repository_id=repo_id,
        file_path="app/embed.py",
        entity_id="app/embed.py::embed_texts",
        entity_name="embed_texts",
        entity_type="function",
        language="python",
        start_line=10,
        end_line=40,
        text="def embed_texts(texts): pass",
        semantic_score=0.82,
        fusion_score=0.5,
        fusion_rank=1,
    )
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q-prov",
        items=[qdrant_only],
        graph_evidence=[
            GraphEvidence(
                entity_id="app/store.py::upsert",
                entity_kind="Function",
                entity_name="upsert",
                file_path="app/store.py",
                line_start=50,
                line_end=90,
                rank=2,
                path=RetrievalGraphPath(
                    entity_ids=[
                        "app/api.py::entry",
                        "app/worker.py::run_task",
                        "app/store.py::upsert",
                    ],
                    relationships=["CALLS", "CALLS"],
                    directions=["outgoing", "outgoing"],
                    depth=2,
                ),
            )
        ],
        truncated=False,
    )

    body = _ask({repo_url: response}, repo_url, "How does entry persist vectors?")
    by_path = {s["file_path"]: s for s in body["sources"]}

    # Qdrant-only source
    assert by_path["app/embed.py"]["origins"] == ["qdrant"]
    assert by_path["app/embed.py"]["entity_id"] == "app/embed.py::embed_texts"
    assert by_path["app/embed.py"]["score"] == 0.82
    assert by_path["app/embed.py"]["rank"] == 1
    assert by_path["app/embed.py"]["provenance"] == [
        {
            "origin": "qdrant",
            "entity_id": "app/embed.py::embed_texts",
            "score": 0.82,
            "rank": 1,
        }
    ]
    assert by_path["app/embed.py"]["start_line"] == 10
    assert by_path["app/embed.py"]["end_line"] == 40

    # Neo4j-only terminal source (score remains null, not invented)
    assert by_path["app/store.py"]["origins"] == ["neo4j"]
    assert by_path["app/store.py"]["entity_id"] == "app/store.py::upsert"
    assert by_path["app/store.py"]["score"] is None
    assert by_path["app/store.py"]["rank"] == 2
    assert by_path["app/store.py"]["provenance"] == [
        {
            "origin": "neo4j",
            "entity_id": "app/store.py::upsert",
            "score": None,
            "rank": 2,
        }
    ]

    # Intermediate graph-path sources preserve Neo4j provenance
    assert by_path["app/api.py"]["origins"] == ["neo4j"]
    assert by_path["app/api.py"]["entity_id"] == "app/api.py::entry"
    assert by_path["app/api.py"]["score"] is None
    assert by_path["app/api.py"]["rank"] == 2
    assert by_path["app/worker.py"]["origins"] == ["neo4j"]
    assert by_path["app/worker.py"]["entity_id"] == "app/worker.py::run_task"

    # Backward-compatible top-level response fields preserved
    assert {"answer", "sources", "retrieval", "model", "complete", "completion_reason", "eval_count"} <= set(body.keys())


def test_chat_sources_merge_same_location_qdrant_and_neo4j_origins():
    repo_url = "https://example.com/org/merge.git"
    repo_id = repository_id(repo_url)
    shared_item = ContextItem(
        chunk_id=f"{repo_id}:app/indexer.py::index_file",
        repository_id=repo_id,
        file_path="app/indexer.py",
        entity_id="app/indexer.py::index_file",
        entity_name="index_file",
        entity_type="function",
        language="python",
        start_line=20,
        end_line=60,
        text="def index_file(): pass",
        semantic_score=None,  # Missing score must remain null
        fusion_score=0.4,
        fusion_rank=3,
    )
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q-merge",
        items=[shared_item],
        graph_evidence=[
            GraphEvidence(
                entity_id="app/indexer.py::index_file",
                entity_kind="Function",
                entity_name="index_file",
                file_path="app/indexer.py",
                line_start=20,
                line_end=60,
                rank=1,
                path=RetrievalGraphPath(
                    entity_ids=["app/service.py::run", "app/indexer.py::index_file"],
                    relationships=["CALLS"],
                    directions=["outgoing"],
                    depth=1,
                ),
            )
        ],
        truncated=False,
    )

    body = _ask({repo_url: response}, repo_url, "Explain index_file")
    indexer_sources = [s for s in body["sources"] if s["file_path"] == "app/indexer.py"]
    assert len(indexer_sources) == 1
    src = indexer_sources[0]
    assert src["origins"] == ["qdrant", "neo4j"]
    assert src["symbols"] == ["index_file"]
    assert src["start_line"] == 20
    assert src["end_line"] == 60
    assert src["entity_id"] == "app/indexer.py::index_file"
    assert src["score"] is None
    assert src["rank"] == 3
    assert src["provenance"] == [
        {
            "origin": "qdrant",
            "entity_id": "app/indexer.py::index_file",
            "score": None,
            "rank": 3,
        },
        {
            "origin": "neo4j",
            "entity_id": "app/indexer.py::index_file",
            "score": None,
            "rank": 1,
        },
    ]


def test_chat_sources_keep_distinct_entities_at_identical_locations_and_same_file_paths():
    repo_url = "https://example.com/org/provenance-collision.git"
    repo_id = repository_id(repo_url)
    shared_path = "app/shared.py"
    qdrant_entity = f"{shared_path}::semantic_helper"
    graph_entity = f"{shared_path}::production_entry"
    intermediate_entity = f"{shared_path}::task_history_helper"
    qdrant_item = ContextItem(
        chunk_id=f"{repo_id}:{qdrant_entity}:10",
        repository_id=repo_id,
        file_path=shared_path,
        entity_id=qdrant_entity,
        entity_name="semantic_helper",
        entity_type="function",
        language="python",
        start_line=10,
        end_line=20,
        text="def semantic_helper(): pass",
        semantic_score=0.75,
        fusion_score=0.4,
        fusion_rank=2,
    )
    graph_evidence = GraphEvidence(
        entity_id=graph_entity,
        entity_kind="Function",
        entity_name="production_entry",
        file_path=shared_path,
        line_start=10,
        line_end=20,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=[intermediate_entity, graph_entity],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q-collision",
        items=[qdrant_item],
        graph_evidence=[graph_evidence],
        truncated=False,
    )

    body = _ask({repo_url: response}, repo_url, "Trace production_entry")
    shared_sources = [source for source in body["sources"] if source["file_path"] == shared_path]
    by_entity = {source["entity_id"]: source for source in shared_sources}

    assert set(by_entity) == {qdrant_entity, graph_entity, intermediate_entity}
    assert by_entity[qdrant_entity]["origins"] == ["qdrant"]
    assert by_entity[graph_entity]["origins"] == ["neo4j"]
    assert by_entity[intermediate_entity]["origins"] == ["neo4j"]
    assert by_entity[qdrant_entity]["provenance"][0]["rank"] == 2
    assert by_entity[graph_entity]["provenance"][0]["rank"] == 1
    assert by_entity[intermediate_entity]["provenance"][0]["rank"] == 1


def test_chat_sources_merge_overlapping_and_contained_ranges_with_all_provenance():
    repo_url = "https://example.com/org/source-range-merge.git"
    repo_id = repository_id(repo_url)
    tasks_file = "app/workers/tasks.py"
    task_entity = f"{tasks_file}::index_repository_task"

    def item(file_path: str, symbol: str, start: int, end: int, score: float, rank: int) -> ContextItem:
        return _item(repo_id, file_path, symbol, start, end).model_copy(
            update={"semantic_score": score, "fusion_rank": rank}
        )

    task_ranges = [
        item(tasks_file, "index_repository_task", 455, 517, 0.81, 1),
        item(tasks_file, "index_repository_task", 559, 594, 0.72, 2),
        item(tasks_file, "index_repository_task", 516, 560, 0.65, 3),
        item(tasks_file, "index_repository_task", 455, 594, 0.95, 4),
    ]
    contained_ranges = [
        item(tasks_file, "contained_fn", 100, 110, 0.8, 5),
        item(tasks_file, "contained_fn", 103, 107, 0.7, 6),
    ]
    adjacent_ranges = [
        item(tasks_file, "adjacent_fn", 200, 210, 0.8, 7),
        item(tasks_file, "adjacent_fn", 211, 220, 0.7, 8),
    ]
    separate_ranges = [
        item(tasks_file, "separate_fn", 300, 310, 0.8, 9),
        item(tasks_file, "separate_fn", 312, 320, 0.7, 10),
        item(tasks_file, "different_fn", 300, 310, 0.6, 11),
        item("app/workers/archive.py", "index_repository_task", 455, 594, 0.5, 12),
    ]
    response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q-range-merge",
        items=[
            *task_ranges,
            *contained_ranges,
            *adjacent_ranges,
            *separate_ranges,
        ],
        graph_evidence=[
            GraphEvidence(
                entity_id=task_entity,
                entity_kind="Function",
                entity_name="index_repository_task",
                file_path=tasks_file,
                line_start=455,
                line_end=594,
                rank=13,
                path=RetrievalGraphPath(
                    entity_ids=["app/api.py::submit", task_entity],
                    relationships=["CALLS"],
                    directions=["outgoing"],
                    depth=1,
                ),
            )
        ],
        truncated=False,
    )

    body = _ask(
        {repo_url: response},
        repo_url,
        "Explain source range aggregation.",
    )
    sources = body["sources"]

    task_sources = [source for source in sources if source["entity_id"] == task_entity]
    assert len(task_sources) == 1
    task_source = task_sources[0]
    assert (task_source["start_line"], task_source["end_line"]) == (455, 594)
    assert {
        (provenance["origin"], provenance["rank"], provenance["score"])
        for provenance in task_source["provenance"]
    } == {
        ("qdrant", 1, 0.81),
        ("qdrant", 2, 0.72),
        ("qdrant", 3, 0.65),
        ("qdrant", 4, 0.95),
        ("neo4j", 13, None),
    }

    contained_source = next(
        source for source in sources if source["entity_id"] == f"{tasks_file}::contained_fn"
    )
    assert (contained_source["start_line"], contained_source["end_line"]) == (100, 110)

    adjacent_source = next(
        source for source in sources if source["entity_id"] == f"{tasks_file}::adjacent_fn"
    )
    assert (adjacent_source["start_line"], adjacent_source["end_line"]) == (200, 220)

    separate_fn_sources = [
        source for source in sources if source["entity_id"] == f"{tasks_file}::separate_fn"
    ]
    assert {
        (source["start_line"], source["end_line"]) for source in separate_fn_sources
    } == {(300, 310), (312, 320)}
    assert any(
        source["entity_id"] == f"{tasks_file}::different_fn"
        and (source["start_line"], source["end_line"]) == (300, 310)
        for source in sources
    )
    assert any(
        source["file_path"] == "app/workers/archive.py"
        and source["entity_id"] == "app/workers/archive.py::index_repository_task"
        and (source["start_line"], source["end_line"]) == (455, 594)
        for source in sources
    )
