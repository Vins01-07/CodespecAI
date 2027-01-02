"""Regression tests for CALLS graph retrieval completeness in call-chain mode."""

from __future__ import annotations

from app.core.llm.prompts import CODESPEC_SYSTEM_PROMPT
from app.core.repository_identity import repository_id
from app.core.retrieval.context import build_rag_context_with_evidence
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import CALL_CHAIN_MAX_GRAPH_EVIDENCE, HybridRetrievalService
from app.core.vectors.store import VectorHit


def _hit(repo_url: str, file_path: str, name: str, entity_id: str | None = None, score: float = 0.8) -> VectorHit:
    eid = entity_id or f"{file_path}::{name}"
    return VectorHit(
        point_id=f"{repo_url}:{eid}",
        score=score,
        payload={
            "repository_id": repository_id(repo_url),
            "file_path": file_path,
            "entity_id": eid,
            "entity_name": name,
            "entity_type": "function",
            "language": "python",
            "start_line": 1,
            "end_line": 20,
            "text": f"def {name}(): pass",
        },
    )


class _Embedding:
    def embed_texts(self, texts: list[str]):
        return [[1.0, 0.0] for _ in texts]


class _VectorStore:
    def __init__(self, hits_by_repo: dict[str, list[VectorHit]]) -> None:
        self.hits_by_repo = hits_by_repo

    def search(self, repo_key: str, vector, top_k: int, score_threshold: float):
        return self.hits_by_repo.get(repo_key, [])[:top_k]

    def get_chunks_for_entity_names(self, repo_key: str, entity_names: list[str], limit: int = 100):
        wanted = set(entity_names)
        return [
            h for h in self.hits_by_repo.get(repo_key, []) if h.payload.get("entity_name") in wanted
        ][:limit]

    def get_chunks_for_entities(self, repo_key: str, entity_ids: list[str], limit: int = 500):
        wanted = set(entity_ids)
        return [
            h for h in self.hits_by_repo.get(repo_key, []) if h.payload.get("entity_id") in wanted
        ][:limit]


