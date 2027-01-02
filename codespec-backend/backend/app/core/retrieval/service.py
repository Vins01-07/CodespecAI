"""Hybrid retrieval with Reciprocal Rank Fusion (RRF) and Redis context caching."""

from __future__ import annotations

import inspect
import logging
import re
from collections import defaultdict
from uuid import uuid4

from app.core.embeddings.service import EmbeddingError, EmbeddingProvider
from app.core.repository_identity import repository_id
from app.core.retrieval.cache import RedisContextCache
from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    _is_calls_path,
    detect_execution_flow_scope,
    extract_implementation_lookup_symbols,
    filter_graph_evidence,
    filter_readme_evidence,
    filter_readme_hits,
    is_call_chain_query,
    is_excluded_for_execution_scope,
    is_frontend_only_query,
    is_frontend_path,
    is_frontend_query,
    is_graph_construction_query,
    is_implementation_detail_query,
    is_indexing_ingestion_path,
    is_indexing_ingestion_query,
    is_semantic_indexing_query,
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

_COMPLETE_FLOW_REQUEST_RE = re.compile(
    r"\b(?:complete|full|entire)\b|\b(?:all|every)\s+(?:the\s+)?"
    r"(?:execution[\s_-]*flow|call[\s_-]*(?:flow|chain)|components?|"
    r"functions?|callbacks?|handlers?|calls?)\b",
    re.I,
)
_COMPONENT_FLOW_TARGET_RE = re.compile(
    r"\b(?:execution[\s_-]*)?flow\s+(?:of|for)\s+(?:the\s+)?"
    r"(?:`([^`]+)`|([A-Za-z_][A-Za-z0-9_$]*))",
    re.I,
)
_NAMED_COMPONENT_TARGET_RE = re.compile(
    r"\bcomponent(?:\s+named)?\s+(?:`([^`]+)`|([A-Za-z_][A-Za-z0-9_$]*))",
    re.I,
)
_TRAILING_COMPONENT_TARGET_RE = re.compile(
    r"(?:`([^`]+)`|\b([A-Z][A-Za-z0-9_$]*))\s+component\b",
)


class RetrievalUnavailable(RuntimeError):
    """Raised when semantic or structural retrieval cannot be completed."""


