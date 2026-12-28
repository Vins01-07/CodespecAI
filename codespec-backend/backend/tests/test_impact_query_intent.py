"""Regression tests for impact/dependent query intent detection and direction routing."""

from __future__ import annotations

import pytest

from app.core.repository_identity import repository_id
from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    filter_graph_evidence,
    is_call_chain_query,
)
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import GraphEvidence, RetrievalGraphPath


@pytest.mark.parametrize(
    "query",
    [
        "If score_item changes, which routers and services will be affected?",
        "If score_item changes, what is affected?",
        "What depends on score_item?",
        "Which modules use score_item?",
        "Which services import score_item?",
        "What will break if score_item changes?",
        "What would break if process_event is modified?",
        "What are the dependents of score_item?",
        "What is impacted by score_item?",
        "Who directly and indirectly calls score_item?",
    ],
)
def test_impact_and_dependent_queries_trigger_incoming_intent(query: str):
    assert _CALLERS_QUERY_RE.search(query) is not None
    assert is_call_chain_query(query) is True


@pytest.mark.parametrize(
    ("query", "expected_call_chain"),
    [
        ("What does score_item call?", True),
        ("What does score_item use?", False),
        ("What does score_item import?", False),
        ("Trace score_item execution flow", True),
        ("Walk through score_item step by step", True),
    ],
)
def test_outgoing_queries_do_not_trigger_incoming_intent(
    query: str, expected_call_chain: bool
):
    assert _CALLERS_QUERY_RE.search(query) is None
    assert is_call_chain_query(query) is expected_call_chain


@pytest.mark.parametrize(
    "query",
    [
        "How does authentication work in this project?",
        "Explain the retry strategy for background workers.",
        "If a user is unauthorized, what does the handler return?",
    ],
)
def test_conceptual_queries_preserve_normal_semantic_mode(query: str):
    assert _CALLERS_QUERY_RE.search(query) is None
    assert is_call_chain_query(query) is False


def _hit(repo_url: str, file_path: str, name: str, score: float = 0.8) -> VectorHit:
    return VectorHit(
        point_id=f"{repo_url}:{file_path}::{name}",
        score=score,
        payload={
            "repository_id": repository_id(repo_url),
            "file_path": file_path,
            "entity_id": f"{file_path}::{name}",
            "entity_name": name,
            "entity_type": "function",
            "language": "python",
            "start_line": 1,
            "end_line": 10,
            "text": f"def {name}(): pass",
        },
    )


def _evidence(
    src: str, dst: str, direction: str, rank: int, name: str
) -> GraphEvidence:
    return GraphEvidence(
        entity_id=dst,
        entity_kind="Function",
        entity_name=name,
        file_path=dst.split("::", 1)[0],
        line_start=1,
        line_end=10,
        rank=rank,
        path=RetrievalGraphPath(
            entity_ids=[src, dst],
            relationships=["CALLS"],
            directions=[direction],
            depth=1,
        ),
    )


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


class _Graph:
    def __init__(
        self,
        entities_by_repo: dict[str, list[str]],
        evidence_by_repo: dict[str, list[GraphEvidence]],
    ) -> None:
        self.entities_by_repo = entities_by_repo
        self.evidence_by_repo = evidence_by_repo
        self.last_expand: tuple[str, list[str]] | None = None

    def find_entities_by_name(self, repo_url: str, entity_names: list[str], limit: int = 50):
        wanted = set(entity_names)
        return [
            eid for eid in self.entities_by_repo.get(repo_url, []) if eid.rsplit("::", 1)[-1] in wanted
        ][:limit]

    def expand(self, repo_url: str, seed_entity_ids: list[str], depth: int = 1, limit: int = 100):
        self.last_expand = (repo_url, list(seed_entity_ids))
        seed_set = set(seed_entity_ids)
        return [
            ev
            for ev in self.evidence_by_repo.get(repo_url, [])
            if ev.path.entity_ids and ev.path.entity_ids[0] in seed_set
        ]


class _Embedding:
    def embed_texts(self, texts: list[str]):
        return [[1.0, 0.0] for _ in texts]