class _FakeNeo4jSession:
    """Adjacency-list Neo4j mock scoped by repo_url and honoring relationship_types and limit."""

    def __init__(self, entities_by_repo: dict[str, list[str]], edges_by_repo: dict[str, list[dict]]) -> None:
        self.entities_by_repo = entities_by_repo
        self.edges_by_repo = edges_by_repo
        self.queries: list[tuple[str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def run(self, query: str, **kwargs):
        self.queries.append((query, kwargs))
        repo_url = kwargs["repo_url"]
        if "entity_names" in kwargs:
            wanted = set(kwargs["entity_names"])
            return [
                {"entity_id": eid}
                for eid in self.entities_by_repo.get(repo_url, [])
                if eid.rsplit("::", 1)[-1] in wanted
            ][: kwargs["limit"]]
        if "parent_ids" in kwargs:
            parent_ids = set(kwargs["parent_ids"])
            return [
                {"entity_id": eid, "line_start": 1}
                for eid in self.entities_by_repo.get(repo_url, [])
                if eid in parent_ids
                or any(eid.startswith(pid + "::") for pid in parent_ids)
            ][: kwargs["limit"]]
        if "entity_ids" in kwargs:
            wanted = set(kwargs["entity_ids"])
            return [
                {
                    "entity_id": eid,
                    "entity_name": eid.rsplit("::", 1)[-1],
                    "entity_kind": "Function",
                    "file_path": eid.split("::", 1)[0],
                    "line_start": 1,
                    "line_end": 10,
                    "parent_function": None,
                }
                for eid in self.entities_by_repo.get(repo_url, [])
                if eid in wanted
            ]
        source_ids = set(kwargs["source_ids"])
        rel_types = set(kwargs["relationship_types"])
        matched = [
            edge
            for edge in self.edges_by_repo.get(repo_url, [])
            if edge["source_id"] in source_ids and edge["rel_type"] in rel_types
        ]
        return matched[: kwargs["limit"]]


def _edge(source_id: str, entity_id: str, rel_type: str = "CALLS", direction: str = "outgoing") -> dict:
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


def _truthlens_fixture():
    repo_url = "https://github.com/RajDalvi08/Truthlens.git"
    analyze_article = "backend/routers/analyze.py::analyze_article"
    fetch_article = "backend/services/article_fetcher.py::fetch_article"
    clean_article = "backend/services/preprocessing.py::clean_article"
    analyze_bias = "backend/services/bias_engine.py::analyze_bias"
    save_analysis = "backend/services/persistence_service.py::save_analysis"

    fetch_callees = [
        "backend/services/article_fetcher.py::_get_page",
        "backend/services/article_fetcher.py::_create_session",
    ]
    bias_callees = [
        "backend/services/bias_engine.py::analyze_bias::calculate_aggregation",
        "backend/models/linguistic.py::predict",
        "backend/models/sentiment.py::predict",
        "backend/models/framing.py::predict",
        "backend/services/bias_engine.py::generate_bias_bar",
        "backend/services/bias_engine.py::generate_llm_explanation",
        "backend/services/bias_engine.py::generate_explanation",
        "backend/services/bias_engine.py::extract_key_sentences",
        "backend/services/bias_score.py::combine_scores",
        "backend/services/bias_engine.py::extract_bias_indicators",
        "backend/services/bias_engine.py::extract_entities",
        "backend/services/bias_engine.py::has_named_entities",
        "backend/services/bias_engine.py::split_text",
        "backend/services/bias_engine.py::_check_reporting_tone",
    ]
    assert len(bias_callees) == 14

    direct_callees = [fetch_article, clean_article, analyze_bias, save_analysis]
    all_entities = [analyze_article, *direct_callees, *fetch_callees, *bias_callees]

    edges = [
        *(_edge(analyze_article, dst, "CALLS", "outgoing") for dst in direct_callees),
        *(_edge(fetch_article, dst, "CALLS", "outgoing") for dst in fetch_callees),
        *(_edge(analyze_bias, dst, "CALLS", "outgoing") for dst in bias_callees),
        # Non-CALLS noise that must NOT consume call-chain expansion budget
        *(
            _edge(analyze_article, f"backend/imports/mod_{i}.py", "IMPORTS", "outgoing")
            for i in range(25)
        ),
        # Unrelated CALLS edge from another repository node
        _edge("backend/unrelated.py::other", "backend/unrelated.py::helper", "CALLS", "outgoing"),
    ]
    # Incoming edges for caller query verification
    edges.extend([
        _edge(analyze_bias, analyze_article, "CALLS", "incoming"),
        _edge(fetch_article, analyze_article, "CALLS", "incoming"),
    ])

    repo_id = repository_id(repo_url)
    hits = {
        repo_id: [
            _hit(repo_url, eid.split("::", 1)[0], eid.rsplit("::", 1)[-1], entity_id=eid)
            for eid in all_entities
        ]
    }
    return repo_url, analyze_article, direct_callees, fetch_callees, bias_callees, all_entities, edges, hits


def test_truthlens_all_20_outgoing_calls_survive_call_chain_retrieval():
    (
        repo_url,
        analyze_article,
        direct_callees,
        fetch_callees,
        bias_callees,
        all_entities,
        edges,
        hits,
    ) = _truthlens_fixture()

    session = _FakeNeo4jSession({repo_url: all_entities}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), retriever)

    res = service.search(
        repo_url,
        "Trace the execution flow of analyze_article",
        top_k=6,
        graph_depth=2,
        max_context_chars=20000,
    )

    assert len(res.graph_evidence) == 20
    returned_paths = {tuple(ev.path.entity_ids) for ev in res.graph_evidence}

    expected_paths = {
        *((analyze_article, dst) for dst in direct_callees),
        *((analyze_article, "backend/services/article_fetcher.py::fetch_article", dst) for dst in fetch_callees),
        *((analyze_article, "backend/services/bias_engine.py::analyze_bias", dst) for dst in bias_callees),
    }
    assert len(expected_paths) == 20
    assert returned_paths == expected_paths

    # Specifically verify combine_scores and nested calculate_aggregation survive
    assert (
        analyze_article,
        "backend/services/bias_engine.py::analyze_bias",
        "backend/services/bias_score.py::combine_scores",
    ) in returned_paths
    assert (
        analyze_article,
        "backend/services/bias_engine.py::analyze_bias",
        "backend/services/bias_engine.py::analyze_bias::calculate_aggregation",
    ) in returned_paths

    # No non-CALLS or unrelated edges leaked into call-chain retrieval
    assert all(
        ev.path.relationships == ["CALLS"] * ev.path.depth
        and ev.path.directions == ["outgoing"] * ev.path.depth
        for ev in res.graph_evidence
    )
    expand_queries = [kw for _, kw in session.queries if "source_ids" in kw]
    assert expand_queries
    assert all(kw["relationship_types"] == ["CALLS"] for kw in expand_queries)


def test_non_call_chain_retrieval_keeps_existing_graph_evidence_cap():
    (
        repo_url,
        analyze_article,
        _,
        _,
        _,
        all_entities,
        edges,
        hits,
    ) = _truthlens_fixture()

    session = _FakeNeo4jSession({repo_url: all_entities}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), retriever)

    res = service.search(
        repo_url,
        "Summarize analyze_article responsibility",
        top_k=6,
        graph_depth=2,
        max_context_chars=20000,
    )

    assert len(res.graph_evidence) == 12
    assert len(res.graph_evidence) < CALL_CHAIN_MAX_GRAPH_EVIDENCE
    expand_queries = [kw for _, kw in session.queries if "source_ids" in kw]
    assert expand_queries
    assert "IMPORTS" in expand_queries[0]["relationship_types"]


