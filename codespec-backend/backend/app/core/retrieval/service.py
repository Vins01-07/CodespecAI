"""Hybrid retrieval with Reciprocal Rank Fusion (RRF) and Redis context caching."""

from __future__ import annotations

import inspect
import logging
from collections import defaultdict
from uuid import uuid4

from app.core.embeddings.service import EmbeddingError, EmbeddingProvider
from app.core.repository_identity import repository_id
from app.core.retrieval.cache import RedisContextCache
from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    _is_calls_path,
    detect_execution_flow_scope,
    filter_graph_evidence,
    filter_readme_evidence,
    filter_readme_hits,
    is_call_chain_query,
    is_excluded_for_execution_scope,
    is_frontend_only_query,
    is_frontend_path,
    is_frontend_query,
    is_graph_construction_query,
    is_indexing_ingestion_path,
    is_indexing_ingestion_query,
    is_non_production_path,
    is_unrelated_to_indexing_flow,
    is_readme_path,
    readme_exclusion_requested,
    should_filter_non_production,
)
from app.core.retrieval.graph import GraphRetrievalError, Neo4jGraphRetriever
from app.core.retrieval.symbols import (
    extract_explicit_code_symbols,
    extract_query_symbols,
)
from app.core.vectors.store import QdrantVectorStore, VectorHit, VectorStoreError
from app.models.retrieval import (
    ContextItem,
    GraphEvidence,
    HybridRetrievalResponse,
    RetrievalGraphPath,
)

logger = logging.getLogger(__name__)

CALL_CHAIN_MAX_GRAPH_EVIDENCE = 100
CALL_CHAIN_EXPAND_MIN_LIMIT = 200
CALL_CHAIN_BROAD_MAX_SEEDS = 20
CALL_CHAIN_BROAD_MIN_DEPTH = 3
CALL_CHAIN_SEMANTIC_INDEXING_MIN_DEPTH = 6


class RetrievalUnavailable(RuntimeError):
    """Raised when semantic or structural retrieval cannot be completed."""


