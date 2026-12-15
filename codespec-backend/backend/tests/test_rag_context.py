from app.core.retrieval.context import build_rag_context
from app.models.retrieval import ContextItem, GraphEvidence, HybridRetrievalResponse, RetrievalGraphPath


def test_context_deduplicates_chunks_and_preserves_sources():
    duplicate = ContextItem(
        chunk_id="chunk-1",
        repository_id="repo",
        file_path="src/a.py",
        entity_id="src/a.py::A",
        entity_name="A",
        entity_type="class",
        language="python",
        start_line=1,
        end_line=3,
        text="class A: pass",
        fusion_score=0.2,
        fusion_rank=1,
    )
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query",
        items=[duplicate, duplicate.model_copy()],
        graph_evidence=[],
        truncated=False,
    )

    context = build_rag_context(retrieval, "Where is A?", 1000)

    assert context.count("[SOURCE") == 1
    assert "src/a.py:1-3" in context
    assert "Symbol: A" in context


def test_context_reports_missing_evidence():
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query",
        items=[],
        graph_evidence=[],
        truncated=False,
    )

    context = build_rag_context(retrieval, "Does absent exist?", 1000)

    assert "No relevant code chunks" in context
    assert "insufficient" in context


def test_context_formats_graph_relationship():
    evidence = GraphEvidence(
        entity_id="src/b.py::b",
        entity_kind="Function",
        entity_name="b",
        file_path="src/b.py",
        line_start=5,
        line_end=7,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::a", "src/b.py::b"],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query",
        items=[],
        graph_evidence=[evidence],
        truncated=False,
    )

    context = build_rag_context(retrieval, "What calls b?", 1000)

    assert "Neo4j relationships" in context
    assert "CALLS" in context
    assert "src/b.py:5-7" in context
