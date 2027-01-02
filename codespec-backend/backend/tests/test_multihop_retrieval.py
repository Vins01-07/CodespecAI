"""Regression tests for multi-hop bridge-path prioritization and intermediate retrieval."""

from __future__ import annotations

from app.core.repository_identity import repository_id
from app.core.retrieval.context import build_rag_context_with_evidence
from app.core.retrieval.filtering import is_call_chain_query
from app.core.retrieval.graph import Neo4jGraphRetriever
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import GraphEvidence, RetrievalGraphPath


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
            "end_line": 12,
            "text": f"def {name}(): pass",
        },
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
        self.last_expand_seeds: list[str] = []

    def find_entities_by_name(self, repo_url: str, entity_names: list[str], limit: int = 50):
        wanted = set(entity_names)
        return [
            eid for eid in self.entities_by_repo.get(repo_url, []) if eid.rsplit("::", 1)[-1] in wanted
        ][:limit]

    def expand(self, repo_url: str, seed_entity_ids: list[str], depth: int = 1, limit: int = 100):
        self.last_expand_seeds = list(seed_entity_ids)
        return list(self.evidence_by_repo.get(repo_url, []))


class _Embedding:
    def embed_texts(self, texts: list[str]):
        return [[1.0, 0.0] for _ in texts]


def _make_evidence(
    entity_ids: list[str],
    rank: int,
    direction: str = "outgoing",
) -> GraphEvidence:
    dst = entity_ids[-1]
    hops = max(len(entity_ids) - 1, 1)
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


def test_reach_and_intermediate_queries_activate_call_chain_mode():
    assert is_call_chain_query("How does entry_handler reach leaf_engine?") is True
    assert is_call_chain_query("Show the intermediate function between entry_handler and leaf_engine.") is True


def test_bridge_path_survives_depth1_fanout_and_retrieves_intermediate_file():
    repo_url = "https://example.com/org/synthetic.git"
    repo_id = repository_id(repo_url)
    entry_id = "routers/entry.py::entry_handler"
    mid_id = "services/mid.py::mid_orchestrator"
    leaf_id = "services/leaf.py::leaf_engine"
    noise_seed_id = "db/store.py::save_record"

    hits = {
        repo_id: [
            _hit(repo_url, "db/store.py", "save_record", 0.99),  # Semantic noise
            _hit(repo_url, "routers/entry.py", "entry_handler", 0.8),
            _hit(repo_url, "services/mid.py", "mid_orchestrator", 0.7),
            _hit(repo_url, "services/leaf.py", "leaf_engine", 0.85),
        ]
    }
    entities = {repo_url: [entry_id, mid_id, leaf_id, noise_seed_id]}

    # 13 depth-1 fan-out edges from leaf_engine + 1 unrelated branch + 1 depth-2 bridge path
    fanout = [
        _make_evidence([leaf_id, f"services/helper_{i}.py::helper_{i}"], rank=i + 1)
        for i in range(13)
    ]
    unrelated_branch = _make_evidence(
        [noise_seed_id, "db/helper.py::format_sql"], rank=14
    )
    bridge = _make_evidence([entry_id, mid_id, leaf_id], rank=15)

    graph = _Graph(entities, {repo_url: [*fanout, unrelated_branch, bridge]})
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), graph)

    res = service.search(
        repo_url,
        "How does entry_handler reach leaf_engine? Include the intermediate function and file paths.",
        top_k=6,
        graph_depth=2,
    )

    # Semantic noise seed excluded from expansion
    assert set(graph.last_expand_seeds) == {entry_id, leaf_id}
    # Call-chain mode uses the higher CALL_CHAIN_MAX_GRAPH_EVIDENCE (50) bound, retaining all 14 seed-rooted edges
    assert len(res.graph_evidence) == 14
    # Without truncation, original traversal order is preserved and bridge path is retained
    assert [ev.path.entity_ids for ev in res.graph_evidence][-1] == [entry_id, mid_id, leaf_id]
    # When truncation IS required, bridge path must be prioritized first
    truncated_service = HybridRetrievalService(
        _Embedding(), _VectorStore(hits), graph, call_chain_max_graph_evidence=12
    )
    truncated_res = truncated_service.search(
        repo_url,
        "How does entry_handler reach leaf_engine? Include the intermediate function and file paths.",
        top_k=6,
        graph_depth=2,
    )
    assert len(truncated_res.graph_evidence) == 12
    assert truncated_res.graph_evidence[0].path.entity_ids == [entry_id, mid_id, leaf_id]
    # Unrelated branch excluded
    assert all(
        ev.path.entity_ids[0] != noise_seed_id for ev in res.graph_evidence
    )
    # Intermediate file retrieved into items
    assert any(item.file_path == "services/mid.py" for item in res.items)


