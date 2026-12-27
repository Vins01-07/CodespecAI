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
    assert "src/b.py (graph-only; line range not in retrieved source)" in context
    assert "5-7" not in context


def test_context_lists_all_direct_callers_and_separates_indirect_callers():
    direct_one = GraphEvidence(
        entity_id="src/a.py::caller_one",
        entity_kind="Function",
        entity_name="caller_one",
        file_path="src/a.py",
        line_start=1,
        line_end=3,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=["src/target.py::target", "src/a.py::caller_one"],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    direct_two = GraphEvidence(
        entity_id="src/c.py::caller_two",
        entity_kind="Function",
        entity_name="caller_two",
        file_path="src/c.py",
        line_start=4,
        line_end=6,
        rank=2,
        path=RetrievalGraphPath(
            entity_ids=["src/target.py::target", "src/c.py::caller_two"],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    retrieval_direct_only = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query-1",
        items=[],
        graph_evidence=[direct_one, direct_two],
        truncated=False,
    )

    direct_ctx = build_rag_context(retrieval_direct_only, "Who calls target?", 4000)
    assert "Direct callers (hop 1): src/a.py::caller_one, src/c.py::caller_two" in direct_ctx
    assert "Indirect callers (hop >= 2): None found in retrieved evidence" in direct_ctx
    assert "Multi-hop incoming CALLS paths:" not in direct_ctx

    indirect_hop = GraphEvidence(
        entity_id="src/d.py::outer_caller",
        entity_kind="Function",
        entity_name="outer_caller",
        file_path="src/d.py",
        line_start=10,
        line_end=15,
        rank=3,
        path=RetrievalGraphPath(
            entity_ids=[
                "src/target.py::target",
                "src/a.py::caller_one",
                "src/d.py::outer_caller",
            ],
            relationships=["CALLS", "CALLS"],
            directions=["incoming", "incoming"],
            depth=2,
        ),
    )
    retrieval_with_indirect = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query-2",
        items=[],
        graph_evidence=[direct_one, direct_two, indirect_hop],
        truncated=False,
    )

    indirect_ctx = build_rag_context(retrieval_with_indirect, "Who calls target?", 4000)
    assert "Direct callers (hop 1): src/a.py::caller_one, src/c.py::caller_two" in indirect_ctx
    assert "Indirect callers (hop >= 2): src/d.py::outer_caller" in indirect_ctx
    assert "src/d.py::outer_caller -> src/a.py::caller_one -> src/target.py::target" in indirect_ctx


def test_context_retains_all_direct_and_indirect_callers_even_with_large_snippets():
    direct_names = [
        "analyze_article",
        "compare_articles",
        "compare_event",
        "run_tests",
        "test_engine",
    ]
    direct_evidence = [
        GraphEvidence(
            entity_id=f"src/{name}.py::{name}",
            entity_kind="Function",
            entity_name=name,
            file_path=f"src/{name}.py",
            line_start=1,
            line_end=5,
            rank=idx + 1,
            path=RetrievalGraphPath(
                entity_ids=["src/bias_engine.py::analyze_bias", f"src/{name}.py::{name}"],
                relationships=["CALLS"],
                directions=["incoming"],
                depth=1,
            ),
        )
        for idx, name in enumerate(direct_names)
    ]
    # Include an unrelated outgoing edge to ensure incoming and outgoing paths are not confused
    outgoing_noise = GraphEvidence(
        entity_id="src/bias_score.py::combine_scores",
        entity_kind="Function",
        entity_name="combine_scores",
        file_path="src/bias_score.py",
        line_start=1,
        line_end=2,
        rank=6,
        path=RetrievalGraphPath(
            entity_ids=["src/bias_engine.py::analyze_bias", "src/bias_score.py::combine_scores"],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )
    indirect_paths = [
        ("compare_articles", "compare_two_articles", 7),
        ("compare_event", "compare_event_bias", 8),
        ("compare_event", "test_event", 9),
    ]
    indirect_evidence = [
        GraphEvidence(
            entity_id=f"src/{outer}.py::{outer}",
            entity_kind="Function",
            entity_name=outer,
            file_path=f"src/{outer}.py",
            line_start=1,
            line_end=5,
            rank=rank,
            path=RetrievalGraphPath(
                entity_ids=[
                    "src/bias_engine.py::analyze_bias",
                    f"src/{mid}.py::{mid}",
                    f"src/{outer}.py::{outer}",
                ],
                relationships=["CALLS", "CALLS"],
                directions=["incoming", "incoming"],
                depth=2,
            ),
        )
        for mid, outer, rank in indirect_paths
    ]
    large_item = ContextItem(
        chunk_id="chunk-large",
        repository_id="repo",
        file_path="src/bias_engine.py",
        entity_id="src/bias_engine.py::analyze_bias",
        entity_name="analyze_bias",
        entity_type="function",
        language="python",
        start_line=1,
        end_line=20,
        text="x" * 1500,
        fusion_score=0.5,
        fusion_rank=1,
    )
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query-callers",
        items=[large_item],
        graph_evidence=[*direct_evidence, outgoing_noise, *indirect_evidence],
        truncated=False,
    )

    context = build_rag_context(retrieval, "Who calls analyze_bias?", 2400)
    for name in direct_names:
        assert f"src/{name}.py::{name}" in context
    assert (
        "src/compare_two_articles.py::compare_two_articles -> "
        "src/compare_articles.py::compare_articles -> "
        "src/bias_engine.py::analyze_bias"
    ) in context
    assert (
        "src/compare_event_bias.py::compare_event_bias -> "
        "src/compare_event.py::compare_event -> "
        "src/bias_engine.py::analyze_bias"
    ) in context
    assert (
        "src/test_event.py::test_event -> "
        "src/compare_event.py::compare_event -> "
        "src/bias_engine.py::analyze_bias"
    ) in context
    assert "combine_scores" not in context.split("Callers summary", 1)[1]


def test_context_execution_flow_distinguishes_direct_and_second_level_calls():
    hop1 = GraphEvidence(
        entity_id="src/b.py::step_one",
        entity_kind="Function",
        entity_name="step_one",
        file_path="src/b.py",
        line_start=1,
        line_end=3,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::entry", "src/b.py::step_one"],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )
    hop2 = GraphEvidence(
        entity_id="src/c.py::step_two",
        entity_kind="Function",
        entity_name="step_two",
        file_path="src/c.py",
        line_start=5,
        line_end=8,
        rank=2,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::entry", "src/b.py::step_one", "src/c.py::step_two"],
            relationships=["CALLS", "CALLS"],
            directions=["outgoing", "outgoing"],
            depth=2,
        ),
    )
    incoming_noise = GraphEvidence(
        entity_id="src/z.py::caller",
        entity_kind="Function",
        entity_name="caller",
        file_path="src/z.py",
        line_start=1,
        line_end=2,
        rank=3,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::entry", "src/z.py::caller"],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query-flow",
        items=[],
        graph_evidence=[hop1, hop2, incoming_noise],
        truncated=False,
    )

    context = build_rag_context(retrieval, "Trace the execution flow of entry", 4000)
    assert "Direct calls (hop 1): src/b.py::step_one" in context
    assert "Second-level / transitive calls (hop >= 2): src/c.py::step_two" in context
    assert "src/a.py::entry -> src/b.py::step_one -> src/c.py::step_two" in context
    assert "src/z.py::caller" not in context.split("Execution-flow summary", 1)[1]


def test_context_prefers_source_snippet_line_numbers_over_conflicting_graph_metadata():
    source_item = ContextItem(
        chunk_id="chunk-b",
        repository_id="repo",
        file_path="src/b.py",
        entity_id="src/b.py::b",
        entity_name="b",
        entity_type="function",
        language="python",
        start_line=10,
        end_line=15,
        text="def b():\n    return 1",
        fusion_score=0.5,
        fusion_rank=1,
    )
    conflicting_evidence = GraphEvidence(
        entity_id="src/b.py::b",
        entity_kind="Function",
        entity_name="b",
        file_path="src/b.py",
        line_start=99,
        line_end=105,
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
        query_id="query-lines",
        items=[source_item],
        graph_evidence=[conflicting_evidence],
        truncated=False,
    )

    context = build_rag_context(retrieval, "Trace a -> b", 4000)
    assert "src/b.py:10-15" in context
    assert "99-105" not in context


def test_context_tight_max_chars_preserves_calls_summary_and_never_exceeds_limit():
    ev_high = GraphEvidence(
        entity_id="src/b.py::caller_high",
        entity_kind="Function",
        entity_name="caller_high",
        file_path="src/b.py",
        line_start=1,
        line_end=5,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::target", "src/b.py::caller_high"],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    ev_low = GraphEvidence(
        entity_id="src/c.py::caller_low",
        entity_kind="Function",
        entity_name="caller_low",
        file_path="src/c.py",
        line_start=1,
        line_end=5,
        rank=2,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::target", "src/c.py::caller_low"],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query-tight",
        items=[],
        graph_evidence=[ev_high, ev_low],
        truncated=False,
    )

    # Budget is too tight for both graph relationship lines + both callers in summary,
    # so lower-priority graph evidence is truncated first and the remaining CALLS summary fits.
    full_two_ctx = build_rag_context(retrieval, "Who calls target?", 5000)
    tight_budget = len(full_two_ctx.split("Callers summary", 1)[1]) + 140
    tight_ctx = build_rag_context(retrieval, "Who calls target?", tight_budget)

    assert len(tight_ctx) <= tight_budget
    assert "Callers summary from retrieved CALLS graph evidence" in tight_ctx
    assert "src/b.py::caller_high" in tight_ctx


def test_context_three_hop_incoming_distinguishes_indirect_caller_from_intermediate_and_excludes_target():
    three_hop = GraphEvidence(
        entity_id="src/d.py::outer_caller",
        entity_kind="Function",
        entity_name="outer_caller",
        file_path="src/d.py",
        line_start=1,
        line_end=5,
        rank=1,
        path=RetrievalGraphPath(
            entity_ids=[
                "src/a.py::target",
                "src/b.py::direct_mid",
                "src/c.py::intermediate_mid",
                "src/d.py::outer_caller",
            ],
            relationships=["CALLS", "CALLS", "CALLS"],
            directions=["incoming", "incoming", "incoming"],
            depth=3,
        ),
    )
    self_cycle = GraphEvidence(
        entity_id="src/a.py::target",
        entity_kind="Function",
        entity_name="target",
        file_path="src/a.py",
        line_start=1,
        line_end=5,
        rank=2,
        path=RetrievalGraphPath(
            entity_ids=["src/a.py::target", "src/a.py::target"],
            relationships=["CALLS"],
            directions=["incoming"],
            depth=1,
        ),
    )
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="query-3hop",
        items=[],
        graph_evidence=[three_hop, self_cycle],
        truncated=False,
    )

    context = build_rag_context(retrieval, "Who calls target?", 4000)
    summary_section = context.split("Callers summary", 1)[1]
    assert "Direct callers (hop 1): src/b.py::direct_mid" in summary_section
    assert "Indirect callers (hop >= 2): src/d.py::outer_caller" in summary_section
    assert "intermediate_mid" not in summary_section.split("Multi-hop incoming CALLS paths:", 1)[0]
    assert (
        "src/d.py::outer_caller -> src/c.py::intermediate_mid -> "
        "src/b.py::direct_mid -> src/a.py::target"
    ) in summary_section
    assert "Direct callers (hop 1): src/a.py::target" not in summary_section