class HybridRetrievalService:
    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
        vector_store: QdrantVectorStore,
        graph_retriever: Neo4jGraphRetriever,
        score_threshold: float = 0.0,
        cache: RedisContextCache | None = None,
        rrf_k: int = 60,
        semantic_weight: float = 1.0,
        graph_weight: float = 1.0,
        call_chain_max_graph_evidence: int = CALL_CHAIN_MAX_GRAPH_EVIDENCE,
    ) -> None:
        self.embedding_provider = embedding_provider
        self.vector_store = vector_store
        self.graph_retriever = graph_retriever
        self.score_threshold = score_threshold
        self.cache = cache
        self.rrf_k = rrf_k
        self.semantic_weight = semantic_weight
        self.graph_weight = graph_weight
        self.call_chain_max_graph_evidence = min(max(call_chain_max_graph_evidence, 1), 200)

    def search(
        self,
        repo_url: str,
        query: str,
        top_k: int = 8,
        graph_depth: int = 1,
        max_context_chars: int = 12000,
    ) -> HybridRetrievalResponse:
        if not repo_url.strip() or not query.strip():
            raise ValueError("Repository key and query are required")
        top_k = min(max(top_k, 1), 50)
        graph_depth = min(max(graph_depth, 0), 6)
        max_context_chars = min(max(max_context_chars, 100), 200000)
        repo_id = repository_id(repo_url)

        # 1. Check Redis Context Cache for warm sub-250ms response
        cache_key: str | None = None
        if self.cache and self.cache.enabled:
            cache_key = self.cache.generate_key(
                repo_id=repo_id,
                query=query,
                top_k=top_k,
                graph_depth=graph_depth,
                max_context_chars=max_context_chars,
            )
            cached_result = self.cache.get(cache_key, query=query)
            if cached_result is not None:
                logger.debug("Cache hit for context query on repo %s", repo_id)
                return filter_readme_evidence(cached_result, query)

        # 2. Execute Hybrid Retrieval Pipeline
        try:
            frontend_query = is_frontend_query(query)
            frontend_only = is_frontend_only_query(query)
            query_vector = self.embedding_provider.embed_texts([query])[0]
            semantic_fetch_limit = (
                min(max(top_k * 8, 50), 200)
                if (should_filter_non_production(query) or frontend_query)
                else top_k
            )
            semantic_hits = self.vector_store.search(
                repo_id,
                query_vector,
                top_k=semantic_fetch_limit,
                score_threshold=self.score_threshold,
            )
            semantic_ranks = {
                hit.point_id: rank for rank, hit in enumerate(semantic_hits, start=1)
            }
            filtered_semantic_hits = filter_readme_hits(semantic_hits, query)
            if frontend_only:
                frontend_sem_hits = [
                    hit
                    for hit in filtered_semantic_hits
                    if is_frontend_path(hit.payload.get("file_path"))
                ]
                other_sem_hits = [
                    hit
                    for hit in filtered_semantic_hits
                    if not is_frontend_path(hit.payload.get("file_path"))
                ]
                semantic_hits = (
                    (frontend_sem_hits + other_sem_hits)[:top_k]
                    if frontend_sem_hits
                    else filtered_semantic_hits[:top_k]
                )
            else:
                semantic_hits = filtered_semantic_hits[:top_k]

            query_symbols = extract_query_symbols(query)
            exact_hits: list[VectorHit] = []
            exact_lookup = getattr(self.vector_store, "get_chunks_for_entity_names", None)
            if query_symbols and callable(exact_lookup):
                exact_hits = filter_readme_hits(
                    exact_lookup(repo_id, query_symbols, limit=max(top_k * 4, 20)),
                    query,
                )
            symbol_order = {name: idx for idx, name in enumerate(query_symbols)}
            exact_hits.sort(
                key=lambda hit: (
                    symbol_order.get(str(hit.payload.get("entity_name") or ""), len(symbol_order)),
                    str(hit.payload.get("file_path") or ""),
                    int(hit.payload.get("start_line") or 0),
                )
            )
            exact_ranks = {
                hit.point_id: rank for rank, hit in enumerate(exact_hits, start=1)
            }

            seed_entity_types = {"class", "function", "method", "file"}
            exact_seed_ids = list(
                dict.fromkeys(
                    str(hit.payload.get("entity_id"))
                    for hit in exact_hits
                    if hit.payload.get("entity_id")
                    and hit.payload.get("entity_type") in seed_entity_types
                )
            )
            semantic_seed_ids = list(
                dict.fromkeys(
                    str(hit.payload.get("entity_id"))
                    for hit in semantic_hits
                    if hit.payload.get("entity_id")
                    and hit.payload.get("entity_type") in seed_entity_types
                )
            )
            expanded_semantic_seed_ids = list(
                dict.fromkeys(
                    str(hit.payload.get("entity_id"))
                    for hit in filtered_semantic_hits
                    if hit.payload.get("entity_id")
                    and hit.payload.get("entity_type") in seed_entity_types
                )
            )[:CALL_CHAIN_BROAD_MAX_SEEDS]
            graph_name_seed_ids: list[str] = []
            graph_symbol_lookup = getattr(self.graph_retriever, "find_entities_by_name", None)
            if query_symbols and callable(graph_symbol_lookup):
                exclude_non_prod = should_filter_non_production(query)
                graph_name_seed_ids = [
                    str(entity_id)
                    for entity_id in graph_symbol_lookup(repo_url, query_symbols, limit=50)
                    if entity_id
                    and (not exclude_non_prod or not is_non_production_path(str(entity_id)))
                ]

            authoritative_seed_ids = list(
                dict.fromkeys([*exact_seed_ids, *graph_name_seed_ids])
            )
            explicit_symbols = extract_explicit_code_symbols(query)
            found_symbol_names = {
                str(hit.payload.get("entity_name")).strip()
                for hit in exact_hits
                if hit.payload.get("entity_name")
            } | {
                str(entity_id).rsplit("::", 1)[-1].strip()
                for entity_id in graph_name_seed_ids
                if entity_id
            }
            exact_checks_ran = callable(exact_lookup) or callable(graph_symbol_lookup)
            missing_symbols = (
                [sym for sym in explicit_symbols if sym not in found_symbol_names]
                if explicit_symbols and exact_checks_ran
                else []
            )
            call_chain_mode = is_call_chain_query(query)
            execution_scope = detect_execution_flow_scope(query) if call_chain_mode else None
            allow_incoming_calls = bool(_CALLERS_QUERY_RE.search(query))
            api_entry_seeds: list[str] = []

            if call_chain_mode:
                is_broad_forward_query = (
                    not allow_incoming_calls and not explicit_symbols
                )
                if is_broad_forward_query:
                    candidate_seeds = list(
                        dict.fromkeys(
                            [*authoritative_seed_ids, *expanded_semantic_seed_ids]
                        )
                    )
                    if is_indexing_ingestion_query(query) or execution_scope is not None:
                        scoped_seeds = [
                            eid
                            for eid in candidate_seeds
                            if is_indexing_ingestion_path(eid)
                            and not is_excluded_for_execution_scope(eid, execution_scope or "indexing_ingestion")
                        ]
                        if scoped_seeds:
                            candidate_seeds = scoped_seeds
                        else:
                            candidate_seeds = [
                                eid
                                for eid in candidate_seeds
                                if not is_excluded_for_execution_scope(eid, execution_scope or "indexing_ingestion")
                            ]
                    seed_ids = candidate_seeds[:CALL_CHAIN_BROAD_MAX_SEEDS]
                else:
                    seed_ids = (
                        authoritative_seed_ids
                        if authoritative_seed_ids
                        else semantic_seed_ids
                    )
                    if is_indexing_ingestion_query(query) or execution_scope is not None:
                        seed_ids = [
                            eid
                            for eid in seed_ids
                            if not is_excluded_for_execution_scope(eid, execution_scope or "indexing_ingestion")
                        ]
                if (
                    not allow_incoming_calls
                    and (is_indexing_ingestion_query(query) or execution_scope is not None)
                    and callable(graph_symbol_lookup)
                ):
                    exclude_non_prod = should_filter_non_production(query)
                    if execution_scope == "semantic_indexing":
                        api_entry_names = ["index_repository"]
                    elif execution_scope == "git_ingestion":
                        api_entry_names = ["ingest_git"]
                    elif execution_scope == "zip_ingestion":
                        api_entry_names = ["ingest_zip"]
                    else:
                        api_entry_names = ["ingest_git", "ingest_zip", "index_repository"]
                    api_entry_seeds = [
                        str(entity_id)
                        for entity_id in graph_symbol_lookup(
                            repo_url,
                            api_entry_names,
                            limit=20,
                        )
                        if entity_id
                        and (
                            not exclude_non_prod
                            or not is_non_production_path(str(entity_id))
                        )
                        and (
                            "/" + str(entity_id).replace("\\", "/").split("::", 1)[0].lstrip("./").casefold()
                        ).endswith("/api/routes/repos.py")
                    ]
                    if api_entry_seeds:
                        if execution_scope == "semantic_indexing":
                            # Expand deterministically from the selected API entry point only.
                            seed_ids = list(dict.fromkeys(api_entry_seeds))
                        else:
                            seed_ids = list(dict.fromkeys([*api_entry_seeds, *seed_ids]))
                if (
                    not allow_incoming_calls
                    and (
                        execution_scope == "graph_construction"
                        or (
                            execution_scope in {None, "indexing_ingestion"}
                            and is_graph_construction_query(query)
                        )
                    )
                    and callable(graph_symbol_lookup)
                ):
                    exclude_non_prod = should_filter_non_production(query)
                    graph_builder_seeds = [
                        str(entity_id)
                        for entity_id in graph_symbol_lookup(
                            repo_url,
                            ["ingest_full_repo"],
                            limit=20,
                        )
                        if entity_id
                        and (
                            not exclude_non_prod
                            or not is_non_production_path(str(entity_id))
                        )
                    ]
                    if not graph_builder_seeds:
                        graph_builder_seeds = [
                            str(entity_id)
                            for entity_id in graph_symbol_lookup(
                                repo_url,
                                ["_link_calls"],
                                limit=20,
                            )
                            if entity_id
                            and (
                                not exclude_non_prod
                                or not is_non_production_path(str(entity_id))
                            )
                        ]
                    seed_ids = list(dict.fromkeys([*seed_ids, *graph_builder_seeds]))
            else:
                seed_ids = list(
                    dict.fromkeys([*exact_seed_ids, *semantic_seed_ids, *graph_name_seed_ids])
                )
                if frontend_only:
                    fe_seeds = [eid for eid in seed_ids if is_frontend_path(eid)]
                    if fe_seeds:
                        seed_ids = fe_seeds

            if graph_depth > 0 and call_chain_mode:
                if execution_scope == "semantic_indexing" and not allow_incoming_calls:
                    min_depth = CALL_CHAIN_SEMANTIC_INDEXING_MIN_DEPTH
                elif not allow_incoming_calls and (not explicit_symbols or api_entry_seeds):
                    min_depth = CALL_CHAIN_BROAD_MIN_DEPTH
                else:
                    min_depth = 2
                effective_graph_depth = max(graph_depth, min_depth)
            else:
                effective_graph_depth = graph_depth
            expand_limit = (
                min(max(top_k * 10, CALL_CHAIN_EXPAND_MIN_LIMIT), 500)
                if call_chain_mode
                else top_k * 10
            )
            expand_kwargs: dict[str, object] = {}
            if call_chain_mode and self._expand_accepts_param("relationship_types"):
                expand_kwargs["relationship_types"] = ("CALLS",)
            if call_chain_mode and self._expand_accepts_param("direction"):
                expand_kwargs["direction"] = "incoming" if allow_incoming_calls else "outgoing"
            graph_evidence = self.graph_retriever.expand(
                repo_url,
                seed_ids,
                depth=effective_graph_depth,
                limit=expand_limit,
                **expand_kwargs,
            )
            eligible_seed_set = set(seed_ids)

            def _matches_seed(evidence: GraphEvidence) -> bool:
                return bool(
                    evidence.path.entity_ids
                    and evidence.path.entity_ids[0] in eligible_seed_set
                )

            if call_chain_mode:
                graph_evidence = [
                    evidence for evidence in graph_evidence if _matches_seed(evidence)
                ]
            graph_evidence = filter_graph_evidence(graph_evidence, query)
            if frontend_only and not explicit_symbols:
                fe_graph = [
                    ev
                    for ev in graph_evidence
                    if is_frontend_path(ev.file_path or ev.entity_id)
                ]
                if fe_graph:
                    graph_evidence = fe_graph
            base_graph_limit = max(top_k * 2, 10)
            if call_chain_mode:
                max_graph_evidence = min(
                    max(self.call_chain_max_graph_evidence, base_graph_limit),
                    200,
                )
            else:
                max_graph_evidence = base_graph_limit
            if len(graph_evidence) > max_graph_evidence:
                if call_chain_mode and (len(eligible_seed_set) >= 2 or api_entry_seeds):
                    api_entry_seed_set = set(api_entry_seeds)
                    priority_paths = [
                        evidence
                        for evidence in graph_evidence
                        if (
                            evidence.path.entity_ids
                            and evidence.path.entity_ids[0] in api_entry_seed_set
                        )
                        or len(set(evidence.path.entity_ids) & eligible_seed_set) >= 2
                    ]
                    other_paths = [
                        evidence
                        for evidence in graph_evidence
                        if not (
                            (
                                evidence.path.entity_ids
                                and evidence.path.entity_ids[0] in api_entry_seed_set
                            )
                            or len(set(evidence.path.entity_ids) & eligible_seed_set) >= 2
                        )
                    ]
                    graph_evidence = (priority_paths + other_paths)[:max_graph_evidence]
                else:
                    graph_evidence = graph_evidence[:max_graph_evidence]
            known_hit_entities = {
                str(hit.payload.get("entity_id"))
                for hit in [*semantic_hits, *exact_hits]
                if hit.payload.get("entity_id")
            }
            seed_set = set(seed_ids)
            graph_entity_ids = list(
                dict.fromkeys(
                    entity_id
                    for evidence in graph_evidence
                    for entity_id in (
                        [evidence.entity_id]
                        + (
                            [
                                path_id
                                for path_id in evidence.path.entity_ids
                                if path_id not in known_hit_entities
                                and (path_id in seed_set or evidence.path.depth > 1)
                            ]
                            if _is_calls_path(evidence)
                            else []
                        )
                    )
                    if entity_id
                )
            )
            graph_hits = self.vector_store.get_chunks_for_entities(
                repo_id, graph_entity_ids, limit=top_k * 20
            )
            graph_hits = filter_readme_hits(graph_hits, query)
        except (EmbeddingError, VectorStoreError, GraphRetrievalError) as exc:
            logger.warning("Hybrid retrieval unavailable (%s)", type(exc).__name__)
            raise RetrievalUnavailable("Hybrid retrieval is temporarily unavailable") from exc

        graph_by_entity: dict[str, list[GraphEvidence]] = defaultdict(list)
        path_info_by_entity: dict[str, tuple[int, bool]] = {}
        call_chain_depth_by_entity: dict[str, int] = {}
        expected_call_direction = "incoming" if allow_incoming_calls else "outgoing"

        for evidence in graph_evidence:
            graph_by_entity[evidence.entity_id].append(evidence)
            if _is_calls_path(evidence):
                directions = evidence.path.directions
                for hop_idx, path_entity_id in enumerate(evidence.path.entity_ids):
                    is_direct_hop = (
                        hop_idx == 1
                        and len(directions) >= 1
                        and directions[0] == "outgoing"
                    )
                    prev_rank, prev_direct = path_info_by_entity.get(
                        path_entity_id, (evidence.rank, False)
                    )
                    path_info_by_entity[path_entity_id] = (
                        min(prev_rank, evidence.rank),
                        prev_direct or is_direct_hop,
                    )

                if (
                    call_chain_mode
                    and _matches_seed(evidence)
                    and directions
                    and all(direction == expected_call_direction for direction in directions)
                ):
                    for hop_idx, path_entity_id in enumerate(evidence.path.entity_ids):
                        prev_depth = call_chain_depth_by_entity.get(path_entity_id)
                        call_chain_depth_by_entity[path_entity_id] = (
                            hop_idx if prev_depth is None else min(prev_depth, hop_idx)
                        )
                    ev_depth = evidence.path.depth
                    prev_ev_depth = call_chain_depth_by_entity.get(evidence.entity_id)
                    call_chain_depth_by_entity[evidence.entity_id] = (
                        ev_depth if prev_ev_depth is None else min(prev_ev_depth, ev_depth)
                    )

        candidates: dict[str, dict] = {}
        for hit in semantic_hits:
            item = self._candidate(candidates, hit)
            item["semantic_rank"] = semantic_ranks[hit.point_id]
            item["semantic_score"] = hit.score
        for hit in exact_hits:
            item = self._candidate(candidates, hit)
            item["exact_rank"] = exact_ranks[hit.point_id]
        for hit in graph_hits:
            item = self._candidate(candidates, hit)
            entity_id = str(hit.payload.get("entity_id") or "")
            linked = graph_by_entity.get(entity_id, [])
            if linked:
                item["graph_rank"] = min(evidence.rank for evidence in linked)
                item["graph_paths"] = [evidence.path for evidence in linked]
                item["has_direct_calls"] = any(
                    self._is_direct_outgoing_calls_path(evidence.path)
                    for evidence in linked
                )
            elif entity_id in path_info_by_entity:
                rank, is_direct = path_info_by_entity[entity_id]
                item["graph_rank"] = rank
                item["has_direct_calls"] = is_direct

        def _sort_key(item: dict) -> tuple:
            if call_chain_mode and call_chain_depth_by_entity:
                entity_id = str(item["payload"].get("entity_id") or "")
                if entity_id in call_chain_depth_by_entity:
                    tier = 0
                    depth_order = call_chain_depth_by_entity[entity_id]
                else:
                    tier = 1
                    depth_order = 999
                return (
                    tier,
                    depth_order,
                    -self._rrf_score(item),
                    item["payload"].get("file_path", ""),
                    item["payload"].get("start_line", 0),
                    item["point_id"],
                )
            if frontend_only:
                is_fe = is_frontend_path(item["payload"].get("file_path"))
                is_doc = is_readme_path(item["payload"].get("file_path"))
                fe_tier = 0 if is_fe else (2 if is_doc else 1)
                return (
                    fe_tier,
                    -self._rrf_score(item),
                    item["payload"].get("file_path", ""),
                    item["payload"].get("start_line", 0),
                    item["point_id"],
                )
            return (
                -self._rrf_score(item),
                item["payload"].get("file_path", ""),
                item["payload"].get("start_line", 0),
                item["point_id"],
            )

        ordered = sorted(
            (
                candidate
                for candidate in candidates.values()
                if not readme_exclusion_requested(query)
                or not is_readme_path(candidate["payload"].get("file_path"))
            ),
            key=_sort_key,
        )
        deduped_ordered: list[dict] = []
        seen_locations: set[tuple[str, str, int, int]] = set()
        for candidate in ordered:
            payload = candidate["payload"]
            norm_path = str(payload.get("file_path") or "").replace("\\", "/")
            entity_key = str(payload.get("entity_id") or payload.get("entity_name") or "")
            loc_key = (
                norm_path,
                entity_key,
                int(payload.get("start_line") or 0),
                int(payload.get("end_line") or 0),
            )
            if norm_path and loc_key in seen_locations:
                continue
            if norm_path:
                seen_locations.add(loc_key)
            deduped_ordered.append(candidate)
        ordered = deduped_ordered
        truncated = len(ordered) > top_k
        context_items: list[ContextItem] = []
        remaining_chars = max_context_chars
        for candidate in ordered[:top_k]:
            payload = candidate["payload"]
            source_text = str(payload.get("text", ""))
            if not source_text or remaining_chars <= 0:
                truncated = True
                continue
            content_truncated = len(source_text) > remaining_chars
            bounded_text = source_text[:remaining_chars] if content_truncated else source_text
            remaining_chars -= len(bounded_text)
            context_items.append(
                ContextItem(
                    chunk_id=candidate["point_id"],
                    repository_id=repo_id,
                    file_path=str(payload.get("file_path", "")),
                    entity_id=str(payload.get("entity_id", "")),
                    entity_name=str(payload.get("entity_name", "")),
                    entity_type=str(payload.get("entity_type", "")),
                    language=str(payload.get("language", "")),
                    start_line=int(payload.get("start_line", 1)),
                    end_line=int(payload.get("end_line", 1)),
                    text=bounded_text,
                    semantic_score=candidate.get("semantic_score"),
                    semantic_rank=candidate.get("semantic_rank"),
                    graph_rank=candidate.get("graph_rank"),
                    fusion_score=self._rrf_score(candidate),
                    fusion_rank=len(context_items) + 1,
                    graph_paths=candidate.get("graph_paths", []),
                    content_truncated=content_truncated,
                )
            )
            truncated = truncated or content_truncated

        response = HybridRetrievalResponse(
            repository_id=repo_id,
            query_id=uuid4().hex,
            items=context_items,
            graph_evidence=graph_evidence,
            truncated=truncated,
            missing_symbols=missing_symbols,
        )

        # 3. Store in warm Redis cache
        if self.cache and self.cache.enabled and cache_key:
            self.cache.set(cache_key, response)

        return response

    def _expand_accepts_param(self, param_name: str) -> bool:
        try:
            sig = inspect.signature(self.graph_retriever.expand)
        except (TypeError, ValueError):
            return False
        params = sig.parameters
        if param_name in params:
            return True
        return any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )

    def _expand_accepts_relationship_types(self) -> bool:
        return self._expand_accepts_param("relationship_types")

    @staticmethod
    def _is_direct_outgoing_calls_path(path: RetrievalGraphPath) -> bool:
        return (
            path.depth == 1
            and path.relationships == ["CALLS"]
            and path.directions == ["outgoing"]
        )

    @staticmethod
    def _candidate(candidates: dict[str, dict], hit: VectorHit) -> dict:
        return candidates.setdefault(
            hit.point_id,
            {"point_id": hit.point_id, "payload": hit.payload, "graph_paths": []},
        )

    def _rrf_score(self, candidate: dict, constant: int | None = None) -> float:
        k = constant if constant is not None else getattr(self, "rrf_k", 60)
        sem_weight = getattr(self, "semantic_weight", 1.0)
        gr_weight = getattr(self, "graph_weight", 1.0)
        exact_weight = getattr(self, "exact_symbol_weight", 1.5)
        score = 0.0
        if candidate.get("semantic_rank") is not None:
            score += sem_weight / (k + candidate["semantic_rank"])
        if candidate.get("graph_rank") is not None:
            calls_weight = 1.0 if candidate.get("has_direct_calls", True) else 0.5
            score += (gr_weight * calls_weight) / (k + candidate["graph_rank"])
        if candidate.get("exact_rank") is not None:
            score += exact_weight / (k + candidate["exact_rank"])
        return score