def test_multi_hop_retrieval_preserves_repository_isolation():
    repo_a = "https://example.com/org/alpha.git"
    repo_b = "https://example.com/org/beta.git"
    hits = {
        repository_id(repo_a): [
            _hit(repo_a, "a/entry.py", "entry_fn"),
            _hit(repo_a, "a/mid.py", "mid_fn"),
            _hit(repo_a, "a/leaf.py", "leaf_fn"),
        ],
        repository_id(repo_b): [
            _hit(repo_b, "b/entry.py", "entry_fn"),
            _hit(repo_b, "b/secret_mid.py", "secret_mid_fn"),
            _hit(repo_b, "b/leaf.py", "leaf_fn"),
        ],
    }
    entities = {
        repo_a: ["a/entry.py::entry_fn", "a/mid.py::mid_fn", "a/leaf.py::leaf_fn"],
        repo_b: ["b/entry.py::entry_fn", "b/secret_mid.py::secret_mid_fn", "b/leaf.py::leaf_fn"],
    }
    evidence = {
        repo_a: [_make_evidence(["a/entry.py::entry_fn", "a/mid.py::mid_fn", "a/leaf.py::leaf_fn"], 1)],
        repo_b: [_make_evidence(["b/entry.py::entry_fn", "b/secret_mid.py::secret_mid_fn", "b/leaf.py::leaf_fn"], 1)],
    }

    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), _Graph(entities, evidence))
    res_a = service.search(repo_a, "How does entry_fn reach leaf_fn?", top_k=6, graph_depth=2)

    assert res_a.graph_evidence[0].path.entity_ids == [
        "a/entry.py::entry_fn",
        "a/mid.py::mid_fn",
        "a/leaf.py::leaf_fn",
    ]
    assert all("secret_mid" not in item.file_path for item in res_a.items)


class _FakeNeo4jSession:
    """Minimal Neo4j session mock that executes adjacency-list lookups scoped by repo_url."""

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


def test_graph_retriever_emits_two_hop_bridge_path_between_two_seeds():
    repo_url = "https://github.com/RajDalvi08/Truthlens.git"
    start_id = "backend/api/compare.py::compare_two_articles"
    mid_id = "backend/services/compare_service.py::compare_articles"
    target_id = "backend/services/bias_engine.py::analyze_bias"

    edges = [
        _edge(start_id, mid_id, "CALLS", "outgoing"),
        _edge(mid_id, target_id, "CALLS", "outgoing"),
        # Reverse incoming edge from target seed to intermediate node
        _edge(target_id, mid_id, "CALLS", "incoming"),
        # Self-cycle edge back to start seed should not be emitted
        _edge(mid_id, start_id, "CALLS", "outgoing"),
    ]
    session = _FakeNeo4jSession({repo_url: [start_id, mid_id, target_id]}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)

    evidence = retriever.expand(repo_url, [start_id, target_id], depth=2, limit=60)
    paths = [ev.path.entity_ids for ev in evidence]

    assert [start_id, mid_id] in paths
    bridge = next(ev for ev in evidence if ev.path.entity_ids == [start_id, mid_id, target_id])
    assert bridge.path.relationships == ["CALLS", "CALLS"]
    assert bridge.path.directions == ["outgoing", "outgoing"]
    assert bridge.path.depth == 2
    # Start seed must not loop back to itself
    assert [start_id, mid_id, start_id] not in paths
    # Target seed must not be re-expanded on depth 2
    expand_calls = [kwargs["source_ids"] for q, kwargs in session.queries if "source_ids" in kwargs]
    assert expand_calls == [[start_id, target_id], [mid_id]]