def _setup() -> tuple[HybridRetrievalService, _Graph, str, str]:
    repo_a = "https://example.com/org/alpha.git"
    repo_b = "https://example.com/org/beta.git"
    hits = {
        repository_id(repo_a): [
            _hit(repo_a, "svc/engine.py", "score_item", 0.9),
            _hit(repo_a, "svc/other.py", "other_fn", 0.85),
            _hit(repo_a, "api/routes.py", "handle_request", 0.7),
            _hit(repo_a, "svc/helper.py", "compute_helper", 0.6),
        ],
        repository_id(repo_b): [
            _hit(repo_b, "beta/mod.py", "score_item", 0.9),
            _hit(repo_b, "beta/caller.py", "beta_caller", 0.7),
        ],
    }
    entities = {
        repo_a: [
            "svc/engine.py::score_item",
            "svc/other.py::other_fn",
            "api/routes.py::handle_request",
            "svc/helper.py::compute_helper",
        ],
        repo_b: ["beta/mod.py::score_item", "beta/caller.py::beta_caller"],
    }
    evidence = {
        repo_a: [
            _evidence("svc/engine.py::score_item", "svc/helper.py::compute_helper", "outgoing", 1, "compute_helper"),
            _evidence("svc/engine.py::score_item", "api/routes.py::handle_request", "incoming", 2, "handle_request"),
            _evidence("svc/other.py::other_fn", "api/routes.py::handle_request", "incoming", 3, "handle_request"),
        ],
        repo_b: [
            _evidence("beta/mod.py::score_item", "beta/caller.py::beta_caller", "incoming", 1, "beta_caller"),
        ],
    }
    graph = _Graph(entities, evidence)
    return HybridRetrievalService(_Embedding(), _VectorStore(hits), graph), graph, repo_a, repo_b


def test_impact_query_prioritizes_incoming_dependents_only():
    service, _, repo_a, _ = _setup()
    res = service.search(
        repo_a,
        "If score_item changes, which routers and services will be affected?",
        top_k=4,
        graph_depth=2,
    )
    assert len(res.graph_evidence) == 1
    assert res.graph_evidence[0].path.directions == ["incoming"]
    assert res.graph_evidence[0].entity_name == "handle_request"


def test_outgoing_dependency_query_preserves_outgoing_direction():
    service, _, repo_a, _ = _setup()
    res = service.search(repo_a, "What does score_item call?", top_k=4, graph_depth=2)
    assert len(res.graph_evidence) == 1
    assert res.graph_evidence[0].path.directions == ["outgoing"]
    assert res.graph_evidence[0].entity_name == "compute_helper"


def test_conceptual_query_keeps_both_directions_and_semantic_results():
    service, _, repo_a, _ = _setup()
    res = service.search(repo_a, "How does scoring work?", top_k=4, graph_depth=1)
    assert len(res.items) >= 1
    directions = {ev.path.directions[0] for ev in res.graph_evidence}
    assert directions == {"incoming", "outgoing"}


def test_multi_symbol_impact_query_keeps_both_seeds_and_incoming_only():
    service, graph, repo_a, _ = _setup()
    res = service.search(
        repo_a,
        "What depends on score_item and other_fn?",
        top_k=4,
        graph_depth=2,
    )
    assert graph.last_expand is not None
    assert set(graph.last_expand[1]) == {
        "svc/engine.py::score_item",
        "svc/other.py::other_fn",
    }
    assert len(res.graph_evidence) == 2
    assert all(ev.path.directions == ["incoming"] for ev in res.graph_evidence)


def test_impact_query_respects_repository_isolation():
    service, _, repo_a, repo_b = _setup()
    res_a = service.search(repo_a, "What depends on score_item?", top_k=4, graph_depth=2)
    res_b = service.search(repo_b, "What depends on score_item?", top_k=4, graph_depth=2)

    assert [ev.entity_name for ev in res_a.graph_evidence] == ["handle_request"]
    assert [ev.entity_name for ev in res_b.graph_evidence] == ["beta_caller"]
    assert "beta_caller" not in {ev.entity_name for ev in res_a.graph_evidence}