def test_incoming_caller_query_still_works_in_call_chain_mode():
    (
        repo_url,
        analyze_article,
        _,
        _,
        _,
        all_entities,
        edges,
        hits,
    ) = _truthlens_fixture()

    session = _FakeNeo4jSession({repo_url: all_entities}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), retriever)

    res = service.search(
        repo_url,
        "Who calls analyze_bias?",
        top_k=6,
        graph_depth=2,
        max_context_chars=20000,
    )

    assert len(res.graph_evidence) == 1
    assert res.graph_evidence[0].path.entity_ids == [
        "backend/services/bias_engine.py::analyze_bias",
        analyze_article,
    ]
    assert res.graph_evidence[0].path.directions == ["incoming"]


def test_context_preserves_all_20_calls_within_budget_and_reports_truncation_when_tight():
    (
        repo_url,
        _,
        direct_callees,
        fetch_callees,
        bias_callees,
        all_entities,
        edges,
        hits,
    ) = _truthlens_fixture()

    session = _FakeNeo4jSession({repo_url: all_entities}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), retriever)
    question = "Trace the execution flow of analyze_article"
    res = service.search(repo_url, question, top_k=6, graph_depth=2, max_context_chars=20000)

    assert sum(1 for ev in res.graph_evidence if ev.path.depth == 1) == 4
    assert sum(1 for ev in res.graph_evidence if ev.path.depth == 2) == 16
    assert sum(1 for ev in res.graph_evidence if ev.path.depth >= 3) == 0
    assert len(res.graph_evidence) == 20

    full_ctx = build_rag_context_with_evidence(res, question, max_chars=10000)
    summary_section = full_ctx.text.split("Execution-flow summary", 1)[1]
    assert "- Exact retrieved CALLS path counts: hop 1=4; hop 2=16; hop 3+=0; total=20" in summary_section
    for callee in [*direct_callees, *fetch_callees, *bias_callees]:
        assert callee in summary_section
    assert "truncated" not in summary_section.lower()

    tight_budget = 900
    tight_ctx = build_rag_context_with_evidence(res, question, max_chars=tight_budget)
    assert len(tight_ctx.text) <= tight_budget
    assert "truncated" in tight_ctx.text.lower()


