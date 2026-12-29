"""Regression tests for LLM execution-flow explanation grounding rules and chat route handling."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.api.routes.chat import router as chat_router
from app.core.llm.ollama import OllamaGenerationResult
from app.core.llm.prompts import (
    CODESPEC_SYSTEM_PROMPT,
    EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT,
)
from app.core.repository_identity import repository_id
from app.core.retrieval.context import format_execution_flow_report
from app.models.retrieval import (
    ContextItem,
    GraphEvidence,
    HybridRetrievalResponse,
    RetrievalGraphPath,
)


REPO_URL = "https://github.com/Vins01-07/CodespecAI.git"


def _item(file_path: str, name: str, text: str = "") -> ContextItem:
    return ContextItem(
        chunk_id=f"{file_path}::{name}",
        repository_id=repository_id(REPO_URL),
        file_path=file_path,
        entity_id=f"{file_path}::{name}",
        entity_name=name,
        entity_type="function",
        language="python",
        start_line=1,
        end_line=20,
        text=text or f"def {name}(): pass",
        fusion_score=0.5,
        fusion_rank=1,
    )


def _calls_ev(entity_ids: list[str], direction: str = "outgoing", rank: int = 1) -> GraphEvidence:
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
            directions=[direction] * hops,
            depth=hops,
        ),
    )


def _post_chat(retrieval: HybridRetrievalResponse, question: str) -> tuple[dict, dict]:
    captured: dict = {}

    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            captured["system_prompt"] = system_prompt
            captured["user_prompt"] = user_prompt
            return OllamaGenerationResult(
                answer="Grounded narrative explanation.",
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
                json={"repository_url": REPO_URL, "question": question},
            )
            assert resp.status_code == 200
            return resp.json(), captured
    finally:
        test_app.dependency_overrides.clear()


def test_prompts_enforce_sole_authority_direction_and_no_invention():
    for prompt in (CODESPEC_SYSTEM_PROMPT, EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT):
        lower = prompt.lower()
        assert "sole authority" in lower
        assert "never reverse caller/callee direction" in lower
        assert "sequential execution order" in lower
        assert "direct calls (hop 1)" in lower
        assert "second-level calls (hop 2)" in lower
        assert "ingest_full_repo" in prompt
        assert "execution flow is partial" in lower
        assert "exact source file paths" in lower
        assert "unsupported descriptions" in lower


def test_reversed_incoming_calls_never_enter_outgoing_execution_flow_report():
    api = "codespec-backend/backend/app/api/routes/repos.py::index_repository"
    task = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    svc = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::index_repository"

    # Outgoing path A -> B and reversed incoming path B <- A (must NOT be emitted as B -> A)
    evidence = [
        _calls_ev([api, task], direction="outgoing", rank=1),
        _calls_ev([task, api], direction="incoming", rank=2),
        _calls_ev([api, task, svc], direction="outgoing", rank=3),
    ]

    report = format_execution_flow_report("Trace the execution flow of index_repository", evidence)

    assert f"- {api} -> {task}" in report
    assert f"- {api} -> {task} -> {svc}" in report
    assert f"{task} -> {api}" not in report
    assert "- Hop 1: 1" in report
    assert "- Hop 2: 1" in report
    assert "- Total: 2" in report


def test_missing_graph_evidence_and_no_items_returns_insufficient_evidence():
    empty_retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-empty",
        items=[],
        graph_evidence=[],
        truncated=False,
    )

    body, captured = _post_chat(
        empty_retrieval,
        "Trace the execution flow of ingest_full_repo",
    )

    assert "Information is insufficient" in body["answer"]
    assert "ingest_full_repo" not in body["answer"]
    assert captured == {}


def test_truncated_retrieval_flags_partial_execution_flow_in_report_and_prompt():
    api = "codespec-backend/backend/app/api/routes/repos.py::index_repository"
    task = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    # 1. Source-chunk truncation alone (retrieval.truncated=True with 1 graph path < cap)
    # must NOT falsely mark the deterministic CALLS listing as partial.
    chunk_only_retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-chunk-trunc",
        items=[_item("codespec-backend/backend/app/api/routes/repos.py", "index_repository")],
        graph_evidence=[_calls_ev([api, task], direction="outgoing", rank=1)],
        truncated=True,
    )
    chunk_body, chunk_captured = _post_chat(
        chunk_only_retrieval,
        "Trace the execution flow of index_repository",
    )
    assert "Evidence was truncated to fit context limits" not in chunk_body["answer"]
    assert "Some source snippets were omitted or truncated" in chunk_captured["user_prompt"]

    # 2. Genuine graph-path truncation (hitting call_chain_max_graph_evidence)
    # MUST still flag partial execution flow in both report and prompt.
    from app.core.retrieval.service import CALL_CHAIN_MAX_GRAPH_EVIDENCE

    capped_evidence = [
        _calls_ev([api, f"codespec-backend/backend/app/workers/tasks.py::fn_{i}"], direction="outgoing", rank=i + 1)
        for i in range(CALL_CHAIN_MAX_GRAPH_EVIDENCE)
    ]
    graph_trunc_retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-graph-trunc",
        items=[_item("codespec-backend/backend/app/api/routes/repos.py", "index_repository")],
        graph_evidence=capped_evidence,
        truncated=False,
    )
    body, captured = _post_chat(
        graph_trunc_retrieval,
        "Trace the execution flow of index_repository",
    )
    assert "Evidence was truncated to fit context limits; the counts and path listing above are partial." in body["answer"]
    assert "explicitly state that this execution flow is partial" in captured["user_prompt"]
    assert "Never reverse caller/callee direction" in captured["user_prompt"]


def test_exact_source_paths_and_symbols_preserved_in_report_and_sources():
    api_path = "codespec-backend/backend/app/api/routes/repos.py"
    task_path = "codespec-backend/backend/app/workers/tasks.py"
    indexer_path = "codespec-backend/backend/app/core/vectors/indexer.py"
    api_id = f"{api_path}::index_repository"
    task_id = f"{task_path}::index_repository_task"
    indexer_id = f"{indexer_path}::SemanticIndexer::index_file"

    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-exact",
        items=[_item(api_path, "index_repository")],
        graph_evidence=[
            _calls_ev([api_id, task_id], direction="outgoing", rank=1),
            _calls_ev([api_id, task_id, indexer_id], direction="outgoing", rank=2),
        ],
        truncated=False,
    )

    body, captured = _post_chat(
        retrieval,
        "Trace the execution flow of index_repository",
    )

    assert f"- {api_id} -> {task_id}" in body["answer"]
    assert f"- {api_id} -> {task_id} -> {indexer_id}" in body["answer"]
    assert "ingest_full_repo" not in body["answer"]
    assert "Evidence was truncated" not in body["answer"]
    source_paths = [src["file_path"] for src in body["sources"]]
    assert api_path in source_paths
    assert task_path in source_paths
    assert indexer_path in source_paths
    assert captured["system_prompt"] == EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT


def test_hyphenated_execution_flow_queries_activate_call_chain_and_filtering():
    from app.core.retrieval.filtering import (
        is_call_chain_query,
        should_filter_non_production,
    )

    for query in (
        "Explain the execution-flow of repository indexing",
        "Show the execution_flow from API to Qdrant",
        "Trace the indexing flow for CodespecAI",
        "Explain the ingestion-flow through Neo4j",
    ):
        assert is_call_chain_query(query) is True, query
        assert should_filter_non_production(query) is True, query


def test_execution_flow_report_excludes_test_only_calls_and_preserves_production_paths():
    test_ev = _calls_ev(
        [
            "codespec-backend/backend/tests/test_rag_context.py::test_context_execution_flow_distinguishes_direct_and_second_level_calls",
            "codespec-backend/backend/app/core/retrieval/context.py::build_rag_context",
        ],
        direction="outgoing",
        rank=1,
    )
    prod_ev = _calls_ev(
        [
            "codespec-backend/backend/app/api/routes/repos.py::index_repository",
            "codespec-backend/backend/app/workers/tasks.py::index_repository_task",
        ],
        direction="outgoing",
        rank=2,
    )

    # Test-only evidence produces empty report (no fabricated paths)
    assert format_execution_flow_report("Explain the execution-flow of indexing", [test_ev]) == ""

    # Mixed evidence keeps only outgoing production CALLS paths
    report = format_execution_flow_report(
        "Explain the execution-flow of indexing",
        [test_ev, prod_ev],
    )
    assert "test_context_execution_flow_distinguishes_direct_and_second_level_calls" not in report
    assert "build_rag_context" not in report
    assert "codespec-backend/backend/app/api/routes/repos.py::index_repository -> codespec-backend/backend/app/workers/tasks.py::index_repository_task" in report
    assert "- Hop 1: 1" in report
    assert "- Total: 1" in report


def _post_chat_with_llm_answer(
    retrieval: HybridRetrievalResponse,
    question: str,
    llm_answer: str,
) -> dict:
    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            return OllamaGenerationResult(
                answer=llm_answer,
                complete=True,
                completion_reason="stop",
                eval_count=40,
            )

    test_app = FastAPI()
    test_app.include_router(chat_router, prefix="/api/v1")
    test_app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _FakeRetrieval()
    test_app.dependency_overrides[get_ollama_provider] = lambda: _FakeOllama()
    try:
        with TestClient(test_app) as client:
            resp = client.post(
                "/api/v1/chat/ask",
                json={"repository_url": REPO_URL, "question": question},
            )
            assert resp.status_code == 200
            return resp.json()
    finally:
        test_app.dependency_overrides.clear()


def _indexing_evidence_fixture(truncated: bool = False) -> HybridRetrievalResponse:
    run_pipeline = "codespec-backend/backend/app/workers/tasks.py::_run_pipeline"
    task = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    retry = "codespec-backend/backend/app/workers/tasks.py::_record_retry_or_failure"
    svc = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::index_repository"
    return HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-hallucination",
        items=[_item("codespec-backend/backend/app/workers/tasks.py", "index_repository_task")],
        graph_evidence=[
            _calls_ev([run_pipeline, task], direction="outgoing", rank=1),
            _calls_ev([task, retry], direction="outgoing", rank=2),
            _calls_ev([task, svc], direction="outgoing", rank=3),
            _calls_ev([run_pipeline, task, retry], direction="outgoing", rank=4),
        ],
        truncated=truncated,
    )


def test_validator_rejects_exact_live_hallucinations():
    from app.core.retrieval.context import validate_execution_flow_explanation

    retrieval = _indexing_evidence_fixture()

    ok_rev, v_rev = validate_execution_flow_explanation(
        "index_repository_task -> _run_pipeline handles ingestion.",
        retrieval.graph_evidence,
        retrieval.items,
    )
    assert ok_rev is False
    assert "reversed_edge:index_repository_task->_run_pipeline" in v_rev

    ok_sym, v_sym = validate_execution_flow_explanation(
        "On error it calls _record_retryable_index_error.",
        retrieval.graph_evidence,
        retrieval.items,
    )
    assert ok_sym is False
    assert "invented_symbol:_record_retryable_index_error" in v_sym

    ok_ep, v_ep = validate_execution_flow_explanation(
        "index_repository_task is the primary entry point for indexing.",
        retrieval.graph_evidence,
        retrieval.items,
    )
    assert ok_ep is False
    assert "unsupported_entrypoint:index_repository_task" in v_ep


def test_chat_ask_replaces_hallucinated_explanation_with_verified_deterministic_summary():
    retrieval = _indexing_evidence_fixture(truncated=True)
    hallucinated_answer = (
        "index_repository_task is the primary entry point. "
        "It calls index_repository_task -> _run_pipeline and handles errors with "
        "_record_retryable_index_error."
    )

    body = _post_chat_with_llm_answer(
        retrieval,
        "Explain the execution-flow of repository indexing",
        hallucinated_answer,
    )
    answer = body["answer"]

    assert "primary entry point" not in answer
    assert "_record_retryable_index_error" not in answer
    assert "index_repository_task -> _run_pipeline" not in answer
    assert "API entry-point evidence: Not present in the retrieved outgoing CALLS paths." in answer
    assert "Worker-task evidence:" in answer
    assert "_run_pipeline calls" in answer
    assert "_record_retry_or_failure" in answer
    assert "Partial evidence:" not in answer


def test_deterministic_explanation_separates_api_entrypoint_from_worker_task():
    from app.core.retrieval.context import format_verified_execution_flow_explanation

    api = "codespec-backend/backend/app/api/routes/repos.py::index_repository"
    task = "codespec-backend/backend/app/workers/tasks.py::index_repository_task"
    svc = "codespec-backend/backend/app/core/indexing/service.py::RepositoryIndexingService::index_repository"

    explanation = format_verified_execution_flow_explanation(
        "Trace the execution flow of index_repository",
        [
            _calls_ev([api, task], direction="outgoing", rank=1),
            _calls_ev([api, task, svc], direction="outgoing", rank=2),
        ],
        truncated=False,
    )

    assert f"- API entry-point evidence: {api}." in explanation
    assert f"- Worker-task evidence: {task}." in explanation
    assert f"{api} calls {task}" in explanation
    assert f"{api} calls {task}, which calls {svc}" in explanation
    assert "Partial evidence:" not in explanation