def test_graph_retriever_preserves_each_seed_path_to_a_shared_callee():
    repo_url = "https://example.com/org/shared-callee.git"
    seed_ids = [f"src/menu_{index}.jsx::onClick_{index}" for index in range(4)]
    callee_id = "src/navigation.jsx::navigateTo"
    edges = [_edge(seed_id, callee_id) for seed_id in seed_ids]
    session = _FakeNeo4jSession({repo_url: [*seed_ids, callee_id]}, {repo_url: edges})
    retriever = Neo4jGraphRetriever(lambda: session)

    evidence = retriever.expand(repo_url, seed_ids, depth=1)

    assert {tuple(ev.path.entity_ids) for ev in evidence} == {
        (seed_id, callee_id) for seed_id in seed_ids
    }
    assert len(evidence) == 4
    for seed_id in seed_ids:
        individual = retriever.expand(repo_url, [seed_id], depth=1)
        assert [ev.path.entity_ids for ev in individual] == [[seed_id, callee_id]]


def test_graph_retriever_expands_shared_callee_once_at_deeper_levels():
    repo_url = "https://example.com/org/shared-callee.git"
    first_seed = "src/first.jsx::first"
    second_seed = "src/second.jsx::second"
    callee_id = "src/navigation.jsx::navigateTo"
    leaf_id = "src/route.jsx::openRoute"
    edges = [
        _edge(first_seed, callee_id),
        _edge(second_seed, callee_id),
        _edge(callee_id, leaf_id),
    ]
    session = _FakeNeo4jSession(
        {repo_url: [first_seed, second_seed, callee_id, leaf_id]},
        {repo_url: edges},
    )

    evidence = Neo4jGraphRetriever(lambda: session).expand(
        repo_url, [first_seed, second_seed], depth=3
    )

    assert [ev.path.entity_ids for ev in evidence] == [
        [first_seed, callee_id],
        [second_seed, callee_id],
        [first_seed, callee_id, leaf_id],
    ]
    expand_calls = [kwargs["source_ids"] for _, kwargs in session.queries]
    assert expand_calls == [[first_seed, second_seed], [callee_id], [leaf_id]]


def test_graph_retriever_rejects_cycles_in_the_current_path():
    repo_url = "https://example.com/org/cycle.git"
    first_id = "src/first.py::first"
    second_id = "src/second.py::second"
    third_id = "src/third.py::third"
    edges = [
        _edge(first_id, second_id),
        _edge(second_id, first_id),
        _edge(second_id, third_id),
        _edge(third_id, second_id),
    ]
    session = _FakeNeo4jSession(
        {repo_url: [first_id, second_id, third_id]}, {repo_url: edges}
    )

    evidence = Neo4jGraphRetriever(lambda: session).expand(
        repo_url, [first_id], depth=4
    )

    assert [ev.path.entity_ids for ev in evidence] == [
        [first_id, second_id],
        [first_id, second_id, third_id],
    ]


def test_graph_retriever_preserves_incoming_and_outgoing_direction_filters():
    repo_url = "https://example.com/org/directions.git"
    seed_id = "src/seed.py::seed"
    outgoing_id = "src/callee.py::callee"
    incoming_id = "src/caller.py::caller"
    edges = [
        _edge(seed_id, outgoing_id, direction="outgoing"),
        _edge(seed_id, incoming_id, direction="incoming"),
    ]
    session = _FakeNeo4jSession(
        {repo_url: [seed_id, outgoing_id, incoming_id]}, {repo_url: edges}
    )
    retriever = Neo4jGraphRetriever(lambda: session)

    outgoing = retriever.expand(repo_url, [seed_id], direction="outgoing")
    incoming = retriever.expand(repo_url, [seed_id], direction="incoming")
    both = retriever.expand(repo_url, [seed_id])

    assert [(ev.path.entity_ids[-1], ev.path.directions) for ev in outgoing] == [
        (outgoing_id, ["outgoing"])
    ]
    assert [(ev.path.entity_ids[-1], ev.path.directions) for ev in incoming] == [
        (incoming_id, ["incoming"])
    ]
    assert {ev.path.entity_ids[-1] for ev in both} == {outgoing_id, incoming_id}


