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


def _post_chat(
    retrieval: HybridRetrievalResponse,
    question: str,
    llm_answer: str = "Grounded narrative explanation.",
) -> tuple[dict, dict]:
    captured: dict = {}

    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            captured["system_prompt"] = system_prompt
            captured["user_prompt"] = user_prompt
            return OllamaGenerationResult(
                answer=llm_answer,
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
    assert "100–150 words" in captured["system_prompt"]
    assert "at most 5 concise bullet points" in captured["system_prompt"]
    assert "100–150 words" in captured["user_prompt"]
    assert "at most 5 concise bullet points" in captured["user_prompt"]
    assert "already present in the deterministic report" in captured["user_prompt"]


def test_strip_duplicate_execution_flow_sections_without_explanation_heading():
    from app.api.routes.chat import _strip_duplicate_execution_flow_sections

    raw = (
        "**EXACT PATH COUNTS**\n"
        "Hop 1: 1\n"
        "Hop 2: 1\n"
        "Hop 3+: 0\n"
        "Total: 2\n\n"
        "### HOP 1 — DIRECT CALLS\n"
        "1. app/api/routes/repos.py::index_repository -> app/workers/tasks.py::index_repository_task\n\n"
        "### HOP 2 — SECOND-LEVEL CALLS\n"
        "- `app/api/routes/repos.py::index_repository -> app/workers/tasks.py::index_repository_task -> app/core/indexing/service.py::index_repository`\n\n"
        "### HOP 3+ — DEEPER CALLS\n"
        "`None found in retrieved evidence.`\n\n"
        "- `app/api/routes/repos.py::index_repository` directly calls `app/workers/tasks.py::index_repository_task` (hop 1).\n"
        "- At hop 2, `app/workers/tasks.py::index_repository_task` calls `app/core/indexing/service.py::index_repository`."
    )

    cleaned = _strip_duplicate_execution_flow_sections(raw)

    assert "EXACT PATH COUNTS" not in cleaned
    assert "HOP 1" not in cleaned
    assert "HOP 2" not in cleaned
    assert "HOP 3+" not in cleaned
    assert "Hop 1: 1" not in cleaned
    assert "Total: 2" not in cleaned
    assert "None found in retrieved evidence" not in cleaned
    assert "app/api/routes/repos.py::index_repository ->" not in cleaned
    assert "directly calls `app/workers/tasks.py::index_repository_task` (hop 1)." in cleaned
    assert "At hop 2, `app/workers/tasks.py::index_repository_task` calls" in cleaned


def test_strip_duplicate_execution_flow_sections_preserves_prose_with_arrow_and_removes_stray_paths():
    from app.api.routes.chat import _strip_duplicate_execution_flow_sections

    raw = (
        "Exact retrieved CALLS path counts: Hop 1: 1, Hop 2: 0, Total: 1\n"
        "a.py::entry -> b.py::step1\n"
        "- The verified flow (`a.py::entry -> b.py::step1`) shows `a.py::entry` calling `b.py::step1` directly.\n"
        "- This prose bullet explains responsibility without repeating the hop listing."
    )

    cleaned = _strip_duplicate_execution_flow_sections(raw)

    assert "Exact retrieved CALLS path counts" not in cleaned
    assert "\na.py::entry -> b.py::step1\n" not in f"\n{cleaned}\n"
    assert "The verified flow (`a.py::entry -> b.py::step1`) shows" in cleaned
    assert "This prose bullet explains responsibility" in cleaned


def test_chat_ask_strips_duplicate_sections_even_without_explanation_heading():
    api_path = "codespec-backend/backend/app/api/routes/repos.py"
    task_path = "codespec-backend/backend/app/workers/tasks.py"
    api_id = f"{api_path}::index_repository"
    task_id = f"{task_path}::index_repository_task"

    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-dup",
        items=[_item(api_path, "index_repository")],
        graph_evidence=[_calls_ev([api_id, task_id], direction="outgoing", rank=1)],
        truncated=False,
    )
    echoed_without_heading = (
        "**EXACT PATH COUNTS**\n"
        "1. Hop 1: 1\n"
        "2. Hop 2: 0\n"
        "3. Hop 3+: 0\n"
        "4. Total: 1\n\n"
        "**HOP 1 — DIRECT CALLS**\n"
        f"- {api_id} -> {task_id}\n\n"
        "**HOP 2 — SECOND-LEVEL CALLS**\n"
        "None found in retrieved evidence\n\n"
        f"- `{api_id}` directly calls `{task_id}` (hop 1)."
    )

    body, _ = _post_chat(
        retrieval,
        "Trace the execution flow of index_repository",
        llm_answer=echoed_without_heading,
    )

    answer = body["answer"]
    report_part, sep, explanation_part = answer.partition("**EXECUTION FLOW EXPLANATION**")
    assert sep == "**EXECUTION FLOW EXPLANATION**"
    assert report_part.count("**EXACT PATH COUNTS**") == 1
    assert report_part.count("**HOP 1 — DIRECT CALLS**") == 1
    assert "**EXACT PATH COUNTS**" not in explanation_part
    assert "**HOP 1 — DIRECT CALLS**" not in explanation_part
    assert "**HOP 2 — SECOND-LEVEL CALLS**" not in explanation_part
    assert f"{api_id} -> {task_id}" not in explanation_part
    assert f"- `{api_id}` directly calls `{task_id}` (hop 1)." in explanation_part