def test_execution_flow_prompt_requires_complete_enumeration_without_invention():
    assert "For execution-flow queries, use this exact response structure:" in CODESPEC_SYSTEM_PROMPT
    assert "**EXACT PATH COUNTS**" in CODESPEC_SYSTEM_PROMPT
    assert "- Hop 1: N" in CODESPEC_SYSTEM_PROMPT
    assert "- Hop 2: N" in CODESPEC_SYSTEM_PROMPT
    assert "- Hop 3+: N" in CODESPEC_SYSTEM_PROMPT
    assert "- Total: N" in CODESPEC_SYSTEM_PROMPT
    assert "**HOP 1 — DIRECT CALLS**" in CODESPEC_SYSTEM_PROMPT
    assert "**HOP 2 — SECOND-LEVEL CALLS**" in CODESPEC_SYSTEM_PROMPT
    assert "**HOP 3+ — DEEPER CALLS**" in CODESPEC_SYSTEM_PROMPT
    assert "None found in retrieved evidence" in CODESPEC_SYSTEM_PROMPT
    assert "Copy all four counts exactly from the context's `Exact retrieved CALLS path counts` line" in CODESPEC_SYSTEM_PROMPT
    assert "Never combine Hop 2 and Hop 3+" in CODESPEC_SYSTEM_PROMPT
    assert "Never recalculate or estimate counts" in CODESPEC_SYSTEM_PROMPT
    assert "Enumerate every retrieved path exactly once" in CODESPEC_SYSTEM_PROMPT
    assert "Preserve the original path strings and traversal order within each group" in CODESPEC_SYSTEM_PROMPT
    assert "Do not replace full paths with function-name summaries" in CODESPEC_SYSTEM_PROMPT
    assert "Do not invent paths or infer calls absent from the evidence" in CODESPEC_SYSTEM_PROMPT
    assert "clearly state that the listing is partial" in CODESPEC_SYSTEM_PROMPT
    assert "Do not confuse the number of paths with the number of functions or unique nodes" in CODESPEC_SYSTEM_PROMPT


def test_multihop_incoming_caller_query_labels_direct_and_indirect_callers():
    repo_url = "https://github.com/RajDalvi08/Truthlens.git"
    target = "backend/services/bias_engine.py::analyze_bias"
    direct_caller = "backend/services/compare_service.py::compare_articles"
    indirect_caller = "backend/routers/compare.py::compare_two_articles"
    unrelated_outgoing = "backend/services/bias_score.py::combine_scores"

    all_entities = [target, direct_caller, indirect_caller, unrelated_outgoing]
    edges = [
        _edge(target, direct_caller, "CALLS", "incoming"),
        _edge(direct_caller, indirect_caller, "CALLS", "incoming"),
        # Unrelated outgoing path that must NOT appear in incoming caller results
        _edge(target, unrelated_outgoing, "CALLS", "outgoing"),
    ]
    repo_id = repository_id(repo_url)
    hits = {
        repo_id: [
            _hit(repo_url, eid.split("::", 1)[0], eid.rsplit("::", 1)[-1], entity_id=eid)
            for eid in all_entities
        ]
    }
    session = _FakeNeo4jSession({repo_url: all_entities}, {repo_url: edges})
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), Neo4jGraphRetriever(lambda: session))

    question = "Who directly and indirectly calls analyze_bias?"
    res = service.search(repo_url, question, top_k=6, graph_depth=2, max_context_chars=10000)

    returned_paths = [ev.path.entity_ids for ev in res.graph_evidence]
    assert [target, direct_caller] in returned_paths
    assert [target, direct_caller, indirect_caller] in returned_paths
    assert all(ev.path.directions == ["incoming"] * ev.path.depth for ev in res.graph_evidence)
    assert all(unrelated_outgoing not in path for path in returned_paths)

    ctx = build_rag_context_with_evidence(res, question, max_chars=10000)
    summary = ctx.text.split("Callers summary", 1)[1]
    assert f"Direct callers (hop 1): {direct_caller}" in summary
    assert f"Indirect callers (hop >= 2): {indirect_caller}" in summary
    assert f"{indirect_caller} -> {direct_caller} -> {target}" in summary
    assert unrelated_outgoing not in ctx.text


