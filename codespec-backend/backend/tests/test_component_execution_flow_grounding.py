"""Regression tests for component-aware execution-flow retrieval and grounding."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.core.llm.ollama import OllamaGenerationResult
from app.core.repository_identity import repository_id
from app.core.retrieval.context import (
    build_rag_context_with_evidence,
    format_execution_flow_report,
    format_no_calls_evidence_report,
    validate_execution_flow_explanation,
)
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.main import app
from app.models.retrieval import GraphEvidence, RetrievalGraphPath


REPO_URL = "https://example.test/org/frontend-app"
REPO_ID = repository_id(REPO_URL)
COMPONENT_FILE = "src/pages/Drawer.jsx"
UNRELATED_FILE = "src/components/Navigation/OverlayNav.jsx"


def _make_hit(
    point_id: str,
    file_path: str,
    entity_id: str,
    entity_name: str,
    start_line: int,
    end_line: int,
    text: str,
    score: float = 0.7,
) -> VectorHit:
    return VectorHit(
        point_id=point_id,
        score=score,
        payload={
            "repository_id": REPO_ID,
            "file_path": file_path,
            "entity_id": entity_id,
            "entity_name": entity_name,
            "entity_type": "function",
            "language": "javascript",
            "start_line": start_line,
            "end_line": end_line,
            "text": text,
        },
    )


class _FakeEmbedding:
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class _ComponentVectorStore:
    def __init__(self, all_hits: list[VectorHit], semantic_order: list[VectorHit]) -> None:
        self.all_hits = all_hits
        self.semantic_order = semantic_order

    def search(self, repository_key: str, vector, top_k: int, score_threshold: float):
        return self.semantic_order[:top_k]

    def get_chunks_for_entity_names(self, repository_key: str, entity_names: list[str], limit: int = 100):
        wanted = set(entity_names)
        return [
            hit for hit in self.all_hits if hit.payload.get("entity_name") in wanted
        ][:limit]

    def get_chunks_for_entities(self, repository_key: str, entity_ids: list[str], limit: int = 500):
        wanted = set(entity_ids)
        return [
            hit for hit in self.all_hits if hit.payload.get("entity_id") in wanted
        ][:limit]


class _ComponentNeo4jSession:
    def __init__(self, functions: list[dict], edges: list[dict]) -> None:
        self.functions = functions
        self.edges = edges
        self.queries: list[tuple[str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def run(self, query: str, **kwargs):
        self.queries.append((query, kwargs))
        if "parent_ids" in kwargs:
            parent_ids = set(kwargs["parent_ids"])
            parents = [fn for fn in self.functions if fn["id"] in parent_ids]
            matched: dict[str, dict] = {}
            for parent in parents:
                for fn in self.functions:
                    if fn["file_path"] == parent["file_path"] and (
                        fn["id"] == parent["id"] or fn["id"].startswith(parent["id"] + "::")
                    ):
                        matched[fn["id"]] = fn
            ordered = sorted(matched.values(), key=lambda fn: (fn["line_start"], fn["id"]))
            return [{"entity_id": fn["id"], "line_start": fn["line_start"]} for fn in ordered]
        if "entity_ids" in kwargs:
            wanted = set(kwargs["entity_ids"])
            return [
                {
                    "entity_id": fn["id"],
                    "entity_name": fn["name"],
                    "entity_kind": "Function",
                    "file_path": fn["file_path"],
                    "line_start": fn["line_start"],
                    "line_end": fn["line_end"],
                    "parent_function": fn.get("parent_function"),
                }
                for fn in self.functions
                if fn["id"] in wanted
            ]
        if "entity_names" in kwargs:
            names = set(kwargs["entity_names"])
            return [
                {"entity_id": fn["id"]}
                for fn in self.functions
                if fn["name"] in names
            ][: kwargs["limit"]]
        if "component_id" in kwargs:
            comp = next(fn for fn in self.functions if fn["id"] == kwargs["component_id"])
            members = [
                fn
                for fn in self.functions
                if fn["file_path"] == comp["file_path"]
                and (
                    fn["id"] == comp["id"]
                    or fn.get("parent_function") == comp["name"]
                    or fn["id"].startswith(comp["id"] + "::")
                )
            ]
            members.sort(key=lambda fn: (fn["line_start"], fn["id"]))
            return [{"entity_id": fn["id"]} for fn in members]
        if "component_name" in kwargs:
            name = kwargs["component_name"]
            return [
                {
                    "component_id": fn["id"],
                    "component_name": fn["name"],
                    "file_path": fn["file_path"],
                }
                for fn in self.functions
                if fn["name"] == name and fn["id"] == f'{fn["file_path"]}::{fn["name"]}'
            ][: kwargs.get("limit", 2)]
        if "source_ids" in kwargs:
            source_ids = set(kwargs["source_ids"])
            rel_types = set(kwargs.get("relationship_types", ["CALLS"]))
            return [
                edge
                for edge in self.edges
                if edge["source_id"] in source_ids and edge["rel_type"] in rel_types
            ][: kwargs["limit"]]
        return []


def _fixture_data():
    drawer_id = f"{COMPONENT_FILE}::Drawer"
    close_id = f"{COMPONENT_FILE}::Drawer::handleClose"
    close_cb_id = f"{COMPONENT_FILE}::Drawer::handleClose::<anonymous@67:19>"
    nav_id = f"{COMPONENT_FILE}::Drawer::navigateTo"
    cb_lines = [161, 209, 257, 305]
    cb_ids = [f"{COMPONENT_FILE}::Drawer::<anonymous@{ln}:22>" for ln in cb_lines]
    overlay_close_id = f"{UNRELATED_FILE}::OverlayNav::handleCloseClick"

    functions = [
        {"id": drawer_id, "name": "Drawer", "file_path": COMPONENT_FILE, "line_start": 6, "line_end": 360, "parent_function": None},
        {"id": close_id, "name": "handleClose", "file_path": COMPONENT_FILE, "line_start": 65, "line_end": 91, "parent_function": "Drawer"},
        {"id": close_cb_id, "name": "<anonymous@67:19>", "file_path": COMPONENT_FILE, "line_start": 67, "line_end": 69, "parent_function": "handleClose"},
        {"id": nav_id, "name": "navigateTo", "file_path": COMPONENT_FILE, "line_start": 93, "line_end": 95, "parent_function": "Drawer"},
        *[
            {
                "id": cid,
                "name": f"<anonymous@{ln}:22>",
                "file_path": COMPONENT_FILE,
                "line_start": ln,
                "line_end": ln + 3,
                "parent_function": "Drawer",
            }
            for cid, ln in zip(cb_ids, cb_lines)
        ],
        {"id": overlay_close_id, "name": "handleCloseClick", "file_path": UNRELATED_FILE, "line_start": 10, "line_end": 25, "parent_function": "OverlayNav"},
    ]

    edges = [
        {
            "source_id": cid,
            "entity_id": nav_id,
            "entity_kind": "Function",
            "entity_name": "navigateTo",
            "file_path": COMPONENT_FILE,
            "line_start": 93,
            "line_end": 95,
            "rel_type": "CALLS",
            "direction": "outgoing",
        }
        for cid in cb_ids
    ]

    all_hits = [
        # Two partial chunks for Drawer (leaving gap so range stays partial)
        _make_hit("p-drawer-1", COMPONENT_FILE, drawer_id, "Drawer", 6, 80, "function Drawer() {\n  // part 1\n", 0.85),
        _make_hit("p-drawer-2", COMPONENT_FILE, drawer_id, "Drawer", 200, 260, "  // part 2\n}\n", 0.60),
        _make_hit("p-close", COMPONENT_FILE, close_id, "handleClose", 65, 91, "const handleClose = () => { setTimeout(() => {}, 10); };", 0.30),
        _make_hit("p-close-cb", COMPONENT_FILE, close_cb_id, "<anonymous@67:19>", 67, 69, "() => { onClose(); }", 0.25),
        _make_hit("p-nav", COMPONENT_FILE, nav_id, "navigateTo", 93, 95, "const navigateTo = (to) => navigate(to);", 0.80),
        *[
            _make_hit(f"p-cb-{ln}", COMPONENT_FILE, cid, f"<anonymous@{ln}:22>", ln, ln + 3, f"() => navigateTo('/page-{ln}')", 0.88)
            for cid, ln in zip(cb_ids, cb_lines)
        ],
        # Unrelated semantic noise that previously leaked into top_k=6/20
        _make_hit("p-overlay", UNRELATED_FILE, overlay_close_id, "handleCloseClick", 10, 25, "const handleCloseClick = () => {};", 0.92),
    ]
    # Semantic order deliberately omits handleClose and its nested callback from top_k=6
    semantic_order = [
        all_hits[-1],  # OverlayNav::handleCloseClick noise
        all_hits[5],
        all_hits[6],
        all_hits[7],
        all_hits[8],
        all_hits[4],  # navigateTo
        all_hits[0],  # partial Drawer chunk
        all_hits[2],  # handleClose buried below top_k=6
        all_hits[3],  # nested callback buried below top_k=6
    ]
    return functions, edges, all_hits, semantic_order, {
        "drawer_id": drawer_id,
        "close_id": close_id,
        "close_cb_id": close_cb_id,
        "nav_id": nav_id,
        "cb_ids": cb_ids,
        "overlay_close_id": overlay_close_id,
    }


def test_complete_component_retrieval_recovers_all_members_at_top_k_6_without_noise():
    functions, edges, all_hits, semantic_order, ids = _fixture_data()
    session = _ComponentNeo4jSession(functions, edges)
    store = _ComponentVectorStore(all_hits, semantic_order)
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    res = service.search(
        REPO_URL,
        "Trace the complete execution flow of the Drawer component",
        top_k=6,
        graph_depth=2,
    )

    retrieved_ids = {item.entity_id for item in res.items}
    expected_members = {
        ids["drawer_id"],
        ids["close_id"],
        ids["close_cb_id"],
        ids["nav_id"],
        *ids["cb_ids"],
    }
    assert expected_members.issubset(retrieved_ids)
    assert ids["overlay_close_id"] not in retrieved_ids

    by_id = {item.entity_id: item for item in res.items}
    assert by_id[ids["close_id"]].parent_function == "Drawer"
    assert by_id[ids["close_cb_id"]].parent_function == "handleClose"
    for cid in ids["cb_ids"]:
        assert by_id[cid].parent_function == "Drawer"

    # Partial Drawer chunk must preserve its full entity line range separately
    drawer_item = by_id[ids["drawer_id"]]
    assert (drawer_item.start_line, drawer_item.end_line) == (6, 80)
    assert (drawer_item.entity_start_line, drawer_item.entity_end_line) == (6, 360)

    # All 4 CALLS edges must keep exact caller -> callee direction with no hop-2 invention
    assert len(res.graph_evidence) == 4
    assert {tuple(ev.path.entity_ids) for ev in res.graph_evidence} == {
        (cid, ids["nav_id"]) for cid in ids["cb_ids"]
    }
    assert all(ev.path.depth == 1 and ev.path.directions == ["outgoing"] for ev in res.graph_evidence)


def test_context_marks_partial_chunk_vs_full_entity_range():
    functions, edges, all_hits, semantic_order, ids = _fixture_data()
    session = _ComponentNeo4jSession(functions, edges)
    store = _ComponentVectorStore(all_hits, semantic_order)
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    res = service.search(
        REPO_URL,
        "Trace the complete execution flow of the Drawer component",
        top_k=6,
        graph_depth=2,
    )
    built = build_rag_context_with_evidence(
        res,
        "Trace the complete execution flow of the Drawer component",
        max_chars=12000,
    )
    assert "6-80 (partial chunk of complete entity range 6-360)" in built.text
    assert "Parent function: handleClose" in built.text


def test_focused_handle_close_recovers_nested_callback_and_excludes_unrelated_component():
    functions, edges, all_hits, semantic_order, ids = _fixture_data()
    session = _ComponentNeo4jSession(functions, edges)
    store = _ComponentVectorStore(all_hits, semantic_order)
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    res = service.search(
        REPO_URL,
        "Trace the execution flow of handleClose",
        top_k=6,
        graph_depth=2,
    )

    retrieved_ids = {item.entity_id for item in res.items}
    assert ids["close_id"] in retrieved_ids
    assert ids["close_cb_id"] in retrieved_ids
    assert ids["overlay_close_id"] not in retrieved_ids
    assert all(cid not in retrieved_ids for cid in ids["cb_ids"])
    assert res.graph_evidence == []

    report = format_no_calls_evidence_report("Trace the execution flow of handleClose", res.items)
    assert "None found in retrieved Neo4j graph evidence" in report
    assert ids["close_cb_id"] in report
    assert "parent_function: `handleClose`" in report


def test_validator_rejects_false_handle_close_and_reversed_navigate_to_edges():
    functions, edges, all_hits, semantic_order, ids = _fixture_data()
    session = _ComponentNeo4jSession(functions, edges)
    store = _ComponentVectorStore(all_hits, semantic_order)
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    res = service.search(
        REPO_URL,
        "Trace the complete execution flow of the Drawer component",
        top_k=6,
        graph_depth=2,
    )

    bad_explanation = (
        "Drawer::handleClose -> Drawer::<anonymous@257:22> and "
        "Drawer::navigateTo -> Drawer::<anonymous@161:22>."
    )
    is_valid, violations = validate_execution_flow_explanation(
        bad_explanation, res.graph_evidence, res.items
    )
    assert not is_valid
    assert "unverified_edge:handleClose-><anonymous@257:22>" in violations
    assert "reversed_edge:navigateTo-><anonymous@161:22>" in violations


def test_chat_route_replaces_ungrounded_handle_close_explanation_with_honest_report():
    functions, edges, all_hits, semantic_order, ids = _fixture_data()
    session = _ComponentNeo4jSession(functions, edges)
    store = _ComponentVectorStore(all_hits, semantic_order)
    service = HybridRetrievalService(_FakeEmbedding(), store, Neo4jGraphRetriever(lambda: session))

    class _HallucinatingOllama:
        async def generate_result(self, system_prompt: str, user_prompt: str) -> OllamaGenerationResult:
            return OllamaGenerationResult(
                answer="handleClose -> anonymous@257:22 is called indirectly.",
                complete=True,
                completion_reason="stop",
                eval_count=10,
            )

    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: service
    app.dependency_overrides[get_ollama_provider] = lambda: _HallucinatingOllama()
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/chat/ask",
            json={
                "repository_url": REPO_URL,
                "question": "Trace the execution flow of handleClose",
                "top_k": 6,
                "graph_depth": 2,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "None found in retrieved Neo4j graph evidence" in body["answer"]
        assert "anonymous@257:22" not in body["answer"]
        assert all(src["file_path"] != UNRELATED_FILE for src in body["sources"])
    finally:
        app.dependency_overrides.clear()