def test_chat_ask_warns_explicitly_when_ollama_generation_is_incomplete():
    api_path = "codespec-backend/backend/app/api/routes/repos.py"
    task_path = "codespec-backend/backend/app/workers/tasks.py"
    api_id = f"{api_path}::index_repository"
    task_id = f"{task_path}::index_repository_task"

    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-incomplete",
        items=[_item(api_path, "index_repository")],
        graph_evidence=[_calls_ev([api_id, task_id], direction="outgoing", rank=1)],
        truncated=False,
    )

    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _IncompleteOllama:
        async def generate_result(self, system_prompt, user_prompt):
            return OllamaGenerationResult(
                answer=f"- `{api_id}` directly calls `{task_id}` (hop 1).",
                complete=False,
                completion_reason="length",
                eval_count=686,
                prompt_eval_count=3410,
            )

    test_app = FastAPI()
    test_app.include_router(chat_router, prefix="/api/v1")
    test_app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _FakeRetrieval()
    test_app.dependency_overrides[get_ollama_provider] = lambda: _IncompleteOllama()
    try:
        with TestClient(test_app) as client:
            resp = client.post(
                "/api/v1/chat/ask",
                json={
                    "repository_url": REPO_URL,
                    "question": "Trace the execution flow of index_repository",
                },
            )
            assert resp.status_code == 200
            body = resp.json()
    finally:
        test_app.dependency_overrides.clear()

    assert body["complete"] is False
    assert body["completion_reason"] == "length"
    assert body["eval_count"] == 686
    assert "**EXACT PATH COUNTS**" in body["answer"]
    assert "truncated before completion" in body["answer"]
    assert "reason: length" in body["answer"]
    assert "eval_count=686" in body["answer"]


def test_validate_execution_flow_rejects_unsupported_deeper_hop_claims():
    from app.core.retrieval.context import validate_execution_flow_explanation

    api = "app/api/routes/repos.py::index_repository"
    task = "app/workers/tasks.py::index_repository_task"
    evidence = [_calls_ev([api, task], direction="outgoing", rank=1)]
    items = [_item("app/api/routes/repos.py", "index_repository")]

    bad_hop2 = f"- At hop 2, `{task}` delegates indexing to the worker pool."
    ok2, v2 = validate_execution_flow_explanation(bad_hop2, evidence, items)
    assert not ok2
    assert "unsupported_hop2_claim" in v2

    bad_hop3 = f"- Deeper calls at hop 3+ persist vectors directly."
    ok3, v3 = validate_execution_flow_explanation(bad_hop3, evidence, items)
    assert not ok3
    assert "unsupported_hop3_plus_claim" in v3

    honest_absence = (
        f"- `{api}` directly calls `{task}` (hop 1).\n"
        "- No hop 2 or hop 3+ calls are present in retrieved evidence."
    )
    ok_honest, v_honest = validate_execution_flow_explanation(honest_absence, evidence, items)
    assert ok_honest, v_honest


def test_validate_execution_flow_supports_source_grounded_tei_and_qdrant_details():
    from app.core.retrieval.context import validate_execution_flow_explanation

    indexer_path = "app/core/vectors/indexer.py"
    tei_path = "app/core/embeddings/service.py"
    store_path = "app/core/vectors/store.py"
    index_file = f"{indexer_path}::SemanticIndexer::index_file"
    embed_texts = f"{tei_path}::TEIEmbeddingProvider::embed_texts"
    upsert = f"{store_path}::QdrantVectorStore::upsert"

    evidence = [
        _calls_ev([index_file, embed_texts], direction="outgoing", rank=1),
        _calls_ev([index_file, upsert], direction="outgoing", rank=2),
    ]
    items = [
        _item(indexer_path, "index_file", "def index_file(self, chunks): vectors = self.embed_texts(chunks); self.upsert(chunks, vectors)"),
        _item(tei_path, "embed_texts", "def embed_texts(self, texts): return self._post_tei(texts)"),
        _item(store_path, "upsert", "def upsert(self, chunks, vectors): return self.client.upsert(points=chunks)"),
    ]

    grounded = (
        f"- `{index_file}` calls `{embed_texts}` to generate embeddings via TEI.\n"
        f"- `{index_file}` calls `{upsert}` to persist vectors in Qdrant."
    )
    ok, violations = validate_execution_flow_explanation(grounded, evidence, items)
    assert ok, violations

    wrong_caller = f"- `{embed_texts}` calls `{upsert}` to persist vectors in Qdrant."
    ok_bad, v_bad = validate_execution_flow_explanation(wrong_caller, evidence, items)
    assert not ok_bad
    assert any("unverified_edge" in v or "unverified_qdrant_caller" in v for v in v_bad)