def test_very_small_context_budget_never_exceeds_limit_or_implies_completeness():
    (
        repo_url,
        _,
        _,
        _,
        _,
        all_entities,
        edges,
        hits,
    ) = _truthlens_fixture()

    session = _FakeNeo4jSession({repo_url: all_entities}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), retriever)
    question = "Trace the execution flow of analyze_article"
    res = service.search(repo_url, question, top_k=6, graph_depth=2, max_context_chars=20000)
    assert len(res.graph_evidence) == 20

    # Budget too small for the normal execution-flow summary, but large enough for a notice
    small_budget = 220
    small_ctx = build_rag_context_with_evidence(res, question, max_chars=small_budget)
    assert len(small_ctx.text) <= small_budget
    assert "truncated" in small_ctx.text.lower()
    assert len(small_ctx.graph_evidence) < len(res.graph_evidence)

    # Tiny budget too small even for the short notice: must still honor max_chars
    # and report omission via BuiltRagContext.graph_evidence count
    tiny_budget = 110
    tiny_ctx = build_rag_context_with_evidence(res, question, max_chars=tiny_budget)
    assert len(tiny_ctx.text) <= tiny_budget
    assert len(tiny_ctx.graph_evidence) == 0
    assert len(tiny_ctx.graph_evidence) < len(res.graph_evidence)


def test_execution_flow_summary_groups_paths_by_depth_and_keeps_exact_counts():
    from app.models.retrieval import GraphEvidence, HybridRetrievalResponse, RetrievalGraphPath

    def _ev(entity_ids: list[str], depth: int, rank: int) -> GraphEvidence:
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
                relationships=["CALLS"] * depth,
                directions=["outgoing"] * depth,
                depth=depth,
            ),
        )

    ev_h1_a = _ev(["a.py::entry", "b.py::step1_a"], depth=1, rank=1)
    ev_h2_a = _ev(["a.py::entry", "b.py::step1_a", "c.py::step2_a"], depth=2, rank=2)
    ev_h3_a = _ev(["a.py::entry", "b.py::step1_a", "c.py::step2_a", "d.py::step3_a"], depth=3, rank=3)
    ev_h1_b = _ev(["a.py::entry", "b.py::step1_b"], depth=1, rank=4)
    ev_h2_b = _ev(["a.py::entry", "b.py::step1_b", "c.py::step2_b"], depth=2, rank=5)
    ev_h4_a = _ev(
        ["a.py::entry", "b.py::step1_b", "c.py::step2_b", "d.py::step3_b", "e.py::step4_a"],
        depth=4,
        rank=6,
    )

    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="depth-groups",
        items=[],
        graph_evidence=[ev_h1_a, ev_h2_a, ev_h3_a, ev_h1_b, ev_h2_b, ev_h4_a],
        truncated=False,
    )
    ctx = build_rag_context_with_evidence(retrieval, "Trace the execution flow of entry", max_chars=4000)

    assert "report hop-1 and hop-2+ paths" not in ctx.text
    assert "- Outgoing CALLS paths in traversal order:" not in ctx.text
    assert "- Exact retrieved CALLS path counts: hop 1=2; hop 2=2; hop 3+=2; total=6" in ctx.text

    hop1_block, rest = ctx.text.split("- Hop 1 CALLS paths:", 1)[1].split("- Hop 2 CALLS paths:", 1)
    hop2_block, hop3_block = rest.split("- Hop 3+ CALLS paths:", 1)

    assert [line.strip() for line in hop1_block.strip().splitlines()] == [
        "* a.py::entry -> b.py::step1_a",
        "* a.py::entry -> b.py::step1_b",
    ]
    assert [line.strip() for line in hop2_block.strip().splitlines()] == [
        "* a.py::entry -> b.py::step1_a -> c.py::step2_a",
        "* a.py::entry -> b.py::step1_b -> c.py::step2_b",
    ]
    assert [line.strip() for line in hop3_block.strip().splitlines()] == [
        "* a.py::entry -> b.py::step1_a -> c.py::step2_a -> d.py::step3_a",
        "* a.py::entry -> b.py::step1_b -> c.py::step2_b -> d.py::step3_b -> e.py::step4_a",
    ]