def test_truthlens_compare_two_articles_to_analyze_bias_end_to_end():
    repo_url = "https://github.com/RajDalvi08/Truthlens.git"
    repo_id = repository_id(repo_url)
    start_id = "backend/api/compare.py::compare_two_articles"
    mid_id = "backend/services/compare_service.py::compare_articles"
    target_id = "backend/services/bias_engine.py::analyze_bias"

    helper_hits = [
        _hit(repo_url, f"backend/services/helper_{i}.py", f"helper_{i}", 0.5)
        for i in range(13)
    ]
    hits = {
        repo_id: [
            _hit(repo_url, "backend/api/compare.py", "compare_two_articles", 0.9),
            _hit(repo_url, "backend/services/bias_engine.py", "analyze_bias", 0.88),
            _hit(repo_url, "backend/services/compare_service.py", "compare_articles", 0.75),
            *helper_hits,
        ]
    }
    entities = {
        repo_url: [
            start_id,
            mid_id,
            target_id,
            *[f"backend/services/helper_{i}.py::helper_{i}" for i in range(13)],
        ]
    }
    edges = [
        _edge(start_id, mid_id, "CALLS", "outgoing"),
        _edge(mid_id, target_id, "CALLS", "outgoing"),
        _edge(target_id, mid_id, "CALLS", "incoming"),
        *[
            _edge(target_id, f"backend/services/helper_{i}.py::helper_{i}", "CALLS", "outgoing")
            for i in range(13)
        ],
    ]
    session = _FakeNeo4jSession(entities, {repo_url: edges})
    graph = Neo4jGraphRetriever(lambda: session)
    service = HybridRetrievalService(_Embedding(), _VectorStore(hits), graph)

    query = "How does compare_two_articles reach analyze_bias? Include intermediate functions and file paths."
    res = service.search(
        repo_url,
        query,
        top_k=6,
        graph_depth=2,
        max_context_chars=20000,
    )

    assert res.missing_symbols == []
    # More than top_k=6 unique candidate chunks exist, so truncated is accurately True.
    assert res.truncated is True
    item_names = {item.entity_name for item in res.items}
    assert {"compare_two_articles", "compare_articles", "analyze_bias"}.issubset(item_names)
    # Call-chain mode uses the higher CALL_CHAIN_MAX_GRAPH_EVIDENCE (50) bound, retaining all 15 seed-rooted paths
    assert len(res.graph_evidence) == 15
    # Without truncation, original traversal order is preserved and the 2-hop bridge path is retained
    bridge_ev = next(
        ev for ev in res.graph_evidence if ev.path.entity_ids == [start_id, mid_id, target_id]
    )
    assert bridge_ev.path.relationships == ["CALLS", "CALLS"]
    assert bridge_ev.path.directions == ["outgoing", "outgoing"]
    assert bridge_ev.path.depth == 2
    assert res.graph_evidence[0].path.entity_ids == [start_id, mid_id]
    # When truncation IS required, the 2-hop outgoing CALLS bridge path is prioritized first
    truncated_service = HybridRetrievalService(
        _Embedding(), _VectorStore(hits), graph, call_chain_max_graph_evidence=12
    )
    truncated_res = truncated_service.search(
        repo_url,
        query,
        top_k=6,
        graph_depth=2,
        max_context_chars=20000,
    )
    assert len(truncated_res.graph_evidence) == 12
    assert truncated_res.graph_evidence[0].path.entity_ids == [start_id, mid_id, target_id]

    built = build_rag_context_with_evidence(res, query, max_chars=20000)
    assert f"{start_id} -> {mid_id} -> {target_id}" in built.text
    assert all(kwargs["repo_url"] == repo_url for _, kwargs in session.queries)
    assert all("neighbor.repo_url = $repo_url" in q and "LIMIT $limit" in q for q, kw in session.queries if "source_ids" in kw)


def test_single_seed_expand_does_not_emit_cycle_back_to_seed():
    repo_url = "https://example.com/org/single.git"
    a_id = "app/a.py::a"
    b_id = "app/b.py::b"
    edges = [
        _edge(a_id, b_id, "CALLS", "outgoing"),
        _edge(b_id, a_id, "CALLS", "outgoing"),
    ]
    session = _FakeNeo4jSession({repo_url: [a_id, b_id]}, {repo_url: edges})
    evidence = Neo4jGraphRetriever(lambda: session).expand(repo_url, [a_id], depth=2, limit=20)
    assert [ev.path.entity_ids for ev in evidence] == [[a_id, b_id]]