def test_validate_execution_flow_requires_retrieved_jsx_handler_binding():
    from app.core.retrieval.context import validate_execution_flow_explanation

    entry = "src/Menu.jsx::Menu"
    update = "src/Menu.jsx::updateClock"
    evidence = [_calls_ev([entry, update], direction="outgoing")]
    source = _item(
        "src/Menu.jsx",
        "Menu",
        "function Menu() { return <button onClick={() => updateClock()} />; }",
    )

    supported = "- The onClick handler is bound to updateClock."
    valid, violations = validate_execution_flow_explanation(
        supported, evidence, [source]
    )
    assert valid, violations

    unsupported = "- The onClick handler is bound to navigateTo."
    valid, violations = validate_execution_flow_explanation(
        unsupported, evidence, [source]
    )
    assert not valid
    assert "unsupported_jsx_handler_binding:onClick->navigateTo" in violations

    for unsupported in (
        "- `navigateTo` is the `onClick` handler.",
        "- The JSX uses `onClick={navigateTo}`.",
    ):
        valid, violations = validate_execution_flow_explanation(
            unsupported, evidence, [source]
        )
        assert not valid
        assert any(
            violation.startswith("unsupported_jsx_handler_binding:onClick->")
            for violation in violations
        )


def test_chat_timeout_logs_prompt_sizes_duration_and_retry_reason(caplog):
    import httpx

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
    from app.core.llm.ollama import OllamaTimeout

    entry = "app/Menu.jsx::Menu"
    target = "app/Menu.jsx::updateClock"
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-timeout",
        items=[_item("app/Menu.jsx", "Menu", "function Menu() { return null; }")],
        graph_evidence=[_calls_ev([entry, target], direction="outgoing")],
        truncated=False,
    )

    class _FakeRetrieval:
        def search(self, *args, **kwargs):
            return retrieval

    class _TimedOutOllama:
        async def generate_result(self, system_prompt, user_prompt):
            raise OllamaTimeout("request timed out") from httpx.ReadTimeout("read timeout")

    test_app = FastAPI()
    test_app.include_router(chat_router, prefix="/api/v1")
    test_app.dependency_overrides[get_hybrid_retrieval_service] = lambda: _FakeRetrieval()
    test_app.dependency_overrides[get_ollama_provider] = lambda: _TimedOutOllama()
    try:
        with TestClient(test_app) as client:
            response = client.post(
                "/api/v1/chat/ask",
                json={
                    "repository_url": REPO_URL,
                    "question": "Trace the execution flow of Menu",
                },
            )
    finally:
        test_app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["complete"] is False
    assert body["completion_reason"] == "timeout"
    assert "**EXACT PATH COUNTS**" in body["answer"]
    assert "LLM explanation unavailable because generation timed out" in body["answer"]
    assert "system_chars=" in caplog.text
    assert "context_chars=" in caplog.text
    assert "prompt_chars=" in caplog.text
    assert "duration_ms=" in caplog.text
    assert "timeout_reason=ReadTimeout" in caplog.text
    assert "retry_reason=not_configured" in caplog.text
    assert "eval_count=unavailable" in caplog.text


def test_chat_success_logs_generation_metrics_without_prompt_contents(caplog):
    caplog.set_level("INFO")
    api = "app/api/routes/Menu.jsx::Menu"
    handler = "app/api/routes/Menu.jsx::updateClock"
    retrieval = HybridRetrievalResponse(
        repository_id=repository_id(REPO_URL),
        query_id="q-metrics",
        items=[_item("app/api/routes/Menu.jsx", "Menu")],
        graph_evidence=[_calls_ev([api, handler], direction="outgoing")],
        truncated=False,
    )

    body, _ = _post_chat(retrieval, "Trace the execution flow of Menu")

    assert body["complete"] is True
    assert "Ollama generation completed" in caplog.text
    assert "system_chars=" in caplog.text
    assert "context_chars=" in caplog.text
    assert "prompt_chars=" in caplog.text
    assert "eval_count=20" in caplog.text
    assert "duration_ms=" in caplog.text
    assert "timeout_reason=none" in caplog.text
    assert "retry_reason=not_applicable" in caplog.text
    assert "Grounded narrative explanation." not in caplog.text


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