def test_format_execution_flow_report_handles_empty_groups_and_deduplicates():
    from app.core.retrieval.context import format_execution_flow_report
    from app.models.retrieval import GraphEvidence, RetrievalGraphPath

    def _ev(entity_ids: list[str], depth: int, rank: int) -> GraphEvidence:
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
                relationships=["CALLS"] * depth,
                directions=["outgoing"] * depth,
                depth=depth,
            ),
        )

    ev_h1 = _ev(["a.py::entry", "b.py::step1"], depth=1, rank=1)
    ev_h1_dup = _ev(["a.py::entry", "b.py::step1"], depth=1, rank=2)
    ev_h3 = _ev(["a.py::entry", "b.py::step1", "c.py::step2", "d.py::step3"], depth=3, rank=3)

    report = format_execution_flow_report(
        "Trace the execution flow of entry",
        [ev_h1, ev_h1_dup, ev_h3],
        truncated=True,
    )

    assert "**EXACT PATH COUNTS**" in report
    assert "- Hop 1: 1" in report
    assert "- Hop 2: 0" in report
    assert "- Hop 3+: 1" in report
    assert "- Total: 2" in report
    assert report.count("a.py::entry -> b.py::step1\n") == 1
    assert "**HOP 1 — DIRECT CALLS**\n- a.py::entry -> b.py::step1" in report
    assert "**HOP 2 — SECOND-LEVEL CALLS**\nNone found in retrieved evidence" in report
    assert "**HOP 3+ — DEEPER CALLS**\n- a.py::entry -> b.py::step1 -> c.py::step2 -> d.py::step3" in report
    assert "partial" in report.lower()