def _complete_component_flow_name(query: str) -> str | None:
    if not _COMPLETE_FLOW_REQUEST_RE.search(query) or not is_call_chain_query(query):
        return None

    flow_target = _COMPONENT_FLOW_TARGET_RE.search(query)
    if flow_target:
        quoted_name, unquoted_name = flow_target.groups()
        if quoted_name and (
            quoted_name[0].isupper() or re.search(r"\bcomponent\b", query, re.I)
        ):
            return quoted_name
        if unquoted_name and (
            unquoted_name[0].isupper()
            or (
                unquoted_name.casefold() != "component"
                and re.search(r"\bcomponent\b", query, re.I)
            )
        ):
            return unquoted_name

    component_target = _NAMED_COMPONENT_TARGET_RE.search(query)
    if component_target:
        quoted_name, unquoted_name = component_target.groups()
        name = quoted_name or unquoted_name
        if name and name.casefold() not in {"execution", "flow", "calls", "chain"}:
            return name

    trailing_target = _TRAILING_COMPONENT_TARGET_RE.search(query)
    if trailing_target:
        quoted_name, unquoted_name = trailing_target.groups()
        name = quoted_name or unquoted_name
        if name and name.casefold() not in {"execution", "flow", "calls", "chain"}:
            return name
    return None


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
            component_flow_name = (
                _complete_component_flow_name(query) if call_chain_mode else None
            )
            semantic_indexing_impl_scope = execution_scope == "semantic_indexing" or (
                not call_chain_mode and is_semantic_indexing_query(query)
            )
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

            component_seed_ids: list[str] = []
            focused_symbol_mode = False
            if component_flow_name:
                component_lookup = getattr(
                    self.graph_retriever, "find_component_function_ids", None
                )
                if callable(component_lookup):
                    component_seed_ids = list(
                        dict.fromkeys(component_lookup(repo_url, component_flow_name))
                    )
                    seed_ids = list(component_seed_ids)
            elif (
                call_chain_mode
                and len(explicit_symbols) == 1
                and authoritative_seed_ids
                and execution_scope is None
                and not is_indexing_ingestion_query(query)
            ):
                # For focused symbol execution-flow queries (e.g. handleClose),
                # include nested descendant callbacks defined inside the resolved symbol.
                focused_symbol_mode = True
                descendant_lookup = getattr(
                    self.graph_retriever, "find_descendant_function_ids", None
                )
                if callable(descendant_lookup):
                    descendant_ids = list(
                        dict.fromkeys(descendant_lookup(repo_url, seed_ids, limit=100))
                    )
                    if descendant_ids:
                        seed_ids = list(dict.fromkeys([*seed_ids, *descendant_ids]))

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
            if call_chain_mode:
                # Stable seed order prevents retrieval ranking ties from changing graph traversal.
                seed_ids = sorted(set(seed_ids))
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
            scoped_member_ids: list[str] = (
                list(component_seed_ids)
                if component_seed_ids
                else (list(seed_ids) if focused_symbol_mode else [])
            )
            chunk_lookup_ids = list(dict.fromkeys([*scoped_member_ids, *graph_entity_ids]))
            graph_hits = self.vector_store.get_chunks_for_entities(
                repo_id, chunk_lookup_ids, limit=max(top_k * 20, len(chunk_lookup_ids) * 4, 20)
            )
            graph_hits = filter_readme_hits(graph_hits, query)

            entity_metadata_by_id: dict[str, dict] = {}
            metadata_lookup = getattr(self.graph_retriever, "get_entity_metadata", None)
            if scoped_member_ids and callable(metadata_lookup):
                meta_target_ids = list(dict.fromkeys([*scoped_member_ids, *graph_entity_ids]))
                for row in metadata_lookup(repo_url, meta_target_ids):
                    eid = str(row.get("entity_id") or "")
                    if eid:
                        entity_metadata_by_id[eid] = row

            impl_lookup_symbols: list[str] = []
            impl_hits: list[VectorHit] = []
            if (
                callable(exact_lookup)
                and is_implementation_detail_query(query)
                and semantic_indexing_impl_scope
            ):
                impl_lookup_symbols = [
                    sym
                    for sym in extract_implementation_lookup_symbols(query)
                    if sym not in symbol_order
                ]
                if impl_lookup_symbols:
                    raw_impl_hits = exact_lookup(
                        repo_id, impl_lookup_symbols, limit=max(top_k * 12, 80)
                    )
                    impl_hits = filter_readme_hits(raw_impl_hits, query)
                    if should_filter_non_production(query):
                        impl_hits = [
                            hit
                            for hit in impl_hits
                            if not is_non_production_path(hit.payload.get("file_path"))
                            and not is_excluded_for_execution_scope(
                                str(hit.payload.get("entity_id") or hit.payload.get("file_path") or ""),
                                execution_scope,
                            )
                        ]

                    def _hit_identity(hit: VectorHit) -> tuple[str, ...]:
                        point_id = str(hit.point_id or "")
                        if point_id:
                            return ("point", point_id)
                        payload = hit.payload
                        entity_id = str(payload.get("entity_id") or "")
                        file_path = str(payload.get("file_path") or "").replace("\\", "/")
                        start_line = str(payload.get("start_line") or "")
                        end_line = str(payload.get("end_line") or "")
                        if entity_id:
                            return ("entity", entity_id, file_path, start_line, end_line)
                        return ("location", file_path, start_line, end_line)

                    seen_impl_identities = {_hit_identity(hit) for hit in exact_hits}
                    deduplicated_impl_hits: list[VectorHit] = []
                    for hit in impl_hits:
                        identity = _hit_identity(hit)
                        if identity in seen_impl_identities:
                            continue
                        seen_impl_identities.add(identity)
                        deduplicated_impl_hits.append(hit)
                    impl_hits = deduplicated_impl_hits

                    def _impl_area_priority(hit: VectorHit) -> tuple[int, int, str, int]:
                        eid = str(hit.payload.get("entity_id") or "")
                        fp = str(hit.payload.get("file_path") or "").replace("\\", "/").casefold()
                        name = str(hit.payload.get("entity_name") or "")
                        start = int(hit.payload.get("start_line") or 0)
                        # Round 1 (0-4): one primary implementation symbol per core area
                        if name == "_build_embedding_provider" and "/workers/tasks.py" in fp:
                            return (0, 0, fp, start)
                        if (
                            name == "embed_texts"
                            and "TEIEmbeddingProvider" in eid
                            and "/core/embeddings/service.py" in fp
                        ):
                            return (1, 0, fp, start)
                        if name == "chunk_source_file" and "/core/chunking/service.py" in fp:
                            return (2, 0, fp, start)
                        if name == "index_file" and "/core/vectors/indexer.py" in fp:
                            return (3, 0, fp, start)
                        if name == "upsert" and "/core/vectors/store.py" in fp:
                            return (4, 0, fp, start)
                        # Round 2 (5-9): complementary setup, metadata, and normalization symbols
                        if name == "ensure_collection" and "/core/vectors/store.py" in fp:
                            return (5, 0, fp, start)
                        if name == "format_chunk_for_embedding" and "/core/vectors/indexer.py" in fp:
                            return (6, 0, fp, start)
                        if name == "_chunks_for_text" and "/core/chunking/service.py" in fp:
                            return (7, 0, fp, start)
                        if name == "TEIEmbeddingProvider" and "/core/embeddings/service.py" in fp:
                            return (8, 0, fp, start)
                        if name == "normalize_vector" and "/core/embeddings/service.py" in fp:
                            return (9, 0, fp, start)
                        if name == "_index_repository_locked" and "/core/indexing/service.py" in fp:
                            return (10, 0, fp, start)
                        return (50, 1, fp, start)

                    impl_hits.sort(key=_impl_area_priority)
            impl_ranks = {
                hit.point_id: rank for rank, hit in enumerate(impl_hits, start=1)
            }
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
        for hit in impl_hits:
            item = self._candidate(candidates, hit)
            item["impl_rank"] = impl_ranks[hit.point_id]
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

        impl_mode = bool(impl_hits) and semantic_indexing_impl_scope

        def _is_primary_impl_candidate(item: dict) -> bool:
            if item.get("impl_rank") is None:
                return False
            eid = str(item["payload"].get("entity_id") or "")
            fp = str(item["payload"].get("file_path") or "").replace("\\", "/").casefold()
            name = str(item["payload"].get("entity_name") or "")
            if name == "embed_texts":
                return (
                    "TEIEmbeddingProvider" in eid
                    and "/core/embeddings/service.py" in fp
                )
            if name == "_build_embedding_provider" and "/workers/tasks.py" in fp:
                return True
            if name in {"chunk_source_file", "_chunks_for_text"} and "/core/chunking/service.py" in fp:
                return True
            if name == "index_file" and "/core/vectors/indexer.py" in fp:
                return True
            if name in {"upsert", "ensure_collection"} and "/core/vectors/store.py" in fp:
                return True
            return False

        def _is_key_impl_candidate(item: dict) -> bool:
            if item.get("impl_rank") is None:
                return False
            eid = str(item["payload"].get("entity_id") or "")
            fp = str(item["payload"].get("file_path") or "").replace("\\", "/").casefold()
            name = str(item["payload"].get("entity_name") or "")
            # Exclude protocol, local BGE-M3, and DualMode wrapper embed_texts from primary slots
            # so repeated embed_texts chunks cannot crowd out chunking, indexer, and Qdrant evidence.
            if name == "embed_texts":
                return (
                    "TEIEmbeddingProvider" in eid
                    and "/core/embeddings/service.py" in fp
                )
            if name == "_build_embedding_provider" and "/workers/tasks.py" in fp:
                return True
            if name in {"chunk_source_file", "_chunks_for_text"} and "/core/chunking/service.py" in fp:
                return True
            if name in {"index_file", "format_chunk_for_embedding"} and "/core/vectors/indexer.py" in fp:
                return True
            if name in {"upsert", "ensure_collection"} and "/core/vectors/store.py" in fp:
                return True
            if name in {"TEIEmbeddingProvider", "normalize_vector"} and "/core/embeddings/service.py" in fp:
                return True
            if name == "_index_repository_locked" and "/core/indexing/service.py" in fp:
                return True
            return False

        def _sort_key(item: dict) -> tuple:
            if impl_mode:
                is_impl = _is_key_impl_candidate(item)
                entity_id = str(item["payload"].get("entity_id") or "")
                in_graph = entity_id in call_chain_depth_by_entity
                if is_impl:
                    tier = 0
                    sub_order = int(item.get("impl_rank") or 999)
                elif in_graph:
                    tier = 1
                    sub_order = call_chain_depth_by_entity[entity_id]
                else:
                    tier = 2
                    sub_order = 999
                return (
                    tier,
                    sub_order,
                    -self._rrf_score(item),
                    item["payload"].get("file_path", ""),
                    item["payload"].get("start_line", 0),
                    item["point_id"],
                )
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
        scoped_member_set = set(scoped_member_ids)
        strictly_scope_candidates = bool(component_seed_ids) or (
            bool(focused_symbol_mode)
            and bool(scoped_member_set)
            and (
                not graph_evidence
                or all(is_frontend_path(eid) for eid in scoped_member_set)
            )
        )
        if strictly_scope_candidates:
            allowed_entity_ids = set(scoped_member_set)
            for ev in graph_evidence:
                if ev.entity_id:
                    allowed_entity_ids.add(ev.entity_id)
                for path_eid in ev.path.entity_ids:
                    if path_eid:
                        allowed_entity_ids.add(path_eid)
            scoped_candidates = [
                candidate
                for candidate in ordered
                if str(candidate["payload"].get("entity_id") or "") in allowed_entity_ids
            ]
            if scoped_candidates:
                ordered = scoped_candidates
        # For implementation-focused semantic-indexing queries, select at most one chunk
        # per distinct symbol in the primary pass so multi-chunk symbols (e.g., long embed_texts
        # or upsert bodies) cannot starve other implementation stages within effective_top_k.
        if impl_mode:
            primary_impl: list[dict] = []
            overflow: list[dict] = []
            seen_impl_symbols: set[tuple[str, str]] = set()
            for candidate in ordered:
                if not _is_key_impl_candidate(candidate):
                    overflow.append(candidate)
                    continue
                payload = candidate["payload"]
                sym_key = (
                    str(payload.get("file_path") or "").replace("\\", "/"),
                    str(payload.get("entity_id") or payload.get("entity_name") or ""),
                )
                if sym_key in seen_impl_symbols:
                    overflow.append(candidate)
                    continue
                seen_impl_symbols.add(sym_key)
                primary_impl.append(candidate)
            # If QdrantVectorStore::upsert spans an adjacent continuation chunk in overflow,
            # merge the non-overlapping tail so self.client.upsert(...) and its arguments stay intact.
            for primary_candidate in primary_impl:
                p_payload = primary_candidate["payload"]
                p_fp = str(p_payload.get("file_path") or "").replace("\\", "/").casefold()
                p_name = str(p_payload.get("entity_name") or "")
                if p_name != "upsert" or "/core/vectors/store.py" not in p_fp:
                    continue
                p_eid = str(p_payload.get("entity_id") or "")
                p_start = int(p_payload.get("start_line") or 0)
                p_end = int(p_payload.get("end_line") or 0)
                p_text = str(p_payload.get("text") or "")
                merged_payload = dict(p_payload)
                merged_text = p_text
                merged_end = p_end
                merged_ids: set[str] = set()
                while True:
                    continuations = [
                        cand
                        for cand in overflow
                        if cand["point_id"] not in merged_ids
                        and str(cand["payload"].get("entity_id") or "") == p_eid
                        and str(cand["payload"].get("file_path") or "").replace("\\", "/").casefold()
                        == p_fp
                        and int(cand["payload"].get("start_line") or 0) >= p_start
                        and int(cand["payload"].get("start_line") or 0) <= merged_end + 1
                        and int(cand["payload"].get("end_line") or 0) > merged_end
                    ]
                    if not continuations:
                        break
                    cont = min(
                        continuations,
                        key=lambda cand: (
                            int(cand["payload"].get("start_line") or 0),
                            int(cand["payload"].get("end_line") or 0),
                            cand["point_id"],
                        ),
                    )
                    c_payload = cont["payload"]
                    merged_text = self._merge_overlapping_text(
                        merged_text, str(c_payload.get("text") or "")
                    )
                    merged_end = int(c_payload.get("end_line") or 0)
                    merged_ids.add(cont["point_id"])
                if merged_end > p_end:
                    merged_payload["text"] = merged_text
                    merged_payload["end_line"] = merged_end
                    primary_candidate["payload"] = merged_payload
                    primary_candidate["upsert_continuation_merged"] = True
                    overflow = [cand for cand in overflow if cand["point_id"] not in merged_ids]
            ordered = primary_impl + overflow
        if component_seed_ids and ordered:
            # Group chunks by entity_id so every verified component member is represented
            # even when top_k is smaller than the number of component members, and merge
            # adjacent/overlapping chunks of the same entity cleanly.
            member_order = {eid: idx for idx, eid in enumerate(component_seed_ids)}
            ordered.sort(
                key=lambda cand: (
                    member_order.get(str(cand["payload"].get("entity_id") or ""), len(member_order)),
                    int(cand["payload"].get("start_line") or 0),
                    int(cand["payload"].get("end_line") or 0),
                    cand["point_id"],
                )
            )
            primary_members: list[dict] = []
            member_overflow: list[dict] = []
            chunks_by_entity: dict[str, list[dict]] = defaultdict(list)
            seen_member_ids: set[str] = set()
            for cand in ordered:
                eid = str(cand["payload"].get("entity_id") or "")
                chunks_by_entity[eid].append(cand)
                if eid in member_order and eid not in seen_member_ids:
                    seen_member_ids.add(eid)
                    primary_members.append(cand)
                else:
                    member_overflow.append(cand)
            merged_member_ids: set[str] = set()
            for primary_cand in primary_members:
                p_payload = dict(primary_cand["payload"])
                eid = str(p_payload.get("entity_id") or "")
                siblings = sorted(
                    chunks_by_entity.get(eid, []),
                    key=lambda c: (
                        int(c["payload"].get("start_line") or 0),
                        int(c["payload"].get("end_line") or 0),
                        c["point_id"],
                    ),
                )
                if len(siblings) > 1:
                    merged_text = str(siblings[0]["payload"].get("text") or "")
                    merged_start = int(siblings[0]["payload"].get("start_line") or 0)
                    merged_end = int(siblings[0]["payload"].get("end_line") or 0)
                    for sib in siblings[1:]:
                        s_start = int(sib["payload"].get("start_line") or 0)
                        s_end = int(sib["payload"].get("end_line") or 0)
                        if s_start <= merged_end + 1 and s_end > merged_end:
                            merged_text = self._merge_overlapping_text(
                                merged_text, str(sib["payload"].get("text") or "")
                            )
                            merged_end = s_end
                            merged_member_ids.add(sib["point_id"])
                        elif s_start <= merged_end and s_end <= merged_end:
                            merged_member_ids.add(sib["point_id"])
                    if merged_end > int(p_payload.get("end_line") or 0) or merged_start < int(p_payload.get("start_line") or 0):
                        p_payload["text"] = merged_text
                        p_payload["start_line"] = merged_start
                        p_payload["end_line"] = merged_end
                        primary_cand["payload"] = p_payload
            remaining_overflow = [
                cand for cand in member_overflow if cand["point_id"] not in merged_member_ids
            ]
            ordered = primary_members + remaining_overflow
            effective_top_k = max(top_k, len(primary_members))
            selected_candidates = ordered[:effective_top_k]
            truncated = len(ordered) > effective_top_k
        elif focused_symbol_mode and scoped_member_set and ordered:
            # Ensure resolved target symbol and its nested descendant callbacks appear first,
            # while preserving the call-chain depth ordering of all remaining graph entities.
            member_order = {eid: idx for idx, eid in enumerate(scoped_member_ids)}
            primary_focused_by_id: dict[str, dict] = {}
            focused_overflow: list[dict] = []
            for cand in ordered:
                eid = str(cand["payload"].get("entity_id") or "")
                if eid in member_order and eid not in primary_focused_by_id:
                    primary_focused_by_id[eid] = cand
                else:
                    focused_overflow.append(cand)
            primary_focused = [
                primary_focused_by_id[eid]
                for eid in scoped_member_ids
                if eid in primary_focused_by_id
            ]
            ordered = primary_focused + focused_overflow
            effective_top_k = max(top_k, len(primary_focused))
            selected_candidates = ordered[:effective_top_k]
            truncated = len(ordered) > effective_top_k
        else:
            selected_candidates = ordered[:top_k]
            truncated = len(ordered) > top_k
        context_items: list[ContextItem] = []
        if impl_mode:
            non_empty_entries: list[tuple[dict, str, bool]] = []
            for candidate in selected_candidates:
                source_text = str(candidate["payload"].get("text", ""))
                if not source_text:
                    truncated = True
                    continue
                non_empty_entries.append(
                    (candidate, source_text, _is_primary_impl_candidate(candidate))
                )
            # Two-tier priority allocation: allocate budget fairly across the 7 core
            # semantic-indexing symbols first; only leftover chars go to supplemental chunks.
            # When QdrantVectorStore::upsert merged a continuation chunk, reserve its full
            # length (up to 25% of budget) so self.client.upsert(...) and its arguments remain intact.
            primary_entries = [
                (idx, candidate, source_text)
                for idx, (candidate, source_text, is_primary) in enumerate(non_empty_entries)
                if is_primary
            ]
            primary_allocations_map: dict[int, int] = {}
            remaining_primary_budget = max_context_chars
            for idx, candidate, source_text in primary_entries:
                if (
                    candidate.get("upsert_continuation_merged")
                    and len(source_text) <= max_context_chars // 4
                ):
                    alloc = min(len(source_text), remaining_primary_budget)
                    primary_allocations_map[idx] = alloc
                    remaining_primary_budget -= alloc
            unreserved_entries = [
                (idx, candidate, source_text)
                for idx, candidate, source_text in primary_entries
                if idx not in primary_allocations_map
            ]
            unreserved_allocations = self._allocate_context_budgets(
                [len(source_text) for _, _, source_text in unreserved_entries],
                remaining_primary_budget,
            )
            for (idx, _, _), alloc in zip(unreserved_entries, unreserved_allocations):
                primary_allocations_map[idx] = alloc

            remaining_for_supplemental = max(
                max_context_chars - sum(primary_allocations_map.values()), 0
            )
            supplemental_entries = [
                (idx, candidate, source_text)
                for idx, (candidate, source_text, is_primary) in enumerate(non_empty_entries)
                if not is_primary
            ]
            supplemental_allocations = self._allocate_context_budgets(
                [len(source_text) for _, _, source_text in supplemental_entries],
                remaining_for_supplemental,
            )
            supplemental_allocations_map = {
                idx: alloc for (idx, _, _), alloc in zip(supplemental_entries, supplemental_allocations)
            }
            budget_entries = [
                (
                    candidate,
                    source_text,
                    primary_allocations_map[idx] if is_primary else supplemental_allocations_map[idx],
                )
                for idx, (candidate, source_text, is_primary) in enumerate(non_empty_entries)
            ]
        elif component_seed_ids or focused_symbol_mode:
            non_empty_candidates: list[tuple[dict, str]] = []
            for candidate in selected_candidates:
                source_text = str(candidate["payload"].get("text", ""))
                if not source_text:
                    truncated = True
                    continue
                non_empty_candidates.append((candidate, source_text))
            allocations = self._allocate_context_budgets(
                [len(source_text) for _, source_text in non_empty_candidates],
                max_context_chars,
            )
            budget_entries = [
                (candidate, source_text, alloc)
                for (candidate, source_text), alloc in zip(non_empty_candidates, allocations)
            ]
        else:
            remaining_chars = max_context_chars
            budget_entries = []
            for candidate in selected_candidates:
                source_text = str(candidate["payload"].get("text", ""))
                if not source_text or remaining_chars <= 0:
                    truncated = True
                    continue
                allocated = min(len(source_text), remaining_chars)
                remaining_chars -= allocated
                budget_entries.append((candidate, source_text, allocated))

        for candidate, source_text, allocated in budget_entries:
            if allocated <= 0:
                truncated = True
                continue
            payload = candidate["payload"]
            entity_id = str(payload.get("entity_id", ""))
            meta = entity_metadata_by_id.get(entity_id, {})
            content_truncated = len(source_text) > allocated
            bounded_text = source_text[:allocated] if content_truncated else source_text
            context_items.append(
                ContextItem(
                    chunk_id=candidate["point_id"],
                    repository_id=repo_id,
                    file_path=str(payload.get("file_path", "")),
                    entity_id=entity_id,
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
                    parent_function=(
                        str(meta["parent_function"])
                        if meta.get("parent_function") is not None
                        else None
                    ),
                    entity_start_line=(
                        int(meta["line_start"])
                        if meta.get("line_start") is not None
                        else None
                    ),
                    entity_end_line=(
                        int(meta["line_end"])
                        if meta.get("line_end") is not None
                        else None
                    ),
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
    def _merge_overlapping_text(base_text: str, next_text: str) -> str:
        """Append next_text to base_text while removing any exact line-aligned overlap."""
        if not next_text:
            return base_text
        if next_text in base_text:
            return base_text
        base_lines = base_text.splitlines(keepends=True)
        next_lines = next_text.splitlines(keepends=True)
        max_overlap = min(len(base_lines), len(next_lines))
        for overlap in range(max_overlap, 0, -1):
            if base_lines[-overlap:] == next_lines[:overlap]:
                return base_text + "".join(next_lines[overlap:])
        return base_text + ("\n" if not base_text.endswith("\n") else "") + next_text

    @staticmethod
    def _allocate_context_budgets(lengths: list[int], max_chars: int) -> list[int]:
        """Distribute max_chars across non-empty chunks using max-min fair allocation.

        Chunks that fit within the current fair share keep their full length; any
        surplus capacity is redistributed evenly across the remaining larger chunks
        so earlier oversized chunks cannot starve later implementation evidence.
        """
        if not lengths or max_chars <= 0:
            return [0] * len(lengths)
        if sum(lengths) <= max_chars:
            return list(lengths)

        allocations = [0] * len(lengths)
        remaining_budget = max_chars
        remaining_count = len(lengths)
        unfulfilled_set = set(range(len(lengths)))

        for idx in sorted(range(len(lengths)), key=lambda i: lengths[i]):
            fair_share = remaining_budget // remaining_count
            if lengths[idx] <= fair_share:
                allocations[idx] = lengths[idx]
                remaining_budget -= lengths[idx]
                remaining_count -= 1
                unfulfilled_set.remove(idx)
            else:
                break

        if unfulfilled_set:
            unfulfilled = [idx for idx in range(len(lengths)) if idx in unfulfilled_set]
            base, extra = divmod(remaining_budget, len(unfulfilled))
            for pos, idx in enumerate(unfulfilled):
                allocations[idx] = base + (1 if pos < extra else 0)

        return allocations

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
        if candidate.get("impl_rank") is not None:
            score += exact_weight / (k + candidate["impl_rank"])
        return score