def test_chat_ask_prepends_deterministic_report_and_preserves_incomplete_llm_metadata():
    from fastapi.testclient import TestClient

    from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
    from app.core.llm.ollama import OllamaGenerationResult
    from app.main import app
    from app.models.retrieval import ContextItem, GraphEvidence, HybridRetrievalResponse, RetrievalGraphPath

    repo_url = "https://github.com/RajDalvi08/Truthlens.git"
    repo_id = repository_id(repo_url)
    retrieval_response = HybridRetrievalResponse(
        repository_id=repo_id,
        query_id="q-flow",
        items=[
            ContextItem(
                chunk_id="c1",
                repository_id=repo_id,
                file_path="a.py",
                entity_id="a.py::entry",
                entity_name="entry",
                entity_type="function",
                language="python",
                start_line=1,
                end_line=10,
                text="def entry(): step1()",
                fusion_score=0.9,
                fusion_rank=1,
            )
        ],
        graph_evidence=[
            GraphEvidence(
                entity_id="b.py::step1",
                entity_kind="Function",
                entity_name="step1",
                file_path="b.py",
                line_start=1,
                line_end=5,
                rank=1,
                path=RetrievalGraphPath(
                    entity_ids=["a.py::entry", "b.py::step1"],
                    relationships=["CALLS"],
                    directions=["outgoing"],
                    depth=1,
                ),
            ),
            GraphEvidence(
                entity_id="c.py::step2",
                entity_kind="Function",
                entity_name="step2",
                file_path="c.py",
                line_start=1,
                line_end=5,
                rank=2,
                path=RetrievalGraphPath(
                    entity_ids=["a.py::entry", "b.py::step1", "c.py::step2"],
                    relationships=["CALLS", "CALLS"],
                    directions=["outgoing", "outgoing"],
                    depth=2,
                ),
            ),
        ],
        truncated=True,
    )

    captured_prompts: list[str] = []
    captured_system_prompts: list[str] = []

    class _StubRetrieval:
        def search(self, *args, **kwargs):
            return retrieval_response

    class _TruncatedOllama:
        async def generate_result(self, system_prompt: str, user_prompt: str) -> OllamaGenerationResult:
            captured_system_prompts.append(system_prompt)
            captured_prompts.append(user_prompt)
            return OllamaGenerationResult(
                answer="entry invokes step1 which then",
                complete=False,
                completion_reason="length",
                eval_count=1040,
            )

    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _StubRetrieval()
    app.dependency_overrides[get_ollama_provider] = lambda: _TruncatedOllama()
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/chat/ask",
            json={
                "repository_url": repo_url,
                "question": "Trace the execution flow of entry",
                "top_k": 6,
                "graph_depth": 2,
            },
        )
        assert resp.status_code == 200
        raw_utf8 = resp.content.decode("utf-8")
        assert "\u2014" in raw_utf8
        assert "â" not in raw_utf8
        body = resp.json()
        assert body["complete"] is False
        assert body["completion_reason"] == "length"
        assert body["eval_count"] == 1040
        assert body["answer"].count("**EXACT PATH COUNTS**") == 1
        assert "- Hop 1: 1" in body["answer"]
        assert "- Hop 2: 1" in body["answer"]
        assert "- Hop 3+: 0" in body["answer"]
        assert "- Total: 2" in body["answer"]
        assert "**HOP 1 — DIRECT CALLS**\n- a.py::entry -> b.py::step1" in body["answer"]
        assert "**HOP 2 — SECOND-LEVEL CALLS**\n- a.py::entry -> b.py::step1 -> c.py::step2" in body["answer"]
        assert "**HOP 3+ — DEEPER CALLS**\nNone found in retrieved evidence" in body["answer"]
        assert "**EXECUTION FLOW EXPLANATION**\nentry invokes step1 which then" in body["answer"]
        assert "Do NOT output \"EXACT PATH COUNTS\"" in captured_system_prompts[0]
        assert "Do NOT repeat the path list" in captured_prompts[0]

        # Even if an LLM echoes duplicate counts/headings/paths, they are stripped from the explanation
        class _EchoingOllama:
            async def generate_result(self, system_prompt: str, user_prompt: str) -> OllamaGenerationResult:
                return OllamaGenerationResult(
                    answer=(
                        "**EXACT PATH COUNTS**\n"
                        "- Hop 1: 1\n"
                        "- Hop 2: 1\n"
                        "- Hop 3+: 0\n"
                        "- Total: 2\n\n"
                        "**HOP 1 — DIRECT CALLS**\n"
                        "- a.py::entry -> b.py::step1\n\n"
                        "**EXECUTION FLOW EXPLANATION**\n"
                        "entry delegates to step1, which calls step2."
                    ),
                    complete=True,
                    completion_reason="stop",
                    eval_count=80,
                )

        app.dependency_overrides[get_ollama_provider] = lambda: _EchoingOllama()
        echo_resp = client.post(
            "/api/v1/chat/ask",
            json={
                "repository_url": repo_url,
                "question": "Trace the execution flow of entry",
                "top_k": 6,
                "graph_depth": 2,
            },
        )
        assert echo_resp.status_code == 200
        echo_body = echo_resp.json()
        assert echo_body["answer"].count("**EXACT PATH COUNTS**") == 1
        assert echo_body["answer"].count("**HOP 1 — DIRECT CALLS**") == 1
        assert echo_body["answer"].count("a.py::entry -> b.py::step1\n") == 1
        assert "**EXECUTION FLOW EXPLANATION**\nentry delegates to step1, which calls step2." in echo_body["answer"]

        # Non-execution-flow question preserves original direct LLM answer and system prompt
        app.dependency_overrides[get_ollama_provider] = lambda: _TruncatedOllama()
        non_flow = client.post(
            "/api/v1/chat/ask",
            json={
                "repository_url": repo_url,
                "question": "Summarize entry responsibility",
                "top_k": 6,
                "graph_depth": 2,
            },
        )
        assert non_flow.status_code == 200
        assert non_flow.json()["answer"] == "entry invokes step1 which then"
        assert "**EXACT PATH COUNTS**" not in non_flow.json()["answer"]
        assert "For execution-flow queries" in captured_system_prompts[-1]
    finally:
        app.dependency_overrides.clear()
